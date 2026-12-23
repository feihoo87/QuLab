"""Process-boundary task API and operator-published plans."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread

import pytest
from click.testing import CliRunner

from qulab.cli.commands import cli
from qulab.experiment import (
    Archive,
    Axis,
    ConfigStore,
    Experiment,
    Lab,
    Simulator,
    TaskWorker,
    mean,
)


def _call(action, params, status=0):
    result = CliRunner().invoke(
        cli, ["call", "tasks." + action, "--input", "-"], input=json.dumps(params)
    )
    assert result.exit_code == status, (result.output, result.exception)
    reply = json.loads(result.stdout)
    assert reply["operation"] == "tasks." + action
    return reply["error"] if status else reply["data"]


def _process(operation, params):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "qulab", "call", operation, "--input", "-"],
        input=json.dumps(params),
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert len(result.stdout.splitlines()) == 1
    return json.loads(result.stdout)["data"]


@pytest.fixture(name="spec")
def _spec(tmp_path):
    request = {
        "kind": "t1_probe.v1",
        "key": "one",
        "qubits": ["Q0"],
        "delay_s": 1e-6,
        "shots": 16,
    }
    result = CliRunner().invoke(
        cli, ["sim", "plan", "--request", json.dumps(request), "--json"]
    )
    plan_id = json.loads(result.output)["data"]["plan_id"]
    return {
        "root": str(tmp_path / "runs"),
        "request": request,
        "plan_id": plan_id,
        "workflow_id": "demo",
    }


def test_async_across_processes(spec):
    """The submitting CLI exits, a separate CLI observes the task and its archived data."""
    first = _process("tasks.submit", spec)
    assert first["created"]
    query = {"root": spec["root"], "run_id": first["task"]["run_id"]}
    done = _process("tasks.wait", {**query, "timeout": 10})["task"]
    assert (
        done["terminal"] and done["state"] == "completed" and done["done"] == done["total"] == 2
    )
    assert done["worker_pid"] and done["acquired"]
    assert _call("submit", spec) == {"task": done, "created": False}
    assert _call("cancel", query)["task"] == done
    assert _process("runs.show", query)["run"]["attempts"] == {"ok": 2}
    assert _call("resources", {"root": spec["root"]})["resources"][0]["run_id"] is None


def test_deferred_and_conflict(spec):
    """A deferred submission can be canceled before there is any worker or intent."""
    root = {"root": spec["root"]}
    assert _call("list", root, 3)["code"] == "not_found"
    assert _call("submit", {**spec, "plan_id": "bad"}, 4)["code"] == "conflict"
    args = {**spec, "defer": True, "machine": "rig", "sample": "chip"}
    first = _call("submit", args)["task"]
    second = _call("submit", {**args, "workflow_id": "another"})["task"]
    assert first["position"] == 1 and second["position"] == 2
    assert not _call("submit", args)["created"]
    assert _call("submit", {**args, "sample": "other"}, 4)["code"] == "conflict"
    page = _call("list", {**root, "limit": 1, "state": "queued"})
    assert page["next_offset"] == 1 and page["items"][0] == second
    query = {**root, "run_id": first["run_id"]}
    assert _call("wait", {**query, "timeout": 0})["task"] == first
    canceled = _call("cancel", query)["task"]
    assert canceled["state"] == "canceled" and canceled["terminal"] and not canceled["acquired"]
    assert _call("cancel", query)["task"] == canceled
    assert _call("resources", root)["resources"][0]["queued"] == 1
    result = CliRunner().invoke(
        cli, ["tasks", "show", "--root", root["root"], "--run-id", second["run_id"], "--json"]
    )
    assert json.loads(result.stdout)["data"]["task"]["position"] == 1
    assert _process("tasks.start", root)["pid"] > 0
    assert (
        _call("wait", {**root, "run_id": second["run_id"], "timeout": 10})["task"]["done"] == 2
    )
    assert Archive(root["root"], read_only=True).inspect(first["run_id"])["attempts"] == {}


def test_operator_approved(tmp_path):
    """Caller cannot supply code or settings, and active cancellation spans processes."""
    entered, release = Event(), Event()

    def probe(_):
        entered.set()
        assert release.wait(12)
        return {"signal": [1]}

    lab = Lab(ConfigStore({}), Simulator({"probe": probe}, version="1"), Archive(tmp_path))
    worker = TaskWorker(lab, "line1")
    plan = lab.prepare(
        Experiment(
            name="test",
            program="probe",
            shots=1,
            axes=(Axis("x", [0, 1, 2]),),
            outputs={"v": mean("signal")},
        )
    )
    worker.publish(plan)
    root = {"root": str(tmp_path)}
    row = _call("plans", root)["plans"][0]
    assert row["plan_id"] == plan.plan_id and "config" not in row
    spec = {
        **root,
        "resource": "line1",
        "plan_id": row["plan_id"],
        "key": "a",
        "workflow_id": "w",
    }
    assert _call("submit", {**spec, "request": {}}, 2)["code"] == "invalid_input"
    assert _call("submit", {**spec, "plan_id": "unknown"}, 3)["code"] == "not_found"
    assert _call("submit", {**spec, "script": "unknown"}, 2)["code"] == "invalid_input"
    uid = _call("submit", spec)["task"]["run_id"]
    thread = Thread(target=worker.drain)
    thread.start()
    try:
        assert entered.wait(5)
        assert _call("resources", root)["resources"][0]["run_id"] == uid
        query = {**root, "run_id": uid}
        assert _process("tasks.cancel", query)["task"]["state"] == "cancel_requested"
    finally:
        release.set()
        thread.join(5)
    report = _call("show", query)["task"]
    assert report["state"] == "canceled" and report["done"] == 1
    assert lab.archive.inspect(uid)["attempts"] == {"ok": 1}


def test_simultaneous_first_submit(spec):
    """Two fresh CLI processes racing a cold archive must claim one workflow slot."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        submissions = list(
            pool.map(lambda _: _process("tasks.submit", {**spec, "defer": True}), range(2))
        )
    assert sorted(row["created"] for row in submissions) == [False, True]
    assert len({row["task"]["run_id"] for row in submissions}) == 1
    page = _call("list", {"root": spec["root"], "workflow_id": "demo", "key": "one"})
    assert len(page["items"]) == 1
