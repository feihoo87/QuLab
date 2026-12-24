"""Persistent configuration and interprocess write contracts."""

import multiprocessing
from concurrent.futures import ProcessPoolExecutor
import pytest
from qulab.config import ConfigStore, ConfigConflict, DELETE, PersistentConfigStore, path_of
from qulab.storage import LocalStorage, StorageIntegrityError
from qulab.experiment import Archive, Lab, Experiment, Simulator, mean, Axis

INFO = dict(author="agent 1", reason="Rabi fit")
BASE = {"drives": {"Q8": {"amp": 0.25, "frequency": 4e9}}, "n": None}
AMP = "drives.Q8.amp"
RULES = {
    "drives.*.amp": {"required": True, "min": 0, "max": 1, "unit": "FS"},
    "drives.*.frequency": {"readonly": True, "type": "number"},
}


def seed(root):
    return ConfigStore.create(root, BASE, rules=RULES, **INFO)


def test_versions(tmp_path):
    s = seed(tmp_path)
    assert isinstance(s, ConfigStore)
    with pytest.raises(FileExistsError):
        seed(tmp_path)
    with pytest.raises(ValueError, match="outside"):
        s.commit({AMP: 4, "n": 1}, expected_revision=0, **INFO)
    with pytest.raises(ValueError, match="Read-only"):
        s.commit({"drives": {"Q8": {"amp": 0.5, "frequency": 1}}}, expected_revision=0, **INFO)
    with pytest.raises(ValueError):
        s.commit({"drives.Q8": {}, AMP: 0.1}, expected_revision=0, **INFO)
    original = s.snapshot()
    assert original.revision == 0
    key = path_of("rf.box", r"a\b")
    patch = {AMP: 0.4, key: None, "n": DELETE}
    one = s.commit(patch, expected_revision=0, request_key="op", source_run="prior", **INFO)
    assert one.require(key) is None and one.query("n", 4) == 4
    assert s.commit(patch, expected_revision=0, request_key="op", source_run="prior", **INFO) == one
    with pytest.raises(ConfigConflict):
        s.commit({AMP: 0.45}, expected_revision=0, request_key="op", **INFO)
    with pytest.raises(ConfigConflict):
        s.commit({"n": None}, expected_revision=0, **INFO)
    with pytest.raises(ConfigConflict) as err:
        s.commit({"other": 1}, expected_revision=0, rebase=True, watch=["drives"], **INFO)
    assert AMP in err.value.paths
    assert s.history(AMP, source_run="prior")[0]["changes"] == [
        {"path": AMP, "before": 0.25, "after": 0.4}
    ]
    assert s.history("n")[0]["changes"] == [{"path": "n", "before": None}]
    assert s.history(key)[0]["changes"] == [{"path": key, "after": None}]
    assert s.history("drives.Q8.amp", before=1)[0]["revision"] == 0
    two = s.rollback(0, path=AMP, expected_revision=1, **INFO)
    assert two.require(AMP) == 0.25 and "n" not in two.data
    assert s.snapshot(1) == one
    three = s.rollback(0, expected_revision=2, **INFO)
    assert three.data == original.data and s.diff(0) == []
    assert s.history()[0]["origin"]["revision"] == 0
    ro = ConfigStore.open(tmp_path, read_only=True)
    assert ro.snapshot() == three
    with pytest.raises(PermissionError):
        ro.commit({AMP: 0.2}, expected_revision=3, **INFO)


def test_fork_and_parent_replace(tmp_path):
    s = seed(tmp_path)
    b = s.fork("candidate", revision=0, **INFO)
    b.commit({AMP: 0.33}, expected_revision=0, **INFO)
    s.commit({"other": 2}, expected_revision=0, **INFO)
    assert s.merge("candidate", revision=1, expected_revision=1, **INFO).require(AMP) == 0.33
    assert len(PersistentConfigStore.list(tmp_path)) == 2
    s.commit({"drives.Q8": {"amp": 0.3, "frequency": 4e9}}, expected_revision=2, **INFO)
    assert s.history(AMP)[0]["changes"][0]["before"] == 0.33
    assert len(s.history("drives.Q8.frequency")) == 1
    with pytest.raises(ConfigConflict):
        s.commit({AMP: 0.41}, expected_revision=2, rebase=True, **INFO)
    with pytest.raises(ConfigConflict):
        s.merge("candidate", revision=1, expected_revision=3, **INFO)


def _writer(root, path, i, rebase):
    s = ConfigStore.open(root)
    try:
        return s.commit(
            {path: i}, expected_revision=0, author=f"agent{i}", reason="test", rebase=rebase
        ).revision
    except ConfigConflict:
        return None


def test_real_processes(tmp_path):
    for name in ("race", "shared", "disjoint"):
        seed(tmp_path / name)
    with ProcessPoolExecutor(
        max_workers=4, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        for name, count in (("race", 1), ("shared", 1), ("disjoint", 8)):
            root = tmp_path / name
            jobs = [
                pool.submit(
                    _writer, root, f"new.{i}" if name != "shared" else "same", i, name != "race"
                )
                for i in range(8)
            ]
            ok = sorted(v for v in (j.result(45) for j in jobs) if v is not None)
            assert ok == list(range(1, count + 1))
            s = ConfigStore.open(root)
            assert len(s.history()) == count + 1
            if count == 8:
                assert s.snapshot().require("new") == {str(i): i for i in range(8)}


def test_checkpoint_and_integrity(tmp_path):
    s = seed(tmp_path)
    for i in range(1, 67):
        s.commit({"number": i}, expected_revision=i - 1, **INFO)
    s = ConfigStore.open(tmp_path)
    for i in (1, 31, 32, 35, 63, 64, 66):
        assert s.snapshot(i).require("number") == i
    with s.storage.transaction() as db:
        db.execute("UPDATE config_versions SET changes='[]' WHERE revision=66")
    with pytest.raises(StorageIntegrityError):
        s.snapshot()


def test_experiment_roundtrip(tmp_path):
    archive = Archive(tmp_path)
    s = seed(archive.storage)
    lab = Lab(
        s, Simulator({"p": lambda step: {"z": [step.config.require(AMP)]}}, version="1"), archive
    )
    exp = Experiment(
        name="run",
        program="p",
        shots=1,
        axes=(Axis("x", [1]),),
        outputs={"z": mean("z")},
        overrides={AMP: 0.3},
    )
    old = lab.prepare(exp)
    run = lab.run(old)
    assert run.execution_status == "completed"
    saved = Archive(tmp_path, read_only=True).open(run.id)
    assert saved.plan.snapshot.source == s.snapshot().source
    assert saved.config_at(0).require(AMP) == 0.3
    assert saved.plan.snapshot.require(AMP) == 0.25
    result = s.commit_from_run(saved, {AMP: 0.33}, **INFO)
    assert result.revision == 1 and s.history(AMP)[0]["source_run"] == run.id
    assert s.history(AMP)[0]["action"] == "publish"
    from qulab.cli.agent import invoke

    query = dict(root=str(tmp_path), run_id=run.id, path=AMP)
    assert invoke("config.run", query)["value"] == 0.25
    effective = invoke("config.run", {**query, "step": 0})
    assert effective["value"] == 0.3 and effective["source"]["revision"] == 0
    with pytest.raises(ConfigConflict):
        invoke("config.publish", dict(root=str(tmp_path), run_id=run.id, patch={AMP: 0.45}, **INFO))
    with pytest.raises(ConfigConflict):
        s.commit_from_run(saved, {AMP: 0.39}, **INFO)
    with pytest.raises(ValueError, match="CONFLICT"):
        lab.submit(old)
    assert ConfigStore.open(LocalStorage(tmp_path)).snapshot() == result


def test_backup_roundtrip(tmp_path):
    from qulab.storage import restore_storage

    source = seed(tmp_path / "src")
    source.commit({AMP: 0.27}, expected_revision=0, **INFO)
    source.storage.backup(tmp_path / "repo")
    source.rollback(0, path=AMP, expected_revision=1, **INFO)
    source.storage.backup(tmp_path / "repo")
    restore_storage(tmp_path / "repo", tmp_path / "copy")
    copy = ConfigStore.open(tmp_path / "copy", read_only=True)
    assert copy.history() == source.history()
    assert copy.snapshot(1) == source.snapshot(1)
    assert copy.snapshot() == source.snapshot()


def test_aba_and_retry_order(tmp_path):
    s = seed(tmp_path)
    patch = {AMP: 0.27, "counter": 3}
    one = s.commit(patch, expected_revision=0, request_key="fit", **INFO)
    s.rollback(0, expected_revision=1, **INFO)
    assert (
        s.commit(
            dict(reversed(list(patch.items()))), expected_revision=0, request_key="fit", **INFO
        )
        == one
    )
    with pytest.raises(ConfigConflict):
        s.commit({"other": 1}, expected_revision=0, rebase=True, watch=[AMP], **INFO)
    assert s.snapshot().revision == 2 and s.diff(0) == []
    with pytest.raises(ValueError):
        s.commit({AMP: 0.25}, expected_revision=2, **INFO)
    assert s.snapshot().revision == 2


def test_fixed_paths(tmp_path):
    rules = {"*": {"fixed_paths": True}, "drives.*.amp": {"fixed_paths": True}}
    s = ConfigStore.create(tmp_path, BASE, rules=rules, **INFO)
    for patch in ({"new": 0}, {"drives.Q9.amp": 0}, {"drives.Q8": {}}, {"n": DELETE}):
        with pytest.raises(ValueError, match="Fixed"):
            s.commit(patch, expected_revision=0, **INFO)
    assert s.commit({AMP: 0.28}, expected_revision=0, **INFO).require(AMP) == 0.28
