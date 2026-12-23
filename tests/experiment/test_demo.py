"""Check Python/JSON parity and deterministic replay of adaptive workflows."""

import json
import subprocess
import sys
from dataclasses import replace

import pytest
from pydantic import ValidationError

from qulab.experiment import ExecutionPlan
from qulab.experiment.demo import (
    CENTERS,
    S21,
    describe,
    locate,
    parse_request,
    pilot,
    synthetic_lab,
)


def test_python_json_and_validation(tmp_path):
    """Requests validate target names and forbid extra inputs."""
    lab = synthetic_lab(tmp_path)
    args = {
        "key": "coarse",
        "qubits": list(CENTERS),
        "centers_hz": CENTERS,
        "shots": 1024,
        "repeats": 3,
        "offsets_hz": {"start": -10e6, "stop": 10e6, "points": 41},
    }
    assert "centers_hz" in describe("s21.v1")["schema"]["required"]
    request = parse_request(json.dumps({"kind": "s21.v1", **args}))
    plan = lab.prepare(request)
    del request.centers_hz["Q0"]
    with pytest.raises(ValidationError):
        lab.prepare(request)
    unknown = dict(args, qubits=["Q8"], centers_hz={"Q8": 6e9}, kind="s21.v1")
    with pytest.raises(ValueError, match="Unsupported readouts"):
        lab.prepare(parse_request(json.dumps(unknown)))
    assert plan.plan_id == lab.resume("wf", locate, tuple(CENTERS)).plan_id
    assert plan.experiment.size == 123
    assert plan.preview(pos=(0, 20)).config.require("Q1.Measure.frequency") == CENTERS["Q1"]
    for invalid in (
        {"shot": 1},
        {"centers_hz": {"Q0": 1}},
        {"shots": -1},
        {"qubits": ["Q0", "Q0"]},
    ):
        with pytest.raises(ValidationError):
            S21.model_validate_json(json.dumps(args | invalid))


def test_cross_process_resume(tmp_path):
    """Replay in another interpreter cannot submit new work."""
    lab = synthetic_lab(tmp_path)
    plan = lab.resume("wf", locate, tuple(CENTERS))
    run = lab.run(plan, workflow_id="wf")
    assert run.data["iq_avg"].values.shape == (3, 41, 3)
    assert run.info["attempts"] == {"ok": 123}
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "qulab.experiment.demo", str(tmp_path), "--resume", "wf"],
        text=True,
        capture_output=True,
        check=True,
        timeout=45,
    )
    assert "fine 21 points" in proc.stdout
    assert len(lab.archive.history("wf")) == 1
    fine = lab.resume("wf", locate, tuple(CENTERS))
    assert fine.request["qubits"] == ("Q0", "Q1")
    assert lab.run(fine, workflow_id="wf").data["iq_avg"].values.shape == (1, 21, 2)
    assert lab.resume("wf", locate, tuple(CENTERS))["excluded"] == ("Q2",)
    assert lab.run(plan, workflow_id="wf").id == run.id
    with pytest.raises(ValueError, match="PLAN_CONFLICT"):
        lab.run(replace(plan, experiment=replace(plan.experiment, shots=2)), workflow_id="wf")
    with pytest.raises(ValueError, match="HISTORY_DIVERGED"):
        lab.resume("wf", pilot, tuple(CENTERS))
    lab.config.commit({"Q0.Measure.frequency": 1e9}, expected_revision=0)
    with pytest.raises(ValueError, match="HISTORY_DIVERGED"):
        lab.resume("wf", locate, tuple(CENTERS))


def test_pilot(tmp_path):
    """T1 narrowing uses only the previous stage's committed results."""
    lab = synthetic_lab(tmp_path)
    groups = []
    while isinstance(item := lab.resume("wf", pilot, tuple(CENTERS)), ExecutionPlan):
        groups.append(item.request["qubits"])
        assert lab.run(item, workflow_id="wf").execution_status == "completed"
    assert item["unresolved"] == ()
    assert groups == [tuple(CENTERS)] * 3 + [("Q1", "Q2"), ("Q2",)]


def test_unknown_never_resubmitted_on_replay(tmp_path, monkeypatch):
    """A lost acknowledgement halts replay without another acquisition."""
    lab = synthetic_lab(tmp_path)
    calls = []

    def lost(step, *, key):
        calls.append((key, step.point.step_id))
        raise TimeoutError("uncertain")

    monkeypatch.setattr(lab.backend, "execute", lost)
    plan = lab.resume("wf", locate, tuple(CENTERS))
    run = lab.run(plan, workflow_id="wf", retries=3)
    assert (run.execution_status, run.archive_status) == ("unknown", "sealed")
    reopened = synthetic_lab(tmp_path)
    with pytest.raises(RuntimeError, match="INCOMPLETE.*unknown"):
        reopened.resume("wf", locate, tuple(CENTERS))
    assert reopened.run(plan, workflow_id="wf").id == run.id
    assert len(calls) == 1
    assert reopened.archive.inspect(run.id)["attempts"] == {"unknown": 1}
