"""Native dataset and experiment journal share data, checks and transaction boundaries."""

import sqlite3

import numpy as np
import pytest

from qulab.experiment import (
    Archive,
    AttemptKey,
    Axis,
    ConfigStore,
    Experiment,
    Field,
    Lab,
    Simulator,
    mean,
    record,
)
from qulab.storage import LocalStorage, StorageIntegrityError, verify_storage, _blocks


def _prepare(directory):
    def measure(step):
        return {
            "v": Field(np.array([step.point.step_id, 2, 4], dtype="f4"), [True, False, True])
        }

    store = LocalStorage(directory)
    lab = Lab(ConfigStore({}), Simulator({"test": measure}, version="blocks"), Archive(store))
    plan = lab.prepare(
        Experiment(
            name="demo",
            program="test",
            axes=(Axis("x", range(5)),),
            shots=3,
            outputs={"raw": record("v"), "avg": mean("v")},
        )
    )
    return store, lab, plan


def test_one_copy_and_dataset_ownership(tmp_path):
    """Both public APIs read the exact same files, including after a sparse transfer."""
    store, lab, plan = _prepare(tmp_path / "source")
    run = lab.run(plan, include=lambda p: p.step_id != 2)
    assert run.archive.storage is store
    assert run.archive.path == store.base_path / "storage.db"
    assert not (store.base_path / "runs.sqlite3").exists()
    native = store.get_dataset(run.dataset_id)
    assert native.description["run_id"] == run.id
    assert list(store.query_datasets(name="demo"))[0].id == native.id
    raw = native.get_array("raw")
    assert [len(v) for _, v in raw.iter_blocks()] == [2, 2]
    np.testing.assert_array_equal(raw.toarray(masked=True).mask, ~run.data["raw"].valid)
    assert run.data.at(3).fields["avg"].n_valid == 2
    with pytest.raises(PermissionError):
        native.append((10,), {"raw": np.zeros(3)})
    with pytest.raises(PermissionError):
        native.delete()
    readonly = Archive(store, read_only=True)
    copy = Archive(tmp_path / "copy").import_run(
        readonly.open(run.id).export(tmp_path / "portable")
    )
    assert copy.id == run.id and [
        len(v) for _, v in copy.dataset.get_array("raw").iter_blocks()
    ] == [2, 2]
    np.testing.assert_array_equal(copy.data["raw"].valid, run.data["raw"].valid)
    check = verify_storage(store.base_path, full=True)
    assert not check["errors"] and check["records_verified"] == 8
    with raw.file.open("r+b") as stream:
        stream.write(b"X")
    with pytest.raises(StorageIntegrityError):
        run.data.at(0)
    assert run.data.at(1).fields["raw"].values[0] == 1
    assert verify_storage(store.base_path, full=True)["errors"]


def test_commit_rollback_and_seal_snapshot(tmp_path):
    """Inject failure after files and index writes, then check old and new readers."""
    store, lab, plan = _prepare(tmp_path)
    db = lab.archive
    uid, _ = db.claim(plan, "wf", "point")

    def point(i):
        key = AttemptKey(uid, i, 0)
        db.start(key)
        return lab.backend.execute(plan.step(i), key=key)

    db.commit(point(0))
    partial = db.open(uid, allow_partial=True)
    snapshot = partial.dataset.get_array("raw")
    db.commit(point(1))
    trial = point(2)
    with db.transaction() as tx:
        tx.execute(
            "CREATE TRIGGER reject BEFORE UPDATE OF status ON attempts "
            "BEGIN SELECT raise(ABORT,'rollback'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="rollback"):
        db.commit(trial)
    assert partial.attempts(2)[0]["status"] == "unknown"
    assert partial.dataset.get_array("raw").positions() == [(0,), (1,)]
    with db.transaction() as tx:
        assert not tx.execute("SELECT 1 FROM fields WHERE step=2").fetchone()
        tx.execute("DROP TRIGGER reject")
    db.commit(trial)
    db.commit(point(3))
    db.finish(uid, "canceled")
    db.commit(trial)
    assert snapshot.positions() == [(0,)]
    assert snapshot.at((0,))[0] == 0
    with pytest.raises(KeyError):
        snapshot.at((1,))
    current = partial.dataset.get_array("raw")
    assert [len(a) for _, a in current.iter_blocks()] == [2, 2]
    assert [p.key.step_id for p in partial.data.points()] == [0, 1, 2, 3]
    report = verify_storage(store.base_path, full=True)
    assert not report["errors"] and report["warnings"]


def test_complete_field_reads_one_block(tmp_path, monkeypatch):
    """A full scan uses one range. Projection verifies only the requested point."""
    store, lab, plan = _prepare(tmp_path)
    run = lab.run(plan)
    calls = []
    read = _blocks.read

    def watch(stream, row, index=None):
        calls.append((row.span, index))
        return read(stream, row, index)

    monkeypatch.setattr(_blocks, "read", watch)
    assert run.data["raw"].values.shape == (5, 3)
    assert calls == [(5, None)]
    run.data.read("raw", isel={"x": 2})
    assert calls[-1] == (5, 2)
    with run.archive.transaction() as tx:
        tx.execute("DELETE FROM fields WHERE step=3 AND name='raw'")
    assert "Missing field reference" in verify_storage(store.base_path)["errors"][0]
