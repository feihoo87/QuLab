"""Explicit device bindings and ordered, single-owner instruction batches."""

from __future__ import annotations

import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from functools import partial
from threading import Lock, current_thread
from uuid import uuid4

import numpy as np

from ._cache import FrozenWaveform, WriteState
from .driver import Driver

_MAX_COMMANDS = 4096


class InvalidBatch(ValueError):
    """The batch was rejected before its first driver call."""


class ExecutionUnknown(RuntimeError):
    """Execution may have started. Never retry automatically."""


@dataclass(frozen=True)
class Reply:
    """Read values by physical address and server-side execution timing."""

    request_id: str
    values: dict
    commands: int
    elapsed_ns: int
    skipped_writes: tuple[str, ...] = ()
    waveform_hits: int = 0
    reused_writes: int = 0


def identity(request_id):
    """Use a fresh ID only for a new operation."""
    if request_id is None:
        return uuid4().hex
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 160:
        raise InvalidBatch("Invalid request ID")
    return request_id


def instructions(commands, sum_shots=None):
    """Lower a concrete qlispc command sequence without copying array payloads."""
    # A device server receives lowered rows and never needs the compiler.
    from qlispc.commands import READ, SYNC, TRIG, WRITE  # pylint: disable=import-outside-toplevel

    ops = {READ: "read", WRITE: "write", TRIG: "trigger", SYNC: "sync"}
    rows = []
    reductions = dict(sum_shots or {})
    for cmd in commands:
        op = ops.get(type(cmd))
        if op is None:
            raise InvalidBatch(f"Unsupported command {type(cmd).__name__}")
        if len(rows) == _MAX_COMMANDS:
            raise InvalidBatch("Too many commands")
        value = cmd.value if op in ("write", "sync") else None
        if op == "read":
            value = reductions.pop(cmd.address, None)
        rows.append([op, cmd.address, value])
    if reductions:
        raise InvalidBatch("Shot reduction requires a corresponding READ")
    return rows


def _snapshot(value):
    # Freeze a borrowed driver buffer before another hardware call can overwrite it.
    if isinstance(value, np.ndarray):
        return value.copy(order="K")
    if isinstance(value, dict):
        return {key: _snapshot(v) for key, v in value.items()}
    if isinstance(value, tuple):
        return tuple(map(_snapshot, value))
    if isinstance(value, list):
        return list(map(_snapshot, value))
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    return value


@dataclass(frozen=True)
class Access:
    """Restrict operation keys. Omitted reads/writes use Driver declarations.

    Set owned_reads only if the driver never reuses or mutates returned buffers.
    With an explicit Access policy, triggers always need explicit keys.
    Only incremental keys may skip unchanged writes. Actions in always take
    precedence. Operations in invalidates discard all prior write state.
    """

    reads: tuple[str, ...] | None = None
    writes: tuple[str, ...] | None = None
    triggers: tuple[str, ...] = ()
    owned_reads: bool = False
    incremental: tuple[str, ...] = ()
    always: tuple[str, ...] = ()
    invalidates: tuple[str, ...] = ()


def _policy(driver, access):
    if not isinstance(driver, Driver):
        return access or Access()

    def keys(attribute):
        return tuple(k for k, (q, _) in driver.quantities.items() if getattr(q, attribute))

    reads, writes, actions = keys("readable"), keys("writable"), keys("action")
    safe, barriers = keys("incremental"), keys("invalidates")
    if access is None:
        return Access(reads, writes, actions, driver.owned_reads, safe, invalidates=barriers)
    # A manager may narrow the driver's permissions, never upgrade an action to state.
    selected = access.reads if access.reads is not None else reads
    writable = access.writes if access.writes is not None else writes
    if (
        set(selected) - set(reads)
        or set(writable) - set(writes)
        or set(access.triggers) - set(actions)
        or set(access.incremental) - set(safe)
    ):
        raise ValueError("Access exceeds driver declarations")
    exposed = set(selected) | set(writable) | set(access.triggers)
    return Access(
        selected,
        writable,
        access.triggers,
        driver.owned_reads and access.owned_reads,
        access.incremental,
        access.always,
        tuple((set(barriers) & exposed) | set(access.invalidates)),
    )


def _bindings(driver, access):
    for op, keys in (
        ("read", access.reads),
        ("write", access.writes),
        ("trigger", access.triggers),
    ):
        if keys is None:
            continue
        if isinstance(keys, str):
            raise ValueError("Use a sequence of keys")
        for key in keys:
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"Invalid {op} key {key!r}")
            fn = getattr(driver, op, None)
            if not callable(fn):
                raise TypeError(f"Missing driver method {op}")
            yield op, key, partial(fn, key)


def _sum_read(call, shots):
    """Reduce dense valid numeric shots before a borrowed buffer can be reused."""
    return _reduce(call(), shots)


def _reduce(raw, shots):
    if not isinstance(raw, np.ndarray) or np.ma.isMaskedArray(raw):
        raise TypeError("Shot reduction expects a dense ndarray")
    if raw.dtype.kind not in "biufc" or not raw.ndim or raw.shape[0] != shots:
        raise ValueError("Unexpected numeric shot layout")
    if not np.isfinite(raw).all():
        raise ValueError("Invalid shots require explicit validity handling")
    return np.asarray(raw.sum(axis=0, where=np.broadcast_to(True, raw.shape)))


def _bind(row, actions, outputs, index):
    op, address, value = row
    if (op, address) not in actions:
        raise InvalidBatch(f"Command {index}: unavailable {op} {address}")
    call, borrowed, validate, _ = actions[op, address]
    if op == "write":
        if isinstance(value, FrozenWaveform):
            value = value.array()
        if validate:
            try:
                validate(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise InvalidBatch(f"Command {index}: {address}: {exc}") from exc
        return None, partial(call, value), False
    if op == "trigger":
        if value is not None:
            raise InvalidBatch("Unexpected trigger payload")
        return None, call, False
    if address in outputs:
        raise InvalidBatch(f"Duplicate read {address}")
    outputs.add(address)
    if value is None:
        return address, call, borrowed
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise InvalidBatch("Shot count must be a positive integer")
    return address, partial(_sum_read, call, value), False


def _plan(rows, actions):
    if not isinstance(rows, list) or not 0 < len(rows) <= _MAX_COMMANDS:
        raise InvalidBatch("Expected a bounded nonempty command list")
    outputs = set()
    calls = []
    delay = 0.0
    for index, row in enumerate(rows):
        if not isinstance(row, list) or len(row) != 3:
            raise InvalidBatch(f"Invalid command {index}")
        op, address, value = row
        if not isinstance(op, str) or not isinstance(address, str):
            raise InvalidBatch("Invalid instruction address")
        if op == "sync":
            if address != "SYNC" or type(value) not in (int, float) or not 0 <= value <= 60:
                raise InvalidBatch("SYNC expects seconds in [0, 60]")
            delay += value
            if delay > 60:
                raise InvalidBatch("Excessive SYNC delay")
            calls.append((None, partial(time.sleep, value) if value else None, False, None))
            continue
        bound = _bind(row, actions, outputs, index)
        calls.append((*bound, actions[op, address][3]))
    return calls


@dataclass(frozen=True)
class BatchItem:
    """Validated, owner-dispatched operation. A read's value is its optional shot count."""

    driver: Driver
    key: str
    value: object
    borrowed: bool

    def capture(self, raw):
        """Finish a read on its physical lane, before a subsequent read can overwrite it."""
        if self.value is not None:
            return _reduce(raw, self.value)
        return _snapshot(raw) if self.borrowed else raw


def _windows(rows, calls):
    """Never cross an action, sync, direction change, repeated address or backend."""
    start = 0
    while start < len(calls):
        batch = calls[start][3]
        end = start + 1
        if batch is not None:
            seen = {rows[start][1]}
            while end < len(calls):
                other = calls[end][3]
                op, address, _ = rows[end]
                if (
                    other is None
                    or other[0] is not batch[0]
                    or op != rows[start][0]
                    or address in seen
                ):
                    break
                seen.add(address)
                end += 1
        yield start, end, batch
        start = end


def _run_window(rows, calls, state, force, backend):  # pylint: disable=too-many-locals
    # Cache mutation stays on the owner. Publish changed keys only after all lanes finish.
    items, addresses, pending, skipped = [], [], [], []
    for row, (_, _, borrowed, (_, driver, key)) in zip(rows, calls):
        skip, update = state.prepare(row, force)
        if skip:
            skipped.append(row[1])
            continue
        if update is not None:
            pending.append(update)
        value = row[2]
        if isinstance(value, FrozenWaveform):
            value = value.array()
        items.append(BatchItem(driver, key, value, borrowed))
        addresses.append(row[1])
    values = {}
    if items:
        op = rows[0][0]
        results = backend.execute_batch(op, items)
        if op == "read":
            values = dict(zip(addresses, results, strict=True))
        for entry in pending:
            state.values.put(*entry)
    return skipped, values


def _execute(rows, calls, uid, state, force):  # pylint: disable=too-many-locals
    start = time.perf_counter_ns()
    values = {}
    skipped = []
    for index, end, batch in _windows(rows, calls):
        name, call, borrowed, _ = calls[index]
        if call is None:
            continue
        try:
            if batch is not None:
                hits, result = _run_window(
                    rows[index:end], calls[index:end], state, force, batch[0]
                )
                skipped.extend(hits)
                values.update(result)
                continue
            skip, value = state.perform(rows[index], call, force)
            if skip:
                skipped.append(rows[index][1])
            elif name is not None:
                values[name] = _snapshot(value) if borrowed else value
        except Exception as exc:
            state.clear()
            location = str(index) if end == index + 1 else f"{index}..{end - 1}"
            raise ExecutionUnknown(
                f"{uid} command {location} ({rows[index][0]} {rows[index][1]}): "
                f"{type(exc).__name__}: {exc}"
            ) from exc
    return Reply(uid, values, len(calls), time.perf_counter_ns() - start, tuple(skipped))


def _batch_target(driver, access, op, key):
    if not isinstance(driver, Driver) or op == "trigger" or key in access.invalidates:
        return None
    quantity, _ = driver.quantities[key]
    if quantity.action or quantity.invalidates:
        return None
    backend = driver.batch_executor(op, key)
    return (backend, driver, key) if backend is not None else None


class DeviceManager:  # pylint: disable=too-many-instance-attributes
    """Own local drivers. A single worker opens, runs and closes them in order."""

    def __init__(self, name="local", *, on_abort=None, on_fence=None, staged_only=False):
        self._on_fence = on_fence
        self._on_abort = on_abort
        self._staged_only = staged_only
        if not isinstance(name, str) or not name.strip() or "/" in name:
            raise ValueError("Expected a manager name")
        self.name = name
        self.topology = {}
        self._drivers = {}
        self._actions = {}
        self._lock = Lock()
        self._worker = None
        self._stack = None
        self._seen = OrderedDict()
        self._state = WriteState()
        self.resource_id = uuid4().hex
        self._reservation = None
        self._recovery = None

    def register(self, name, driver, *, access=None):
        """Bind an explicit driver before opening. No driver lookup from network values."""
        with self._lock:
            if self._worker is not None:
                raise RuntimeError("Close manager before changing bindings")
            if (
                not isinstance(name, str)
                or not name.strip()
                or "." in name
                or name in self._drivers
            ):
                raise ValueError("Expected a unique, single-component device name")
            if any(driver is item for item in self._drivers.values()):
                raise ValueError("Driver instance already registered")
            access = _policy(driver, access)
            native = isinstance(driver, Driver)
            bindings = {
                (op, f"{name}.{key}"): (
                    fn,
                    not access.owned_reads,
                    driver.quantities[key][0].validate if native and op == "write" else None,
                    _batch_target(driver, access, op, key),
                )
                for op, key, fn in _bindings(driver, access)
            }
            if not bindings:
                raise ValueError("Driver needs an explicit Access policy")
            self._state.configure(name, access, bindings)
            if native:
                self._state.callbacks.append(driver.invalidate)
                for key, (quantity, _) in driver.quantities.items():
                    if quantity.cache_key is not None:
                        self._state.keys[f"{name}.{key}"] = quantity.cache_key
            self._drivers[name] = driver
            self._actions.update(bindings)

    @property
    def devices(self):
        """Registered device names in deterministic open order."""
        return tuple(self._drivers)

    @property
    def incremental(self):
        """Addresses eligible for state reuse after applying action exclusions."""
        return self._state.incremental

    def _check_owner(self):
        if self._recovery:
            raise InvalidBatch(f"Recovery required for {self._recovery}")
        reservation = self._reservation
        if reservation and reservation[0] is not current_thread():
            raise InvalidBatch(f"Manager busy with run {reservation[1]}")

    def acquire_run(self, run_id, *, owner=None):
        """Bind an entire run to the calling thread (one dedicated thread per TCP session)."""
        if run_id is None:
            raise InvalidBatch("Missing run ID")
        identity(run_id)
        if not self._lock.acquire(blocking=False):  # pylint: disable=consider-using-with
            raise InvalidBatch("Manager busy")
        try:
            self._check_owner()
            if self._worker is None or self._reservation:
                raise InvalidBatch("Manager closed or already reserved")
            self._reservation = (current_thread(), run_id)
            return owner is not None and self._state.owner is owner and not self._state.dirty
        finally:
            self._lock.release()

    def release_run(self, run_id):
        """Release only the run claimed by this session, after the last batch."""
        identity(run_id)
        with self._lock:
            if self._reservation != (current_thread(), run_id):
                raise InvalidBatch("Run is not owned by this session")
            self._reservation = None

    def abandon_run(self, run_id=None):
        """Quarantine the lost owner and perform only locally configured safe cleanup."""
        reservation = self._reservation
        if run_id is not None and reservation != (current_thread(), run_id):
            raise InvalidBatch("Cannot abort a reservation owned by another session")
        if reservation and reservation[0] is current_thread():
            with self._lock:
                self._recovery = reservation[1]
                self._state.clear()
                self._reservation = None
                if self._on_abort is not None:
                    self._worker.submit(self._on_abort).result()

    def check_reservation(self, run_id):
        """A phase may advance only on its original live session."""
        if self._reservation != (current_thread(), run_id) or self._recovery:
            raise InvalidBatch("Missing active reservation for this session")

    def fence(self, run_id):
        """Recheck the lease and the local driver's readiness before a shared action."""
        self.check_reservation(run_id)
        if self._on_fence is not None:
            self._worker.submit(self._on_fence).result()

    def validate_stages(self, run_id, uid, rows):
        """Preflight the whole point before any peer executes its first stage."""
        self.check_reservation(run_id)
        if uid in self._seen:
            raise ExecutionUnknown(f"Duplicate execution ID {uid}")
        _plan(rows, self._actions)

    def confirm_recovered(self, run_id):
        """Local operator acknowledgement after checking and resetting hardware."""
        with self._lock:
            if self._reservation or not self._recovery or self._recovery != run_id:
                raise InvalidBatch("Recovery identity mismatch or manager still in use")
            self._state.clear()
            self._recovery = None

    @contextmanager
    def reserve(self, run_id):
        """Keep other clients out between points while preserving confirmed write state."""
        self.acquire_run(run_id)
        try:
            yield
        except BaseException:
            self.abandon_run()
            raise
        self.release_run(run_id)

    def invalidate(self, *, wait=True):
        """Forget hardware state, for example after a front-panel change."""
        if not self._lock.acquire(blocking=wait):  # pylint: disable=consider-using-with
            raise InvalidBatch("Manager busy")
        try:
            self._check_owner()
            self._state.clear()
        finally:
            self._lock.release()

    def describe(self):
        """Return configured addresses without opening drivers or querying equipment."""
        reservation = self._reservation
        return {
            "name": self.name,
            "resource_id": self.resource_id,
            "run_id": reservation[1] if reservation else None,
            "recovery_required": self._recovery,
            "devices": self.devices,
            "topology": self.topology,
            "actions": tuple(sorted(self._actions)),
            "incremental": tuple(sorted(self.incremental)),
            "delta": 1,
            "stages": 1,
            "staged_only": self._staged_only,
        }

    def _open(self):
        with ExitStack() as stack:
            for driver in self._drivers.values():
                stack.callback(driver.close)
                driver.open()
            self._stack = stack.pop_all()

    def open(self):
        """Open once, rolling back in reverse order on error."""
        with self._lock:
            if self._worker is not None:
                raise RuntimeError("Already open")
            worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="qulab-devices")
            try:
                worker.submit(self._open).result()
            except BaseException:
                worker.shutdown()
                raise
            self._worker = worker
        return self

    def close(self):
        """Wait for the active batch, then release all drivers on their owner thread."""
        with self._lock:
            if self._reservation:
                raise InvalidBatch("Cannot close a reserved manager")
            if self._worker is not None:
                try:
                    self._worker.submit(self._stack.close).result()
                finally:
                    self._worker.shutdown()
                    self._worker = self._stack = None
                    self._state.clear()

    __enter__ = open

    def __exit__(self, *exc):
        self.close()

    def execute(self, commands, *, request_id=None, sum_shots=None, force=False):
        """Run a complete qlispc batch without interleaving other clients."""
        return self.execute_rows(
            instructions(commands, sum_shots), identity(request_id), force=force
        )

    def execute_rows(  # pylint: disable=too-many-arguments
        self, rows, uid, *, wait=True, force=False, owner=None, run_id=None
    ):
        """Validate the entire translated batch on the owner before any action."""
        uid = identity(uid)
        if run_id is not None or self._staged_only:
            self.check_reservation(run_id)
        self._check_owner()
        if not self._lock.acquire(blocking=wait):  # pylint: disable=consider-using-with
            raise InvalidBatch("Manager busy")
        try:
            self._check_owner()
            if self._worker is None:
                raise InvalidBatch("Manager closed")
            if uid in self._seen:
                raise ExecutionUnknown(f"Duplicate execution ID {uid}")
            calls = _plan(rows, self._actions)
            if len(self._seen) >= 4096:
                self._seen.popitem(last=False)
            self._seen[uid] = None
            if force or self._state.owner is not owner:
                self._state.clear(owner)
            return self._worker.submit(_execute, rows, calls, uid, self._state, force).result()
        except ExecutionUnknown:
            if self._reservation:
                self._recovery = self._reservation[1]
            raise
        finally:
            self._lock.release()
