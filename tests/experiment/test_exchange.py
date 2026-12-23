"""Check the 0.1 bundle independently of the journal reader."""

import hashlib
import json

import pytest

from qulab.experiment.demo import CENTERS, export_fixture, locate, pilot, synthetic_lab


@pytest.mark.parametrize("workflow", [locate, pilot])
def test_export(tmp_path, workflow):
    """Check the descriptor, typed payloads and workflow identity."""
    lab = synthetic_lab(tmp_path)
    plan = lab.resume("wf", workflow, tuple(CENTERS))
    run = lab.run(plan, workflow_id="wf")
    path = export_fixture(run, tmp_path / "bundle")
    with pytest.raises(FileExistsError):
        export_fixture(run, path)
    raw = (path / "manifest.json").read_bytes()
    assert (path / "manifest.sha256").read_bytes() == (
        hashlib.sha256(raw).hexdigest() + "\n"
    ).encode()
    doc = json.loads(raw)
    assert doc["run"]["mode"] == "simulation"
    assert doc["run"]["key"] == plan.request["key"]
    assert doc["dimensions"]["row"] == plan.experiment.size
    assert doc["artifacts"]["plan"]["sha256"] == plan.plan_id
    assert doc["nodes"]["readout"]["values"] == list(CENTERS)
    for entry in (path / "objects").iterdir():
        assert entry.name == hashlib.sha256(entry.read_bytes()).hexdigest()
    _check_fields(path, doc, run)


def _check_fields(path, doc, run):
    for name, field in doc["fields"].items():
        assert doc["nodes"][field["value"]]["dims"] == ["row", "readout"]
        expected = run.data[name]
        for attr, values in (
            ("valid", expected.valid),
            ("n_valid", expected.n_valid),
            ("value", expected.values),
        ):
            (chunk,) = doc["nodes"][field[attr]]["chunks"]
            assert chunk["length"] == values.size
            actual = (path / "objects" / chunk["sha256"]).read_bytes()
            assert actual == values.astype(values.dtype.newbyteorder("<")).tobytes()


def test_filtered_grid_rejected(tmp_path):
    """A subset must never be advertised as a complete grid."""
    lab = synthetic_lab(tmp_path)
    plan = lab.resume("wf", pilot, tuple(CENTERS))
    run = lab.run(plan, include=lambda p: p.step_id != 0)
    path = tmp_path / "bundle"
    with pytest.raises(ValueError, match="complete"):
        export_fixture(run, path)
    assert not path.exists()
