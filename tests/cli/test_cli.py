"""Offline contract checks for both QuLab command adapters."""

import json
import subprocess
import sys

import click
import numpy as np
import pytest
from click.testing import CliRunner

from qulab.cli.commands import cli
from qulab.cli.operations import OPERATIONS


def _response(args, stdin=None, status=0):
    result = CliRunner().invoke(cli, args, input=stdin)
    assert result.exit_code == status, (result.output, result.exception)
    assert len(result.output.splitlines()) == 1, result.output
    report = json.loads(result.output)
    assert report["version"] == 1 and report["ok"] == (status == 0)
    assert (report["error"] is None) == (status == 0)
    if status:
        assert report["data"] is None
        return report["error"]
    return report["data"]


def _call(name, params, status=0):
    data = _response(["call", name, "--input", "-"], json.dumps(params), status)
    if status == 0:
        assert set(data) == set(OPERATIONS[name].fields)
    return data


def _request():
    return {
        "key": "pilot",
        "kind": "t1_probe.v1",
        "qubits": ["Q0", "Q1"],
        "shots": 16,
        "delay_s": 1e-6,
    }


def _simulation(root, workflow="measure"):
    request = _request()
    plan = _call("sim.plan", {"request": request})
    return {
        "plan_id": plan["plan_id"],
        "root": str(root),
        "request": request,
        "workflow_id": workflow,
    }


def test_schema_and_help():
    """Discovery lists only explicitly registered operations, with no device access."""
    catalog = _response(["schema"])
    assert {op["name"] for op in catalog["operations"]} == set(OPERATIONS)
    assert all(op["effect"] for op in catalog["operations"])
    schema = _response(["schema", "runs.list"])
    assert schema["input_schema"]["required"] == ["root"]
    assert not schema["input_schema"]["additionalProperties"]
    assert _response(["--json"]) == catalog
    assert _response(["schema", "device.virtual"])["effect"] == "none"
    assert "schema" in _call("sim.describe", {"kind": "s21.v1"})
    for args in ([], ["sim"], ["runs", "read"], ["device", "virtual"], ["storage"]):
        result = CliRunner().invoke(cli, [*args, "--help"])
        assert result.exit_code == 0 and "Usage:" in result.output


@pytest.mark.parametrize(
    "args",
    [
        ["call", "missing"],
        ["schema", "missing"],
        ["call"],
        ["call", "runs.list", "--bad"],
        ["--json", "runs", "show"],
        ["runs", "list", "--json", "--limit", "X"],
        ["--json", "boot"],
        ["boot", "--json"],
        ["--json", "runs"],
        ["--json", "storage", "doc", "delete", "1"],
        ["runs", "list", "--json", "--json"],
        ["call", "device.virtual", "--input", '{"x":1,"x":2}'],
        ["call", "device.virtual", "--input", "NaN"],
        ["call", "runs.list", "--input", "[]"],
        ["call", "runs.list", "--input", '{"root":"here","limit":"2"}'],
    ],
)
def test_machine_errors(args):
    """Invalid requests yield a single JSON error, no interactive prompts or tracebacks."""
    assert _response(args, status=2)["code"] == "invalid_input"


def test_cross_process(tmp_path):
    """An agent can copy a discovered example, preview, run, and read from fresh processes."""

    def invoke(*args, params=None):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "qulab", *args],
            input=json.dumps(params) if params is not None else None,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        assert len(result.stdout.splitlines()) == 1
        reply = json.loads(result.stdout)
        assert reply["ok"] and reply["operation"] == (
            args[-1] if args[0] == "call" else "schema"
        )
        return reply["data"]

    spec = invoke("schema", "sim.plan")
    request = spec["input_schema"]["properties"]["request"]["examples"][0]
    plan = invoke("call", "--input", "-", "sim.plan", params={"request": request})
    args = {
        "request": request,
        "workflow_id": "cli",
        "plan_id": plan["plan_id"],
        "root": str(tmp_path),
    }
    run = invoke("call", "--input", "-", "sim.run", params=args)
    assert run["storage"] == "sealed"
    select = {
        "root": str(tmp_path),
        "run_id": run["run_id"],
        "field": "population",
        "sel": {"readout": "Q0"},
    }
    preview = invoke("call", "--input", "-", "runs.preview", params=select)
    assert preview["valid"] == [True, True] and preview["values"][0] == 0


def test_read_only(tmp_path):
    """Missing journals stay absent, including during failed submissions."""
    root = tmp_path / "missing"
    spec = _simulation(root)
    assert _call("runs.list", {"root": str(root)}, 3)["code"] == "not_found"
    assert _call("sim.run", {**spec, "plan_id": "changed"}, 4)["code"] == "conflict"
    assert not root.exists()
    bad = _call("sim.run", {**spec, "workflow_id": " "}, 2)
    assert bad["details"][0]["loc"] == ["workflow_id"]
    assert not root.exists()


def test_idempotency(tmp_path):
    """A stable request key never acquires a second time."""
    root = tmp_path / "库"
    spec = _simulation(root)
    created = _call("sim.run", spec)
    assert created["execution"] == "completed"
    assert _call("sim.run", spec) == created
    recovered = _call("runs.list", {"root": str(root), "workflow": "measure", "key": "pilot"})
    assert [row["id"] for row in recovered["items"]] == [created["run_id"]]
    changed = {**spec["request"], "shots": 32}
    new_plan = _call("sim.plan", {"request": changed})
    revised = {**spec, "request": changed, "plan_id": new_plan["plan_id"]}
    assert _call("sim.run", revised, 4)["code"] == "conflict"


def test_round_trip(tmp_path):
    """Export selected values and transfer a full run without overwriting files."""
    root = tmp_path / "库"
    created = _call("sim.run", _simulation(root))
    query = {"root": str(root), "run_id": created["run_id"]}
    report = _call("runs.show", query)
    assert report["plan"]["fields"]["population"]["shape"] == [2, 2]
    assert report["run"]["attempts"] == {"ok": 2}
    point = _call("runs.step", {**query, "step": 0, "config_key": "Q0.Measure.frequency"})
    assert point["attempts"][0]["status"] == "ok"
    assert point["config"]["Q0.Measure.frequency"] == 6700e6
    assert _call("runs.step", {**query, "step": 2}, 2)["code"] == "invalid_input"
    out = tmp_path / "slice.npz"
    selected = {**query, "out": str(out), "field": "population", "sel": {"readout": "Q0"}}
    result = _call("runs.read", selected)
    assert result["shape"] == [2] and result["dims"] == ["prep"]
    previous = out.read_bytes()
    with np.load(out, allow_pickle=False) as loaded:
        assert np.shape(loaded["values"]) == (2,)
    assert _call("runs.read", selected, 4)["code"] == "conflict"
    assert previous == out.read_bytes()
    assert _call("storage.check", {"root": str(root), "full": True})["healthy"]
    package = tmp_path / "bundle"
    _call("runs.export", {**query, "out": str(package)})
    imports = _call("runs.import", {"root": str(tmp_path / "copy"), "source": str(package)})
    assert imports["run_ids"] == [created["run_id"]]


def test_preview_limits(tmp_path, monkeypatch):
    """Reject large grids before decoding any samples, and preserve complex scalars."""
    from qulab.experiment import dataset  # pylint: disable=import-outside-toplevel

    request = {
        "kind": "s21.v1",
        "key": "test",
        "qubits": ["Q0"],
        "shots": 8,
        "repeats": 1,
        "centers_hz": {"Q0": 6.7e9},
        "offsets_hz": {"start": -32, "stop": 32, "points": 65},
    }
    plan = _call("sim.plan", {"request": request})
    run = _call(
        "sim.run",
        {
            "root": str(tmp_path),
            "request": request,
            "plan_id": plan["plan_id"],
            "workflow_id": "w",
        },
    )
    query = {"root": str(tmp_path), "run_id": run["run_id"], "field": "iq_avg"}
    one = _call("runs.preview", {**query, "isel": {"repeat": 0, "df": 1, "readout": 0}})
    assert one["shape"] == [] and one["valid"] and one["n_valid"] == 8
    assert set(one["values"]) == {"real", "imag"}
    window = _call(
        "runs.preview",
        {
            **query,
            "isel": {"repeat": 0},
            "sel": {"readout": "Q0", "df": {"start": -1, "stop": 1}},
        },
    )
    assert window["coords"] == {"df": [-1, 0, 1]} and window["shape"] == [3]
    assert window["fixed"] == {"repeat": 0, "readout": "Q0"}
    with monkeypatch.context() as patch:
        patch.setattr(dataset, "decode", lambda *_: pytest.fail("unexpected sample read"))
        assert "64" in _call("runs.preview", query, 2)["message"]
        assert (
            _call("runs.show", {k: query[k] for k in ("root", "run_id")})["plan"]["points"]
            == 65
        )
        for invalid in (True, {"step": 0}, {"start": "2"}, {"stop": 1, "oops": 3}):
            assert (
                _call("runs.preview", {**query, "isel": {"df": invalid}}, 2)["code"]
                == "invalid_input"
            )


def test_filter_and_csv(tmp_path):
    """Filter frozen values, then export just one point through the flag interface."""
    run = _call("sim.run", _simulation(tmp_path))
    query = {"root": str(tmp_path), "shots": 16, "field": "population"}
    where = {"request.shots": 16, "inputs.delay_s": {"start": 1e-6, "stop": 3e-6}}
    hits = _call("runs.list", {**query, "where": where})
    assert [hit["id"] for hit in hits["items"]] == [run["run_id"]]
    assert not _call("runs.list", {**query, "where": {"request.shots": 8}})["items"]
    assert _call("runs.list", {**query, "where": {"invalid": 1}}, 2)["code"] == "invalid_input"
    output = tmp_path / "q1.csv"
    data = _response(
        [
            "runs",
            "read",
            "--root",
            str(tmp_path),
            "--field",
            "population",
            "--run-id",
            run["run_id"],
            "--isel",
            '{"prep":{"start":1}}',
            "--sel",
            '{"readout":"Q1"}',
            "--out",
            str(output),
            "--json",
        ]
    )
    assert data["shape"] == [1]
    assert len(output.read_text(encoding="utf-8").splitlines()) == 2


def test_flags_and_paging(tmp_path):
    """Flags, inline JSON, stdin and files call the same implementation."""
    root = tmp_path / "runs"
    spec = _simulation(root)
    first = _call("sim.run", spec)
    second = _call("sim.run", {**spec, "workflow_id": "another"})
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"root": str(root), "limit": 1}), encoding="utf-8")
    page = _response(["call", "runs.list", "--input", f"@{request}"])
    assert page["next_offset"] == 1
    assert page == _response(["--json", "runs", "list", "--root", str(root), "--limit", "1"])
    assert page["items"][0]["id"] == second["run_id"]
    tail = _call("runs.list", {"root": str(root), "limit": 1, "offset": 1})
    assert tail["next_offset"] is None and tail["items"][0]["id"] == first["run_id"]
    direct = _response(["sim", "plan", "--request", json.dumps(_request()), "--json"])
    assert direct["plan_id"] == spec["plan_id"]
    result = CliRunner().invoke(cli, ["runs", "list", "--root", str(root)])
    assert result.exit_code == 0 and first["run_id"] in result.output


@pytest.mark.parametrize("kind", ["doc", "dataset"])
def test_storage_path(monkeypatch, tmp_path, kind):
    """The legacy storage adapter honors QULAB_DATA and does not initialize on query."""
    root = tmp_path / kind
    monkeypatch.setenv("QULAB_DATA", str(root))
    runner = CliRunner()
    query = ["storage", kind, "query"]
    absent = runner.invoke(cli, query)
    assert absent.exit_code and "Cannot open storage" in absent.output
    assert not root.exists()
    result = runner.invoke(cli, ["storage", kind, "create", "demo"])
    assert result.exit_code == 0, result.exception
    assert (root / "storage.db").is_file()
    found = runner.invoke(cli, query)
    assert found.exit_code == 0 and "demo" in found.output


def test_lazy_completion(monkeypatch):
    """Offering a command name should not resolve any of the optional entry points."""
    pytest.importorskip("click.shell_completion")
    monkeypatch.setattr(cli, "get_command", lambda *_: pytest.fail("Unexpected import"))
    ctx = click.Context(cli)
    names = {item.value for item in cli.shell_complete(ctx, "")}
    assert {"runs", "storage", "monitor", "schema"} <= names
    assert "boot" not in names
    assert "--json" in {item.value for item in cli.shell_complete(ctx, "--j")}


@pytest.mark.parametrize("command", ["schema", "--help"])
def test_cold_discovery(command):
    """Use a fresh interpreter so imports from other tests cannot hide a dependency."""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "importtime", "-m", "qulab", command],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    if command == "schema":
        assert json.loads(result.stdout)["ok"]
    else:
        assert "Usage:" in result.stdout and "boot" not in result.stdout
    for module in (
        "qulab.executor",
        "qulab.scan",
        "qulab.visualization",
        "qulab.device",
        "qurpc",
        "qulab.sys",
        "qulab.experiment",
        "qulab.storage",
        "matplotlib.pyplot",
    ):
        assert module not in result.stderr
