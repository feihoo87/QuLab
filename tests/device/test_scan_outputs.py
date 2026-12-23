"""Scan-level safety independent of transport, DAC vendor or waveform payload size."""

from threading import Event

import numpy as np
import pytest
from qlispc.commands import READ, TRIG, WRITE

from qulab.device import Access, DeviceManager, FrozenWaveform, InvalidBatch
from qulab.experiment import (
    Archive,
    Axis,
    ConfigStore,
    DeviceBackend,
    Experiment,
    Lab,
    TaskWorker,
    record,
)

_PORT = "CH1.Waveform"
_OTHER = "CH2.Waveform"
_WAVE = FrozenWaveform(np.ones(1024, dtype=np.float32))


class _DAC:
    """Start with a stale signal even on a channel never used by the program."""

    def __init__(self):
        self.levels = {_PORT: 2, _OTHER: 3}
        self.events = []
        self.fail_clear = False

    def open(self):
        """Already connected."""

    def close(self):
        """No resources to release."""

    def write(self, key, value):
        """Track the actual physical operations."""
        if key == "Offset":
            self.events.append((key, value))
            return
        if self.fail_clear and not value.any():
            raise OSError("cannot zero DAC")
        self.levels[key] = value[0]
        self.events.append((key, value[0]))

    def trigger(self, key):
        """Snapshot both outputs at each edge."""
        self.events.append((key, *self.levels.values()))

    def read(self, key):
        """Sample the first output."""
        assert key == "iq"
        return np.array([self.levels[_PORT]])


@pytest.fixture(name="rig")
def _rig(tmp_path):
    device = _DAC()
    manager = DeviceManager()
    writes = (_PORT, _OTHER, "Offset")
    access = Access(reads=("iq",), writes=writes, triggers=("fire",), incremental=writes)
    manager.register("dac", device, access=access)

    def make_lab(program):
        backend = DeviceBackend(manager, {"probe": program}, version="1")
        return Lab(ConfigStore({}), backend, Archive(tmp_path))

    with manager:
        yield device, manager, make_lab


def _experiment(points):
    return Experiment(
        name="waveforms",
        program="probe",
        shots=1,
        axes=(Axis("x", list(range(points))),),
        outputs={"iq": record("dac.iq")},
    )


def _batch(active=True):
    writes = [WRITE("dac.CH1.Waveform", _WAVE)] if active else []
    return [*writes, WRITE("dac.Offset", 0.25), TRIG("dac.fire"), READ("dac.iq")]


def test_sparse_points_and_retry(rig):
    """A skipped or rejected point cannot consume a pending transition to zero."""
    device, _, make_lab = rig
    rejected = []

    def program(step):
        index = step.point.step_id
        commands = _batch(index in (0, 4))
        if index == 2 and not rejected:
            rejected.append(index)
            commands.append(READ("dac.invalid"))
        return commands

    run = make_lab(program).run(_experiment(5), include=lambda p: p.step_id != 1, retries=1)
    assert run.execution_status == "completed"
    assert [a["status"] for a in run.attempts()] == [
        "ok", "skipped", "failed", "ok", "ok", "ok"
    ]
    assert [e for e in device.events if e[0] == "fire"] == [
        ("fire", 1, 0), ("fire", 0, 0), ("fire", 0, 0), ("fire", 1, 0)
    ]
    assert list(run.evidence(0)["evidence"]["zeroed_waveforms"]) == ["dac.CH2.Waveform"]
    assert list(run.evidence(2, attempt=1)["evidence"]["zeroed_waveforms"]) == [
        "dac.CH1.Waveform"
    ]
    assert not run.evidence(3)["evidence"]["zeroed_waveforms"]
    assert [v for k, v, *_ in device.events if k == _PORT] == [1, 0, 1, 0]
    assert [v for k, v, *_ in device.events if k == "Offset"] == [0.25]
    assert not any(device.levels.values())


def test_cancel_before_handover(rig):
    """The current point drains and clears before a queued run can start."""
    device, manager, make_lab = rig
    entered, release = Event(), Event()
    handover = []

    def wait(_):
        entered.set()
        assert release.wait(5)
        return _batch()

    def next_run(_):
        handover.append(dict(device.levels))
        return _batch(False)

    first, second = make_lab(wait), make_lab(next_run)
    handle = first.submit(first.prepare(_experiment(2)))
    try:
        assert entered.wait(5)
        queued = second.submit(second.prepare(_experiment(1)))
        handle.cancel()
    finally:
        release.set()
    assert handle.wait(5).execution_status == "canceled"
    assert queued.wait(5).execution_status == "completed"
    assert handover == [{_PORT: 0, _OTHER: 0}]
    assert manager.describe()["recovery_required"] is None


@pytest.mark.parametrize("failure", ["rejected", "builder"])
def test_failed_scan(rig, failure):
    """Failures after a good point still require a clean handover."""
    device, _, make_lab = rig

    def program(step):
        if step.point.step_id:
            if failure == "builder":
                raise ValueError("builder failed")
            return [READ("dac.invalid")]
        return _batch()

    run = make_lab(program).run(_experiment(2))
    assert run.execution_status == ("failed" if failure == "rejected" else "unknown")
    assert not any(device.levels.values())
    assert sum(e[0] == "fire" for e in device.events) == 1


def test_cleanup_failure_holds_queue(rig):
    """A failed final write cannot publish success or admit the next task."""
    device, manager, make_lab = rig

    def program(_):
        # Both ports are active, so the first zero write belongs to cleanup.
        device.fail_clear = True
        return [WRITE("dac.CH2.Waveform", _WAVE), *_batch()]

    lab = make_lab(program)
    worker = TaskWorker(lab, "bench")
    plan = lab.prepare(_experiment(1))
    worker.publish(plan)
    first, _ = worker.queue.submit("bench", plan, workflow_id="test", key="first")
    later, _ = worker.queue.submit("bench", plan, workflow_id="test", key="later")
    assert worker.drain() == 1
    uid = first["run_id"]
    task = worker.queue.get(uid)
    assert task["state"] == "unknown" and "cannot zero DAC" in task["error"]
    assert worker.queue.get(later["run_id"])["state"] == "queued"
    assert worker.queue.resources()[0]["recovery_required"] == uid
    assert manager.describe()["recovery_required"] == uid
    with pytest.raises(InvalidBatch, match="Recovery"):
        manager.execute(_batch())
    assert sum(e[0] == "fire" for e in device.events) == 1


def test_rejected_first_point_never_touches_hardware(rig):
    """Even the injected initial zeros are subject to full preflight."""
    device, manager, make_lab = rig
    lab = make_lab(lambda _: [*_batch(), READ("dac.unknown")])
    run = lab.run(_experiment(1))
    assert run.execution_status == "failed"
    assert not device.events
    assert manager.describe()["recovery_required"] is None
