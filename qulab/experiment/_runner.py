"""One local FIFO per resource, and one execution loop shared with durable workers."""

from __future__ import annotations

from collections import deque
from concurrent.futures import Future, TimeoutError as WaitTimeout
from contextlib import nullcontext
from threading import Lock, Thread
from time import monotonic
from typing import NamedTuple
from uuid import uuid4
from weakref import WeakValueDictionary

from qulab.device import ExecutionUnknown

from .backend import AttemptKey, Rejected
from .tasks import TaskQueue, Ticket


class RunHandle:
    """Cooperative cancellation and live state, including while waiting for a resource."""

    def __init__(self, archive, run_id):
        self.id = run_id
        self._archive = archive
        self._tasks = TaskQueue(archive)
        self._future = Future()

    def cancel(self):
        """Durably stop before the next attempt. Return the resulting task state."""
        return self._tasks.cancel(self.id)

    def canceled(self):
        """Return whether cancellation was requested, even from another process."""
        return self._tasks.get(self.id)["cancel_requested"] is not None

    def progress(self):
        """Keep the original run fields and expose queue position and point counts."""
        return {**self._archive.inspect(self.id), "task": self._tasks.get(self.id)}

    def wait(self, timeout=None):
        """A queued cancellation is observable without waiting for the preceding run."""
        end = None if timeout is None else monotonic() + timeout
        while not self._future.running() and not self._future.done():
            try:
                left = 0.1 if end is None else min(0.1, end - monotonic())
                return self._future.result(left)
            except WaitTimeout:
                if self._tasks.get(self.id)["state"] == "canceled":
                    return self._archive.open(self.id, allow_partial=True)
                if end is not None and monotonic() >= end:
                    raise
        return self._future.result(None if end is None else end - monotonic())

    def observe(self):
        """A duplicate observes its current snapshot, never joins or restarts acquisition."""
        self._future.set_result(self._archive.open(self.id, allow_partial=True))
        return self

    def execute(self, job):
        """Run an owned local claim on the lane thread."""
        self._future.set_running_or_notify_cancel()
        try:
            if self._tasks.activate_local(self.id):
                job.run(self.id)
            self._future.set_result(self._archive.open(self.id, allow_partial=True))
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            self._future.set_exception(exc)


class _Outcome(NamedTuple):
    execution: str
    storage: str = "sealed"
    error: str | None = None


class Job:  # pylint: disable=too-few-public-methods
    """Every execution path uses the same preflight, cancellation and evidence rules."""

    def __init__(self, lab, plan, retries=0, include=None):
        self.lab = lab
        self.archive = lab.archive
        self.backend = lab.backend
        self.plan = plan
        self.retries = retries
        self.include = include

    def run(self, uid):
        """Never hold a journal transaction while waiting for the device."""
        reserve = getattr(self.backend, "reserve", None)
        try:
            with reserve(uid) if reserve else nullcontext():
                self._reserved(uid)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            # Losing the release reply cannot change a durably published outcome.
            if self.archive.inspect(uid)["execution"] == "running":
                self.archive.finish(uid, "failed", error=str(exc))

    def _reserved(self, uid):
        # Publish exactly once, after cleanup and before releasing the run lease.
        scan = getattr(self.backend, "scan_scope", None)
        outcome = _Outcome("failed")
        try:
            self.lab.check_plan(self.plan)
            with scan() if scan else nullcontext():
                outcome = self._scan(uid)
        except ExecutionUnknown as exc:
            error = f"{outcome.error}. {exc}" if outcome.error else str(exc)
            self.archive.finish(uid, "unknown", outcome.storage, error)
            # Let the reservation quarantine the device/session on uncertain cleanup.
            raise
        except Exception as exc:  # pylint: disable=broad-exception-caught
            outcome = _Outcome("failed", error=str(exc))
        self.archive.finish(uid, *outcome)

    def _scan(self, uid):
        for step in self.plan:
            if self.include is not None and not self.include(step.point):
                if not self.archive.start(AttemptKey(uid, step.point.step_id, 0), skipped=True):
                    return _Outcome("canceled")
            else:
                outcome = self._point(uid, step)
                if outcome is not None:
                    return outcome
        return _Outcome("completed")

    def _point(self, uid, step):
        attempt = 0
        while True:
            key = AttemptKey(uid, step.point.step_id, attempt)
            if not self.archive.start(key):
                return _Outcome("canceled")
            try:
                result = self.backend.execute(step, key=key)
            except Rejected as exc:
                self.archive.fail(key, "failed", exc)
                if attempt < self.retries:
                    attempt += 1
                    continue
                return _Outcome("failed", error=str(exc))
            except Exception as exc:  # pylint: disable=broad-exception-caught
                self.archive.fail(key, "unknown", exc)
                return _Outcome("unknown", error=str(exc))
            try:
                if result.key != key:
                    raise ValueError("Result identity mismatch")
                result.validate(step.experiment)
            except (TypeError, ValueError, KeyError, AttributeError) as exc:
                self.archive.fail(key, "failed", exc)
                return _Outcome("failed", error=str(exc))
            try:
                self.archive.commit(result)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                return _Outcome("acquired", "failed", str(exc))
            return None


_LANES = WeakValueDictionary()
_GUARD = Lock()
_PROCESS = uuid4().hex


def lane_for(backend):
    """Manager identity, never a machine label, determines local exclusion."""
    group = getattr(backend, "resource_id", None) or f"{_PROCESS}:{id(backend)}"
    with _GUARD:
        return _LANES.setdefault(group, _Lane("local:" + group))


class _Lane:  # pylint: disable=too-few-public-methods
    """Only a nonempty lane owns a thread. Waiting jobs are ordinary queue entries."""

    def __init__(self, resource):
        self.resource = resource
        self.lock = Lock()
        self.pending = deque()
        self.execution = Lock()
        self.active = False

    def submit(self, job, workflow, key, **metadata):
        """Serialize claim and insertion so the FIFO order matches admission order."""
        with self.lock:
            capacity = job.lab.queue_capacity
            if len(self.pending) >= capacity:
                self.pending = deque(item for item in self.pending if not item[0].canceled())
            ticket = Ticket(
                self.resource, "local", capacity if len(self.pending) < capacity else 0
            )
            uid, owner = job.archive.claim(job.plan, workflow, key, ticket=ticket, **metadata)
            handle = RunHandle(job.archive, uid)
            if not owner:
                return handle.observe()
            self.pending.append((handle, job))
            if not self.active:
                self.active = True
                try:
                    Thread(target=self._drain, name="qulab-runner").start()
                except BaseException:
                    self.active = False
                    self.pending.pop()
                    handle.cancel()
                    raise
            return handle

    def _drain(self):
        while True:
            with self.lock:
                if not self.pending:
                    self.active = False
                    return
                handle, job = self.pending.popleft()
            with self.execution:
                handle.execute(job)
