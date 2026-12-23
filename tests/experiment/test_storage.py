"""Metadata filtering, legacy migration, projections and standalone analysis files."""

import csv
import sqlite3
from dataclasses import replace

import numpy as np
import pytest

from qulab.experiment import (
    Archive,
    Axis,
    ConfigStore,
    Experiment,
    Field,
    FieldView,
    Lab,
    Simulator,
    mean,
    record,
)
from qulab.experiment import dataset
from qulab.experiment.demo import CENTERS, locate, pilot, synthetic_lab


def _grid(directory):
    def program(step):
        x = np.arange(6, dtype="f4").reshape(3, 2) + step.point.step_id * 10
        return {"x": Field(x, [[True, False], [True, True], [True, False]])}

    lab = Lab(
        ConfigStore({"flag": True, "nested": {"value": None}}),
        Simulator({"grid": program}, version="v1"),
        Archive(directory),
    )
    exp = Experiment(
        name="实验",
        program="grid",
        shots=3,
        axes=(Axis("row0", [2, 2, 4]), Axis("delay", [0.0, 2e-9, 4e-9, 6e-9], "s")),
        coords=(Axis("readout", ["Q0", "Q1"]),),
        outputs={"raw": record("x", "readout"), "m": mean("x", "readout")},
    )
    return lab, exp


def test_catalog_and_tags(tmp_path):
    """Filters intersect, lists match alternatives, names and paths remain data."""
    lab = synthetic_lab(tmp_path)
    archive = lab.archive
    first = lab.run(lab.resume("a", locate, tuple(CENTERS)), workflow_id="a")
    second = lab.run(lab.resume("b", pilot, ("Q1",)), workflow_id="b")
    assert archive.set_tags(first.id, ["2026", "test", "test"]) == ["2026", "test"]
    archive.set_tags(second.id, ["test"])
    query = {
        "name": ["S21", "T1Probe"],
        "tags": ["test", "2026"],
        "readout": ["Q0", "Q1"],
        "field": "iq_avg",
        "axis": "df",
        "workflow": "a",
        "key": "coarse",
        "where": {"config.Q0.Measure.frequency": slice(6e9, 7e9), "request.repeats": 3},
    }
    assert archive.count(**query) == 1
    assert archive.search(**query)[0]["id"] == first.id
    assert archive.search()[0]["id"] == second.id
    assert archive.search(offset=1, limit=1)[0]["id"] == first.id
    assert archive.count(since=second.info["started"]) == 1
    assert archive.count(until=second.info["started"]) == 1
    assert archive.count(where={"inputs.delay_s": 4e-6}) == 1
    assert archive.count(text="s2", attempt="ok") == 1
    assert archive.count(name="' OR 1=1 --") == 0
    assert archive.count(text="%") == 0
    assert archive.count(tags=["2026", "absent"]) == 0
    with pytest.raises(ValueError):
        archive.search(unknown=True)
    reopened = Archive(tmp_path, read_only=True)
    assert reopened.inspect(first.id)["tags"] == ["2026", "test"]
    with pytest.raises(sqlite3.OperationalError):
        reopened.set_tags(first.id, [])
    with pytest.raises(FileNotFoundError):
        Archive(tmp_path / "absent", read_only=True)


def test_query_types_and_null(tmp_path):
    """JSON booleans, missing paths and nulls never collapse to numeric zeros."""
    lab, exp = _grid(tmp_path)
    lab.run(exp)
    assert lab.archive.count(where={"config.flag": True, "config.nested.value": None}) == 1
    assert lab.archive.count(where={"config.flag": 1}) == 0
    assert lab.archive.count(where={"config.absent": None}) == 0


def test_project_before_decoding(tmp_path, monkeypatch):
    """Two selected points require exactly two decodes, independently of the grid size."""
    lab, exp = _grid(tmp_path)
    data = lab.run(exp).data
    assert data.describe("raw")["shape"] == (3, 4, 3, 2)
    seen = []
    decode = dataset.decode

    def observe(blob):
        seen.append(len(blob))
        return decode(blob)

    monkeypatch.setattr(dataset, "decode", observe)
    view = data.read(
        "raw",
        isel={"row0": -1, "shot": [2, 0]},
        sel={"delay": slice(2e-9, 4e-9), "readout": ["Q1", "Q0"]},
    )
    assert len(seen) == 2
    assert view.dims == ("delay", "shot", "readout")
    assert view.values.shape == (2, 2, 2)
    assert not view.valid[:, :, 0].any()
    np.testing.assert_array_equal(view.values[:, :, 1], [[94, 90], [104, 100]])
    assert data.read("m", isel={"row0": 0, "delay": 2, "readout": 1}).values.item() == 23
    assert data.read("m", isel={"delay": slice(1, 1)}).values.shape == (3, 0, 2)
    assert data.read("m", sel={"row0": slice(2, 2)}).values.shape == (2, 4, 2)
    assert data.read("m", isel={"row0": [2, 0], "delay": [0, 2]}).values.shape == (2, 2, 2)
    assert data.read("m", isel={"delay": slice(None, None, -1)}).values[0, 0, 0] == 32
    with pytest.raises(KeyError):
        data.read("m", sel={"row0": 2})
    with pytest.raises(ValueError):
        data.read("m", sel={"delay": 0}, isel={"delay": 0})
    assert set(data.at(0, fields="m").fields) == {"m"}
    assert [p.key.step_id for p in data.points(fields=["m"])] == list(range(12))


def test_field_files(tmp_path):
    """Separate analysis files carry labels, masks and real contribution counts."""
    lab, exp = _grid(tmp_path)
    run = lab.run(exp, include=lambda point: point.step_id != 1)
    view = run.data.read("m", isel={"row0": 0})
    assert not view.valid[1].any()
    path = view.to_npz(tmp_path / "view.npz")
    copy = FieldView.from_npz(path)
    assert copy.dims == view.dims
    assert copy.attrs["fixed"] == {"row0": 2}
    assert copy.attrs["coord_units"]["delay"] == "s"
    assert copy.sel(readout="Q1").attrs["fixed"] == {"row0": 2, "readout": "Q1"}
    np.testing.assert_array_equal(copy.coords["delay"], view.coords["delay"])
    np.testing.assert_array_equal(copy.valid, view.valid)
    np.testing.assert_array_equal(copy.n_valid.filled(999), view.n_valid.filled(999))
    assert copy.values.data.tobytes() == view.values.data.tobytes()
    csv_path = copy.to_csv(tmp_path / "view.csv")
    with csv_path.open(encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert rows[1]["n_valid"] == "1"
    assert rows[1]["run_id"] == run.id and rows[1]["coord.row0"] == "2"
    assert rows[2]["value"] == rows[2]["n_valid"] == ""
    assert rows[2]["valid"] == "0"
    with pytest.raises(FileExistsError):
        copy.to_npz(path)


def test_rebuild_catalog_preserves_series(tmp_path):
    """Reopen the same database after removing only the new catalog in this fixture."""
    lab, exp = _grid(tmp_path)
    run = lab.run(replace(exp, axes=()))
    item = run.data.at(0).fields["m"]
    with lab.archive.transaction() as db:
        db.execute("DROP TABLE catalog")
        db.execute("DROP TABLE facets")
    legacy = Archive(tmp_path, read_only=True)
    assert list(legacy.iter_ids(name="实验")) == [run.id]
    assert legacy.count(field="m") == 1
    assert legacy.search()[0]["tags"] == []
    arc = Archive(tmp_path)
    assert arc.count(name="实验", readout="Q1") == 1
    np.testing.assert_array_equal(arc.open(run.id).data["m"].values, item.values)
    arc.commit(run.data.at(0))
