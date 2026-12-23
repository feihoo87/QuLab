"""Ownership, cancellation, FIFO ordering and crash recovery without physical devices."""

from threading import Event, Thread

import pytest

from qulab.experiment import (
    Archive,
    Axis,
    ConfigStore,
    Experiment,
    Lab,
    Simulator,
    TaskConflict,
    TaskQueue,
    TaskWorker,
    mean,
)


def _plan(lab, name="fixture"):
    return lab.prepare(
        Experiment(
            name=name,
            program="probe",
            shots=1,
            axes=(Axis("x", [0, 1]),),
            outputs={"v": mean("signal")},
        )
    )


def _lab(root, fn):
    return Lab(ConfigStore({}), Simulator({"probe": fn}, version="1"), Archive(root))


def test_cancel_and_capacity(tmp_path):
    """Active, queued, full, duplicate and canceled claims stay distinct."""
    entered, release = Event(), Event()
    calls = []

    def probe(step):
        calls.append(step.experiment.name)
        entered.set()
        assert release.wait(10)
        return {"signal": [1]}

    lab = _lab(tmp_path, probe)
    other = Lab(lab.config, lab.backend, lab.archive, queue_capacity=1)
    queue = TaskQueue(lab.archive)
    active = lab.submit(_plan(lab, "active"))
    try:
        assert entered.wait(5)
        second = other.submit(_plan(other, "second"), workflow_id="w", key="b")
        assert second.progress()["task"]["position"] == 1
        with pytest.raises(TaskConflict, match="full"):
            other.submit(_plan(other, "third"))
        assert other.submit(_plan(other, "second"), workflow_id="w", key="b").id == second.id
        assert queue.resources()[0]["run_id"] == active.id
        assert queue.resources()[0]["queued"] == 1
        assert queue.cancel(second.id)["state"] == "canceled"
        assert second.wait(2).attempts() == []
        third = other.submit(_plan(other, "third"))
        assert active.cancel()["state"] == "cancel_requested"
        assert active.progress()["task"]["current_step"] == 0
    finally:
        release.set()
    assert active.wait(5).execution_status == "canceled"
    assert third.wait(5).execution_status == "completed"
    assert queue.cancel(third.id)["state"] == "completed"
    assert queue.get(active.id)["done"] == 1
    assert calls == ["active", "third", "third"]
    assert lab.archive.count() == 3


def test_independent_lanes_and_preflight(tmp_path):
    """Independent resources advance, and a stale queued plan never reaches the device."""
    entered, release = Event(), Event()

    def probe(_):
        entered.set()
        assert release.wait(5)
        return {"signal": [1]}

    one = _lab(tmp_path, probe)
    two = _lab(tmp_path, lambda _: {"signal": [1]})
    active = one.submit(_plan(one))
    try:
        assert entered.wait(5)
        waiting = one.submit(_plan(one))
        assert two.submit(_plan(two)).wait(3).execution_status == "completed"
        one.config.commit({"changed": True}, expected_revision=0)
    finally:
        release.set()
    assert active.wait(5).execution_status == "completed"
    failed = waiting.wait(5)
    assert "CONFLICT" in failed.info["error"] and not failed.attempts()


def test_supervised_worker(tmp_path):
    """Only approved plan IDs may be dispatched by the process that owns the Lab."""
    calls = []

    def probe(step):
        calls.append(step.experiment.name)
        return {"signal": [1]}

    lab = _lab(tmp_path, probe)
    worker = TaskWorker(lab, "bench")
    queue = worker.queue
    a, b = _plan(lab, "a"), _plan(lab, "b")
    worker.publish(a)
    first, _ = queue.submit("bench", a, workflow_id="runs", key="1")
    second, _ = queue.submit("bench", b, workflow_id="runs", key="2")
    assert worker.drain() == 2
    assert queue.get(first["run_id"])["done"] == 2
    assert "not approved" in queue.get(second["run_id"])["error"]
    assert calls == ["a", "a"]
    assert not queue.resources()[0]["run_id"]


def test_interrupted_worker(tmp_path):
    """A previous owner vanished with an outstanding intent. No replay, no next job."""
    lab = _lab(tmp_path, lambda _: {"signal": [1]})
    worker = TaskWorker(lab, "bench")
    plan = _plan(lab)
    worker.publish(plan)
    first, _ = worker.queue.submit("bench", plan, workflow_id="w", key="a")
    later, _ = worker.queue.submit("bench", plan, workflow_id="w", key="b")
    uid = first["run_id"]
    assert worker.queue.take("bench") == uid
    assert worker.drain() == 0
    assert worker.queue.get(uid)["state"] == "unknown"
    assert worker.queue.get(later["run_id"])["state"] == "queued"
    assert worker.queue.resources()[0]["recovery_required"] == uid
    with pytest.raises(TaskConflict):
        worker.confirm_recovered("wrong")
    worker.confirm_recovered(uid)
    assert worker.drain() == 1
    assert worker.queue.get(later["run_id"])["state"] == "completed"


def test_service(tmp_path):
    """A supervised worker can start before submissions and stop without killing a step."""
    lab = _lab(tmp_path, lambda _: {"signal": [1]})
    worker = TaskWorker(lab, "bench")
    plan = _plan(lab)
    worker.publish(plan)
    stop = Event()
    thread = Thread(target=worker.serve, args=(stop,), kwargs={"interval": 0.01})
    thread.start()
    try:
        task, _ = worker.queue.submit("bench", plan, workflow_id="w", key="a")
        assert worker.queue.wait(task["run_id"], 3)["state"] == "completed"
    finally:
        stop.set()
        thread.join(3)
    assert not thread.is_alive()


def test_competing_drainers(tmp_path):
    """Two drainers cannot turn one active owner into a lost run or split one FIFO."""
    calls = []
    entered, release = Event(), Event()

    def probe(step):
        calls.append(step.experiment.name)
        entered.set()
        assert release.wait(5)
        return {"signal": [1]}

    lab = _lab(tmp_path, probe)
    first, second = TaskWorker(lab, "one"), TaskWorker(lab, "one")
    for key in ("a", "b"):
        plan = _plan(lab, key)
        first.publish(plan)
        second.publish(plan)
        first.queue.submit("one", plan, workflow_id="w", key=key)
    counts = []

    def drain(worker):
        counts.append(worker.drain())

    threads = [Thread(target=drain, args=(worker,)) for worker in (first, second)]
    threads[0].start()
    assert entered.wait(4)
    threads[1].start()
    release.set()
    for thread in threads:
        thread.join(5)
    assert sorted(counts) == [0, 2]
    assert calls == ["a", "a", "b", "b"]
    assert all(item["state"] == "completed" for item in first.queue.list())


def test_wakeup_coalescing(tmp_path):
    """An empty drain re-arms launch, while a burst creates only one wakeup."""
    lab = _lab(tmp_path, lambda _: {"signal": [1]})
    queue = TaskQueue(lab.archive)
    assert queue.wake_simulator(lambda _: 123) == 123
    assert queue.wake_simulator(lambda _: pytest.fail("duplicate launch")) is None
    assert queue.take("sim") is None
    assert queue.wake_simulator(lambda _: 456) == 456
