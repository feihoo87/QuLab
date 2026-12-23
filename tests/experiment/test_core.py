"""Offline contracts for immutable inputs, attempts, field masks and persistence."""

from dataclasses import replace
from threading import Event

import numpy as np
import pytest

from qulab.experiment import (
    DELETE,
    Archive,
    Axis,
    Column,
    ConfigStore,
    Experiment,
    Field,
    Lab,
    Rejected,
    Simulator,
    mean,
    record,
    total,
)


def sample(**options):
    """Small grid with transposed binding dimensions of equal size."""
    exp = Experiment(
        name="raw",
        program="sample",
        shots=3,
        axes=(Axis("repeat", range(2)), Axis("offset", [2.0, 3.0])),
        coords=(Axis("slot", ("early", "late")),),
        outputs={
            "iq": record("iq", "slot"),
            "avg": mean("iq", "slot"),
            "sum": total("iq", "slot"),
        },
        overrides={"Q0.amp": 0.25},
        bindings={"Q0.width": Column(("offset", "repeat"), [[1, 2], [3, 4]])},
    )
    return replace(exp, **options)


def signal(step):
    """One missing observation, one valid zero and an entirely missing slot."""
    width = step.config.require("Q0.width")
    return {
        "iq": Field(
            [[0j, 0j], [2j * width, 0j], [20j, 0j]],
            [[True, False], [True, False], [False, False]],
        )
    }


def local(tmp_path, program=signal):
    """No servers or device modules."""
    return Lab(
        ConfigStore({"Q0": {"amp": 0.1}}),
        Simulator({"sample": program}, version="tests"),
        Archive(tmp_path),
    )


def test_snapshot_isolation_and_revision(tmp_path):
    """Snapshots and immutable overlays survive writes to their inputs."""
    source = {"a": {"b": [1, 2], "c": None}}
    store = ConfigStore(source)
    first = store.snapshot()
    source["a"]["b"].append(3)
    assert first.require("a.b") == (1, 2)
    with pytest.raises(TypeError):
        first.require("a")["b"] = 4
    with pytest.raises(KeyError):
        first.require("missing")
    assert first.require("a.c") is None
    second = store.commit({"a.c": DELETE}, expected_revision=0)
    assert second.query("a.c", "missing") == "missing"
    with pytest.raises(ValueError, match="CONFLICT"):
        store.commit({"a": 4}, expected_revision=0)
    with pytest.raises(ValueError):
        second.overlay({"a": 0, "a.c": 42})
    lab = local(tmp_path)
    plan = lab.prepare(sample())
    lab.config.commit({"Q0.amp": 0.5}, expected_revision=0)
    assert plan.snapshot.require("Q0.amp") == 0.1
    with pytest.raises(ValueError, match="CONFLICT"):
        lab.run(plan)


def test_grid_and_validation(tmp_path):
    """No positional shape guessing or automatic repeat elimination."""
    lab = local(tmp_path)
    plan = lab.prepare(sample())
    assert [step.point.patch["Q0.width"] for step in plan] == [1, 3, 2, 4]
    assert plan.preview(pos=(1, 0)).point.step_id == 2
    with pytest.raises(IndexError):
        plan.step(-1)
    with pytest.raises(ValueError):
        sample(bindings={"x": Column(("offset",), [1])})
    with pytest.raises(ValueError):
        sample(axes=(Axis("a", [0]), Axis("a", [1])))
    with pytest.raises(ValueError):
        sample(shots=True)
    with pytest.raises(ValueError):
        plan.experiment.axes[0].values.setflags(write=True)
    assert lab.archive.history("wf") == []


def test_collect_roundtrip(tmp_path):
    """Two consumers share an acquisition and never count invalid shots."""
    lab = local(tmp_path)
    run = lab.run(sample())
    assert run.execution_status == "completed"
    restored = Archive(tmp_path).open(run.id)
    assert restored.plan.plan_id == run.plan.plan_id
    assert restored.config_at(1).require("Q0.width") == 3
    assert restored.config_at(2).require("Q0.amp") == 0.25
    assert lab.config.snapshot().require("Q0.amp") == 0.1
    assert restored.evidence(3)["evidence"]["simulation"]
    view = restored.data["iq"]
    assert view.dims == ("repeat", "offset", "shot", "slot")
    assert view.values.shape == (2, 2, 3, 2)
    assert view.valid[0, 0, 0, 0] and view.values[0, 0, 0, 0] == 0
    assert not view.valid[..., 1].any()
    avg = restored.data["avg"].sel(slot="early")
    np.testing.assert_array_equal(avg.values, [[1j, 3j], [2j, 4j]])
    assert (avg.n_valid == 2).all()
    assert (restored.data["avg"].sel(slot="late").n_valid == 0).all()
    assert restored.data.at(1).fields["sum"].values[0] == 6j
    assert len(list(restored.data.points())) == 4
    result = restored.data.at(0)
    lab.archive.commit(result)
    with pytest.raises(ValueError, match="Conflicting"):
        lab.archive.commit(replace(result, evidence={"changed": True}))
    with pytest.raises(ValueError, match="No open run"):
        lab.archive.start(result.key._replace(attempt=1))
    with pytest.raises(ValueError, match="No open run"):
        lab.archive.finish(run.id, "canceled")
    assert lab.archive.open(run.id).info["attempts"] == {"ok": 4}


def test_scalar_and_nanosecond_axis(tmp_path):
    """A scalar shot batch and an explicit nanosecond axis both round-trip."""
    lab = local(tmp_path)
    delay = np.array([0.0, 2e-9, 4e-9, 6e-9])
    exp = sample(
        axes=(Axis("t", delay, "s"),), bindings={"Q0.width": Column(("t",), delay, "s")}
    )
    run = lab.run(exp)
    assert run.data["avg"].coords["t"].tobytes() == delay.tobytes()
    scalar = lab.run(sample(axes=(), bindings={}, overrides={"Q0.width": 1}))
    assert scalar.plan.step(0).point.pos == ()
    assert scalar.data["iq"].values.shape == (3, 2)


def test_rejection_retry_skip_and_unknown(tmp_path):
    """Only explicit pre-trigger rejection is safe for automatic retry."""
    calls = []

    def program(step):
        calls.append(step.point.step_id)
        if len(calls) == 1:
            raise Rejected("not started")
        if step.point.step_id == 2:
            raise TimeoutError("lost acknowledgement")
        return signal(step)

    lab = local(tmp_path, program)
    run = lab.run(sample(), retries=3, include=lambda p: p.step_id != 1)
    assert calls == [0, 0, 2]
    assert run.execution_status == "unknown"
    assert [a["status"] for a in run.attempts()] == ["failed", "ok", "skipped", "unknown"]
    assert run.data.at(0).key.attempt == 1
    with pytest.raises(KeyError):
        run.data.at(0, attempt=0)
    with pytest.raises(RuntimeError, match="INCOMPLETE"):
        lab.archive.open(run.id)
    partial = lab.archive.open(run.id, allow_partial=True)
    assert not partial.data["iq"].valid[0, 1:].any()
    assert not partial.data["iq"].valid[1].any()


def test_cancel_and_concurrent_key(tmp_path):
    """One owner per key, including a duplicate submitted during acquisition."""
    entered, release = Event(), Event()

    def blocked(step):
        entered.set()
        assert release.wait(10)
        return signal(step)

    lab = local(tmp_path, blocked)
    plan = lab.prepare(sample())
    first = lab.submit(plan, workflow_id="one", key="scan")
    try:
        assert entered.wait(10)
        duplicate = lab.submit(plan, workflow_id="one", key="scan")
        assert duplicate.id == first.id
        assert duplicate.wait(5).execution_status == "running"
        first.cancel()
    finally:
        release.set()
    run = first.wait(10)
    assert run.execution_status == "canceled"
    assert first.progress()["attempts"] == {"ok": 1}


def test_archive_failure_never_reexecutes(tmp_path, monkeypatch):
    """A failed publication preserves the run identity and separate outcomes."""
    lab = local(tmp_path)

    def fail(_):
        raise OSError("write failed")

    monkeypatch.setattr(lab.archive, "commit", fail)
    run = lab.run(sample(), retries=2, workflow_id="wf", key="k")
    assert (run.execution_status, run.archive_status) == ("acquired", "failed")
    assert len(run.attempts()) == 1
    assert lab.run(sample(), workflow_id="wf", key="k").id == run.id
    assert len(run.attempts()) == 1


def test_invalid_result_does_not_publish_partial_fields(tmp_path):
    """Bad shape in one field invalidates every field of this attempt."""
    lab = local(tmp_path, lambda _: {"iq": np.arange(3)})
    run = lab.run(sample(), retries=2)
    assert run.execution_status == "failed"
    assert "expected" in run.info["error"]
    assert run.info["attempts"] == {"failed": 1}
    with pytest.raises(KeyError):
        run.data.at(0)
    with pytest.raises(KeyError):
        _ = run.data["avg"]


def test_snapshot_json_types_and_changed_plan(tmp_path):
    """Equal Python numbers of different JSON types must not bypass validation."""
    lab = local(tmp_path)
    lab.config.commit({"enabled": True}, expected_revision=0)
    altered = lab.config.snapshot().overlay({"enabled": 1})
    with pytest.raises(ValueError, match="CONFLICT"):
        lab.submit(lab.prepare(sample(), snapshot=altered))
    plan = lab.prepare(sample())
    plan.experiment.axes[0].values.dtype = np.float64
    with pytest.raises(ValueError, match="PLAN_CHANGED"):
        lab.submit(plan)
