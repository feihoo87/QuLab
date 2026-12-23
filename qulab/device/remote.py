"""Persistent, ordered device sessions over TCP. No arbitrary RPC method lookup."""

from __future__ import annotations

import ipaddress
import logging
import socket
import socketserver
import ssl
from contextlib import contextmanager, suppress
from collections import deque
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock, RLock, Thread, current_thread
from time import monotonic

import numpy as np

from . import _wire
from ._cache import FrozenWaveform, Receiver, Sender
from .manager import ExecutionUnknown, InvalidBatch, Reply, identity, instructions

BufferRef = _wire.BufferRef


def _check_endpoint(host, tls):
    if tls is not None:
        if tls.verify_mode != ssl.CERT_REQUIRED:
            raise ValueError("Require peer certificates")
        return
    if not ipaddress.ip_address(host).is_loopback:
        raise ValueError("Use mutual TLS outside loopback")


def _resolve(x, buffers):
    if isinstance(x, BufferRef):
        if x.token not in buffers:
            raise InvalidBatch("Unknown or expired session buffer")
        return buffers[x.token]
    if isinstance(x, dict):
        return {key: _resolve(v, buffers) for key, v in x.items()}
    if isinstance(x, (tuple, list)):
        return type(x)(_resolve(v, buffers) for v in x)
    return x


class _Session:  # pylint: disable=too-few-public-methods
    """Separate explicit uploads from automatic, evictable waveform slots."""

    def __init__(self):
        self.buffers = {}
        self.cache = Receiver()
        self.owner = object()
        self.pending = None

    def _restore(self, manager, data):
        """Rebuild all addresses before normal preflight and single-owner execution."""
        try:
            rows, force, hits, reused = self.cache.restore(data, manager.incremental)
        except (ValueError, TypeError, IndexError, KeyError) as exc:
            raise InvalidBatch(f"Invalid delta: {exc}") from exc
        return _resolve(rows, self.buffers), force, hits, reused

    def prepare(self, manager, uid, data):
        """Stage one bounded point per connection. Only control tokens follow."""
        if not isinstance(data, list) or len(data) != 3:
            raise InvalidBatch("Invalid stage payload")
        run_id, lengths, payload = data
        manager.check_reservation(run_id)
        self.pending = None
        rows, force, hits, reused = self._restore(manager, payload)
        if (
            not isinstance(lengths, list)
            or not lengths
            or any(isinstance(n, bool) or not isinstance(n, int) or n <= 0 for n in lengths)
            or sum(lengths) != len(rows)
        ):
            raise InvalidBatch("Invalid stage lengths")
        manager.validate_stages(run_id, uid, rows)
        parts = deque()
        start = 0
        for length in lengths:
            parts.append(rows[start : start + length])
            start += length
        self.pending = (run_id, uid, force, parts, len(parts))
        return hits, reused

    def advance(self, manager, uid, data):
        """Consume a phase exactly once, including when execution is uncertain."""
        if self.pending is None:
            raise InvalidBatch("No prepared point")
        run_id, point, force, parts, total = self.pending
        index = total - len(parts)
        if data != [point, index] or not isinstance(data[1], int) or isinstance(data[1], bool):
            raise InvalidBatch("Out of order stage")
        rows = parts.popleft()
        if not parts:
            self.pending = None
        reply = manager.execute_rows(
            rows,
            point if not index else uid,
            wait=False,
            force=force,
            owner=self.owner,
            run_id=run_id,
        )
        return reply.values, reply.skipped_writes

    def delta(self, manager, uid, data):
        """Resolve and execute one ordinary batch in a single round trip."""
        rows, force, hits, reused = self._restore(manager, data)
        reply = manager.execute_rows(rows, uid, wait=False, force=force, owner=self.owner)
        return [
            reply.values,
            reply.commands,
            reply.elapsed_ns,
            reply.skipped_writes,
            hits,
            reused,
        ]


def _control(manager, session, op, data):
    if op == "describe":
        return manager.describe()
    if op == "invalidate":
        return manager.invalidate(wait=False)
    if data is None:
        raise InvalidBatch("Missing run ID")
    identity(data)
    if op == "acquire_run":
        return manager.acquire_run(data, owner=session.owner)
    if op == "fence":
        return manager.fence(data)
    if op == "release_run":
        manager.release_run(data)
    elif op == "abort_run":
        manager.abandon_run(data)
    else:
        raise InvalidBatch("Unsupported operation")
    session.pending = None
    return None


def _dispatch(manager, session, uid, op, data):
    buffers = session.buffers
    if op in ("delta", "prepare", "advance"):
        handler = {
            "delta": session.delta,
            "prepare": session.prepare,
            "advance": session.advance,
        }
        return handler[op](manager, uid, data)
    if op == "upload":
        if not isinstance(data, np.ndarray) or len(buffers) >= 128:
            raise InvalidBatch("Expected an array and a free buffer slot")
        if sum(a.nbytes for a in buffers.values()) + data.nbytes > _wire.MAX_BYTES:
            raise InvalidBatch("Session buffer quota exceeded")
        token = identity(None)
        buffers[token] = data
        return BufferRef(token)
    if op == "release":
        if not isinstance(data, BufferRef) or data.token not in buffers:
            raise InvalidBatch("Unknown session buffer")
        del buffers[data.token]
        return None
    if op != "execute":
        return _control(manager, session, op, data)
    reply = manager.execute_rows(
        _resolve(data, buffers), uid, wait=False, owner=session.owner, force=True
    )
    return [reply.values, reply.commands, reply.elapsed_ns]


def _response(manager, session, uid, op, data):
    try:
        response = _dispatch(manager, session, uid, op, data)
        return _wire.encode(uid, "ok", response)
    except InvalidBatch as exc:
        status, reason = "rejected", str(exc)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        # This includes driver failures and replies that cannot be encoded after a trigger.
        status, reason = "unknown", f"{type(exc).__name__}: {exc}"
    if op in ("delta", "prepare", "advance"):
        session.pending = None
        session.cache = Receiver()
        if op != "prepare":
            session.owner = object()
    return _wire.encode(uid, status, reason[:512])


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        session = _Session()
        server = self.server
        sock = self.request
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if server.tls:
                sock.settimeout(server.timeout_io)
                sock = server.tls.wrap_socket(
                    sock, server_side=True, do_handshake_on_connect=False
                )
            with sock, server.track(sock):
                if server.tls:
                    sock.do_handshake()
                while True:
                    uid, op, data, _ = _wire.receive(sock, monotonic() + server.timeout_io)
                    packet = _response(server.manager, session, uid, op, data)
                    packet.send(sock, monotonic() + server.timeout_io)
                    del data, packet
        except EOFError:
            return
        except (OSError, ValueError, TypeError, OverflowError, RecursionError) as exc:
            logging.getLogger(__name__).debug("Closing device session: %s", exc)
        finally:
            server.manager.abandon_run()


class DeviceServer(socketserver.ThreadingTCPServer):  # pylint: disable=too-many-instance-attributes
    """Serve an already open manager. Sessions share one execution owner."""

    allow_reuse_address = True

    def __init__(  # pylint: disable=too-many-arguments
        self, manager, host="127.0.0.1", port=0, *, tls=None, timeout=120
    ):
        _check_endpoint(host, tls)
        self.manager = manager
        self.tls = tls
        self.timeout_io = timeout
        self._sessions = BoundedSemaphore(4)
        self._connections = set()
        self._lock = Lock()
        self._closing = False
        self._thread = None
        super().__init__((host, port), _Handler)

    def verify_request(self, request, client_address):
        """Bound incomplete messages and retained session buffers."""
        return self._sessions.acquire(blocking=False)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sessions.release()

    @contextmanager
    def track(self, sock):
        """Wake persistent readers on context exit before joining server threads."""
        with self._lock:
            if self._closing:
                raise EOFError("Server is closing")
            self._connections.add(sock)
        try:
            yield
        finally:
            with self._lock:
                self._connections.discard(sock)

    def __enter__(self):
        self._thread = Thread(
            target=self.serve_forever, args=(0.05,), name="qulab-device-server"
        )
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self.shutdown()
        self._thread.join()
        with self._lock:
            self._closing = True
            for sock in self._connections:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
        self.server_close()


@dataclass(frozen=True)
class Transfer:
    """Wire counters for the last completed round trip, excluding TCP and TLS overhead."""

    sent: int
    received: int
    seconds: float


class RemoteDevices:  # pylint: disable=too-many-instance-attributes
    """One persistent connection, one in-flight batch and no transparent retries."""

    def __init__(  # pylint: disable=too-many-arguments
        self, host, port, *, name=None, timeout=10.0, tls=None
    ):
        _check_endpoint(host, tls)
        if tls is not None and not tls.check_hostname:
            raise ValueError("Require server hostname verification")
        self.name = name
        self.initial_info = None
        self.devices = ()
        self.address = (host, port)
        self.timeout = timeout
        self.tls = tls
        self.last_transfer = None
        self.resource_id = None
        self._owner = None
        self._socket = None
        self._lock = RLock()
        self._cache = None

    def __enter__(self):
        with self._lock:
            if self._socket is not None or self._owner:
                raise RuntimeError("Already connected or reserved")
            sock = socket.create_connection(self.address, timeout=self.timeout)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                if self.tls:
                    sock = self.tls.wrap_socket(sock, server_hostname=self.address[0])
                self._socket = sock
            except BaseException:
                sock.close()
                raise
        try:
            info = self.describe()
            if self.name is not None and self.name != info["name"]:
                raise ValueError("Unexpected remote device manager")
            self.initial_info = info
            self.name = info["name"]
            self.devices = info["devices"]
            self.resource_id = info.get("resource_id")
            if info.get("delta") == 1:
                self._cache = Sender(info["incremental"])
        except BaseException:
            self.close()
            raise
        return self

    @contextmanager
    def reserve(self, run_id):
        """Require run-level exclusion on the peer. Never downgrade to batch-only access."""
        with self._lock:
            if self._owner or not self.resource_id:
                raise InvalidBatch("Session busy or remote run reservation unavailable")
            continuous = self._control("acquire_run", run_id)
            self._owner = current_thread()
        try:
            yield continuous
        except BaseException:
            self.close()
            raise
        finally:
            with self._lock:
                try:
                    if self._socket is not None:
                        self._control("release_run", run_id)
                except BaseException:
                    self._close()
                    raise
                finally:
                    self._owner = None

    def _control(self, op, run_id):
        previous = self.last_transfer
        try:
            return self._exchange(op, run_id, identity(None))
        finally:
            self.last_transfer = previous

    def prepare(self, run_id, uid, stages, *, force=False):
        """Encode each wave once and stage its complete local batch without I/O."""
        with self._lock:
            if self._owner is not current_thread() or self._cache is None:
                raise InvalidBatch("Preparing a point requires an owned session")
            rows = [row for stage in stages for row in stage]
            try:
                data = [run_id, list(map(len, stages)), self._cache.prepare(rows, force)]
                return self._exchange("prepare", data, identity(uid))
            except BaseException:
                self._cache.reset()
                raise

    def advance(self, point, index):
        """Execute one prepared stage without resending the point's payload."""
        return self._exchange("advance", [point, index], identity(None))

    def fence(self, run_id):
        """Check that the session still owns its reservation."""
        self._control("fence", run_id)

    def abort_run(self, run_id):
        """Request device-side cleanup and quarantine before closing the session."""
        try:
            self._control("abort_run", run_id)
        finally:
            self.close()

    def describe(self):
        """Read the advertised manager identity and action names without device I/O."""
        return self._exchange("describe", None, identity(None))

    def _close(self):
        self._cache = None
        if self._socket is not None:
            self._socket.close()
            self._socket = None

    def close(self):
        """Disconnect and invalidate all server-side buffer references."""
        with self._lock:
            self._close()

    def __exit__(self, *exc):
        self.close()

    def _exchange(self, op, payload, uid):
        try:
            packet = _wire.encode(uid, op, payload)
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            raise InvalidBatch(f"Cannot encode {op}: {exc}") from exc
        with self._lock:
            if self._owner and self._owner is not current_thread() and op != "describe":
                raise InvalidBatch("Session busy with another run")
            if self._socket is None:
                raise ExecutionUnknown("No active device session")
            start = monotonic()
            deadline = start + self.timeout
            try:
                packet.send(self._socket, deadline)
                echoed, status, value, received = _wire.receive(self._socket, deadline)
                if echoed != uid or status not in ("ok", "rejected", "unknown"):
                    raise ValueError("Mismatched reply")
            except Exception as exc:
                self._close()
                raise ExecutionUnknown(f"{uid}: unconfirmed {op}: {exc}") from exc
            self.last_transfer = Transfer(packet.size, received, monotonic() - start)
            if status == "rejected":
                raise InvalidBatch(value)
            if status == "unknown":
                raise ExecutionUnknown(value)
            return value

    def execute(self, commands, *, request_id=None, sum_shots=None, force=False):
        """Send once. Keep borrowed writes unchanged until return. Force bypasses reuse."""
        uid = identity(request_id)
        rows = instructions(commands, sum_shots)
        with self._lock:
            cache = self._cache
            if cache is None:
                # Pre-delta servers always execute the entire batch.
                for row in rows:
                    if isinstance(row[2], FrozenWaveform):
                        row[2] = row[2].array()
                return Reply(uid, *self._exchange("execute", rows, uid))
            try:
                payload = cache.prepare(rows, force)
                return Reply(uid, *self._exchange("delta", payload, uid))
            except BaseException:
                cache.reset()
                raise

    def invalidate(self):
        """Discard remembered hardware state while retaining session waveform data."""
        self._exchange("invalidate", None, identity(None))

    def upload(self, array):
        """Upload one fixed numeric waveform. No implicit device action or write caching."""
        return self._exchange("upload", array, identity(None))

    def release(self, ref):
        """Free a previously uploaded buffer on this connection."""
        self._exchange("release", ref, identity(None))
