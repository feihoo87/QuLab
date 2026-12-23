"""Round trips across disconnected archives and negative import cases."""

import hashlib
import json
from dataclasses import replace

import numpy as np
import pytest

from qulab.storage import StorageIntegrityError

from qulab.experiment import (
    Archive,
    Axis,
    Column,
    ConfigStore,
    Experiment,
    Field,
    Lab,
    Output,
    Rejected,
    Simulator,
    mean,
    record,
    total,
)
from qulab.experiment import exchange
from qulab.experiment.legacy import legacy_layout
from qulab.experiment.demo import CENTERS, locate, synthetic_lab


def _prepare(path):
    calls = []

    def measure(step):
        calls.append(step.point.step_id)
        if len(calls) == 1:
            raise Rejected("pre-trigger")
        if step.point.step_id == 4:
            raise TimeoutError("unconfirmed")
        values = np.array([complex(-0.0, step.point.step_id), 1j, 2j, 3j], dtype="c8")
        return {"p": Field(values, [True, False, True, True])}

    exp = Experiment(
        name="d",
        program="test",
        shots=4,
        axes=(Axis("时延", [0.0, 2e-9, 4e-9, 6e-9, 8e-9], "s"),),
        outputs={"原始": record("p"), "avg": mean("p"), "sum": total("p")},
        overrides={"Q0.amp": 0.1},
        inputs={"options": ["q", True]},
        bindings={"Q0.t": Column(("时延",), [0, 1, 2, 3, 4], "ns")},
    )
    lab = Lab(
        ConfigStore({"Q0": {"amp": 0.2, "id": None}}),
        Simulator({"test": measure}, version="test"),
        Archive(path),
    )
    return lab, exp


def test_incomplete_roundtrip(tmp_path, monkeypatch):
    """A retry, a skip and an ambiguous acquisition survive transfer exactly."""
    monkeypatch.setattr(exchange, "BLOCK", 1)
    lab, exp = _prepare(tmp_path / "first")
    run = lab.run(exp, include=lambda p: p.step_id != 1, retries=2)
    assert run.execution_status == "unknown"
    lab.archive.set_tags(run.id, ["round", "test"])
    root = run.export(tmp_path / "out")
    doc = json.loads((root / "manifest.json").read_text())
    assert doc["dimensions"]["row"] == 3
    assert len(doc["nodes"][doc["fields"]["avg"]["value"]]["chunks"]) == 3
    target = Archive(tmp_path / "second")
    copy = target.import_run(root)
    assert copy.id == run.id
    assert copy.attempts() == run.attempts()
    assert copy.execution_status == "unknown"
    assert copy.plan.plan_id == run.plan.plan_id
    assert target.search(tags=["round"])[0]["id"] == run.id
    assert copy.config_at(2).require("Q0.t") == 2
    assert copy.data.at(0).key.attempt == 1
    assert not copy.data["原始"].valid[1].any()
    for name in run.data.keys():
        a, b = run.data[name], copy.data[name]
        assert a.values.data.tobytes() == b.values.data.tobytes()
        np.testing.assert_array_equal(a.valid, b.valid)
        np.testing.assert_array_equal(a.n_valid.filled(999), b.n_valid.filled(999))
    assert target.import_run(root).id == run.id
    assert target.count() == 1
    with pytest.raises(RuntimeError, match="INCOMPLETE"):
        target.open(run.id)
    assert (root / "manifest.json").read_bytes() == (
        copy.export(tmp_path / "again") / "manifest.json"
    ).read_bytes()


def test_collection_and_workflow(tmp_path):
    """Two related runs replay in the destination. Conflicting histories fail atomically."""
    lab = synthetic_lab(tmp_path / "a")
    for _ in range(2):
        plan = lab.resume("wf", locate, tuple(CENTERS))
        lab.run(plan, workflow_id="wf")
    lab.run(plan)
    root = lab.archive.export_runs(tmp_path / "batch", workflow="wf")
    other = synthetic_lab(tmp_path / "b")
    ids = other.archive.import_runs(root)
    assert len(ids) == 2
    assert ids == other.archive.import_runs(root)
    assert other.archive.count() == 2
    assert other.resume("wf", locate, tuple(CENTERS))["excluded"] == ("Q2",)
    conflict = synthetic_lab(tmp_path / "c")
    conflict.run(plan, workflow_id="wf")
    with pytest.raises(ValueError, match="conflict"):
        conflict.archive.import_runs(root)
    assert conflict.archive.count() == 1
    doc = json.loads((root / "1" / "manifest.json").read_text())
    ref = doc["nodes"][doc["fields"]["iq_avg"]["value"]]["chunks"][0]
    (root / "1" / "objects" / ref["sha256"]).write_bytes(b"lost")
    empty = Archive(tmp_path / "d")
    with pytest.raises(ValueError, match="checksum"):
        empty.import_runs(root)
    assert empty.count() == 0


def test_empty_and_scalar(tmp_path):
    """No result rows and zero-dimensional grids have distinct representations."""
    lab, exp = _prepare(tmp_path / "a")
    scalar = replace(exp, axes=(), bindings={})
    dest = Archive(tmp_path / "b")
    skipped = lab.run(scalar, include=lambda _: False)
    assert dest.import_run(skipped.export(tmp_path / "empty")).attempts() == skipped.attempts()
    run = lab.run(scalar, retries=1)
    copy = dest.import_run(run.export(tmp_path / "one"))
    assert copy.data["avg"].values.shape == ()
    assert copy.data["avg"].n_valid == 3
    assert copy.data["原始"].values.shape == (4,)


def test_checked_manifest_and_reference(tmp_path):
    """Reject a stale checksum and inconsistent descriptors even after re-hashing."""
    lab, exp = _prepare(tmp_path / "a")
    root = lab.run(exp, retries=1).export(tmp_path / "bundle")
    dest = Archive(tmp_path / "b")
    path = root / "manifest.json"
    doc = json.loads(path.read_text())
    doc["dimensions"]["row"] = 999
    path.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="checksum"):
        dest.import_run(root)
    (root / "manifest.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n")
    with pytest.raises(ValueError, match="disagree"):
        dest.import_run(root)
    doc["artifacts"]["plan"]["sha256"] = "../escape"
    path.write_text(json.dumps(doc))
    (root / "manifest.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest() + "\n")
    with pytest.raises(ValueError, match="Unsafe"):
        dest.import_run(root)
    assert dest.count() == 0


def test_legacy_journalless_template(tmp_path):
    """Archived requests without per-attempt timestamps remain explicitly unknown."""
    lab = synthetic_lab(tmp_path / "old")
    run = lab.run(lab.resume("wf", locate, tuple(CENTERS)))
    root = run.export(tmp_path / "first")
    doc = json.loads((root / "manifest.json").read_bytes())
    legacy_layout(doc, run.plan)
    exchange.write_json(root, "manifest", doc)
    restored = Archive(tmp_path / "new").import_run(root)
    assert restored.info["ended"] is None
    assert restored.attempts(0)[0]["started"] is None
    np.testing.assert_array_equal(restored.data["iq_avg"].values, run.data["iq_avg"].values)


def test_byte_order_and_crc(tmp_path):
    """Native import retains scalar byte order and local reads detect a damaged record."""

    def program(_):
        return {"v": np.array(-0.0, dtype=">f8")}

    lab = Lab(
        ConfigStore({}), Simulator({"v": program}, version="endian"), Archive(tmp_path / "a")
    )
    run = lab.run(
        Experiment(name="v", program="v", shots=1, outputs={"v": Output("v", "value")})
    )
    dest = Archive(tmp_path / "b")
    restored = dest.import_run(run.export(tmp_path / "run"))
    field = restored.data.at(0).fields["v"]
    assert field.values.dtype.str == ">f8" and np.signbit(field.values)
    path = restored.dataset.get_array("v").file
    data = path.read_bytes()
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(StorageIntegrityError, match="checksum"):
        restored.data.read("v")
