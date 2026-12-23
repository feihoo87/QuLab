"""Parallel, session-affine control of a set of remote device services."""

from __future__ import annotations

import logging
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from threading import Lock, current_thread
from time import perf_counter_ns, sleep

from .manager import ExecutionUnknown, InvalidBatch, Reply, identity


@dataclass
class Phase:
    """One all-peer barrier. Rows retain their local order within each peer."""

    name: str
    batches: dict = field(default_factory=dict)
    delay: float = 0
    fence: bool = False

    def add(self, alias, operation, address, value=None):
        """Add one local instruction using the addressed peer's own device names."""
        self.batches.setdefault(alias, []).append([operation, address, value])


class _Lane:
    """Every operation on a reserved RemoteDevices must run on its owning thread."""

    def __init__(self, peer, alias):
        self.peer = peer
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"device-{alias}")
        self.connection = ExitStack()
        self.lease = ExitStack()

    def connect(self):
        """Acquire only connections opened by this group."""
        self.connection.enter_context(self.peer)
        return self.peer.initial_info

    def claim(self, run_id):
        """Return whether the same connection still owns the last device state."""
        return self.lease.enter_context(self.peer.reserve(run_id))

    def close(self):
        """Release acquired connections before shutting down the executor."""
        try:
            self.pool.submit(self.connection.close).result()
        finally:
            self.pool.shutdown()


def _parallel(lanes, label, operation, aliases=None):
    futures = {}
    try:
        for alias in lanes if aliases is None else aliases:
            lane = lanes[alias]
            futures[alias] = lane.pool.submit(operation, alias, lane)
    finally:
        wait(futures.values())
    failures = {key: f.exception() for key, f in futures.items() if f.exception()}
    if failures:
        rejected = all(isinstance(exc, InvalidBatch) for exc in failures.values())
        error = InvalidBatch if rejected else ExecutionUnknown
        reasons = "; ".join(f"{key}: {exc}" for key, exc in failures.items())
        raise error(f"{label} failed on {reasons}") from next(iter(failures.values()))
    return {key: f.result() for key, f in futures.items()}


class _Point:
    """Merge independent replies without reordering channels or copying sample arrays."""

    def __init__(self, uid, phases):
        self.uid = uid
        self.stages = defaultdict(list)
        self.offset = defaultdict(int)
        self.values = {}
        self.skipped = []
        for phase in phases:
            for alias, rows in phase.batches.items():
                self.stages[alias].append(rows)

    def advance(self, lanes, phase, run_id):
        """Wait for every participant before progressing to the next phase."""
        if phase.delay:
            sleep(phase.delay)
        if phase.fence:
            _parallel(lanes, "pre-trigger fence", lambda _, lane: lane.peer.fence(run_id))

        def send(alias, lane):
            return lane.peer.advance(self.uid, self.offset[alias])

        results = _parallel(lanes, phase.name, send, phase.batches)
        for alias, (values, skipped) in results.items():
            self.offset[alias] += 1
            self.values.update((f"{alias}.{key}", value) for key, value in values.items())
            self.skipped.extend(f"{alias}.{key}" for key in skipped)

    def reply(self, stats, elapsed):
        """Combine per-peer transfer counters and end-to-end wall time."""
        commands = sum(len(rows) for stages in self.stages.values() for rows in stages)
        return Reply(
            self.uid,
            self.values,
            commands,
            elapsed,
            tuple(self.skipped),
            sum(hits for hits, _ in stats.values()),
            sum(reused for _, reused in stats.values()),
        )


class DeviceGroup:  # pylint: disable=too-many-instance-attributes
    """A unit of reservation across persistent connections. Subclasses supply timing policy."""

    def __init__(self, name, peers):
        if not isinstance(name, str) or not name.strip() or "/" in name:
            raise ValueError("Expected a device group name")
        if len(peers) < 2 or any(not isinstance(k, str) or not k.isidentifier() for k in peers):
            raise ValueError("Expected at least two distinct single-component peer aliases")
        self.name = name
        self._peers = dict(peers)
        self._lanes = {}
        self._lock = Lock()
        self._owner = None
        self._run_id = None
        self._broken = False
        self.resource_id = None
        self.info = {}

    def __enter__(self):
        if self._lanes:
            raise RuntimeError("Device group already open")
        try:
            for alias, peer in self._peers.items():
                self._lanes[alias] = _Lane(peer, alias)
            self.info = _parallel(self._lanes, "connect", lambda _, lane: lane.connect())
            resources = set()
            for alias, info in self.info.items():
                if info.get("stages") != 1 or not info.get("resource_id"):
                    raise ValueError(f"{alias} needs a service with staged execution")
                resources.add(info["resource_id"])
            if len(resources) != len(self.info):
                raise ValueError("Two aliases resolve to the same device manager")
            self.resource_id = "group:" + ",".join(sorted(resources))
            self._broken = False
            self.connected()
        except BaseException:
            self.close()
            raise
        return self

    def connected(self):
        """Validate provider-specific topology before accepting reservations."""

    def claimed(self, continuous):
        """Handle loss of device-state continuity between reservations."""
        del continuous

    def close(self):
        """Close the group's connections. A live reservation must complete first."""
        if not self._lock.acquire(blocking=False):  # pylint: disable=consider-using-with
            raise InvalidBatch("Device group is reserved")
        try:
            with ExitStack() as closing:
                for lane in self._lanes.values():
                    closing.callback(lane.close)
                self._lanes.clear()
                self.resource_id = None
        finally:
            self._lock.release()

    def __exit__(self, *exc):
        self.close()

    def _abort(self):
        if self._broken:
            return
        self._broken = True
        try:
            _parallel(self._lanes, "abort", lambda _, lane: lane.peer.abort_run(self._run_id))
        except Exception:  # pylint: disable=broad-exception-caught
            logging.getLogger(__name__).exception("Unconfirmed cleanup for %s", self._run_id)

    @contextmanager
    def reserve(self, run_id):
        """Claim all members in parallel. Roll back a partial claim without touching hardware."""
        if not self._lock.acquire(blocking=False):
            raise InvalidBatch("Device group is busy")
        try:
            if not self._lanes or self._broken:
                raise InvalidBatch("Reconnect the device group and check recovery status")
            if run_id is None:
                raise InvalidBatch("Missing run ID")
            self._run_id = identity(run_id)
            try:
                acquired = _parallel(
                    self._lanes, "reserve", lambda _, lane: lane.claim(self._run_id)
                )
                self._owner = current_thread()
                self.claimed(all(acquired.values()))
                try:
                    yield
                except InvalidBatch:
                    raise
                except BaseException:
                    self._abort()
                    raise
            finally:
                self._owner = None
                try:
                    _parallel(self._lanes, "release", lambda _, lane: lane.lease.close())
                except BaseException:
                    self._broken = True
                    raise
        finally:
            self._run_id = None
            self._lock.release()

    @contextmanager
    def point(self, uid):
        """Use the surrounding experiment lease or acquire one for a direct call."""
        if self._owner is current_thread():
            if self._broken:
                raise ExecutionUnknown("Group needs recovery")
            yield
        else:
            with self.reserve(uid):
                yield

    def run_phases(self, phases, *, request_id, force=False):
        """Stage one complete point, then dispatch each phase with a global barrier."""
        if self._owner is not current_thread() or self._broken:
            raise InvalidBatch("Group reservation required")
        phases = tuple(phases)
        point = _Point(identity(request_id), phases)
        if not point.stages or point.stages.keys() - self._lanes.keys():
            raise InvalidBatch("Empty point or unknown peer alias")

        def prepare(alias, lane):
            return lane.peer.prepare(self._run_id, point.uid, point.stages[alias], force=force)

        start = perf_counter_ns()
        try:
            stats = _parallel(self._lanes, "prepare", prepare, point.stages)
        except InvalidBatch:
            raise
        except BaseException:
            self._abort()
            raise
        try:
            for phase in phases:
                point.advance(self._lanes, phase, self._run_id)
            return point.reply(stats, perf_counter_ns() - start)
        except BaseException as exc:
            self._abort()
            if isinstance(exc, InvalidBatch):
                raise ExecutionUnknown(f"Point {point.uid} interrupted: {exc}") from exc
            raise
