"""Snapshot tests, including WAL, append tails and corrupt backup objects."""

import json

import numpy as np
import pytest

from qulab.storage import (
    LocalStorage,
    StorageIntegrityError,
    list_backups,
    restore_storage,
    verify_storage,
)


def test_backup_is_incremental_and_snapshots_are_independent(tmp_path):
    """Appends reuse the previous prefix, unchanged snapshots cost no object bytes."""
    store = LocalStorage(tmp_path / "src")
    repo = tmp_path / "backups"
    ds = store.create_dataset("sweep", {}, config={"gain": 2}, script="run").get()
    att = store.create_attachment_from_bytes(b"payload", "data.bin", "application/octet-stream")
    ds.add_attachment(att.id)
    ds.append_many([((i,), {"x": i}) for i in range(10)])
    first = store.backup(repo)
    same = store.backup(repo)
    assert first["written_bytes"] > 0 and same["new_objects"] == 0
    ds.append((10,), {"x": 10})
    ds.remove_attachment(att.id)
    second = store.backup(repo)
    assert second["new_objects"] and second["reused_objects"]
    assert len(list_backups(repo)) == 3
    out = tmp_path / "early"
    restore_storage(repo, out, snapshot=first["snapshot"])
    a = LocalStorage(out, read_only=True)
    assert a.get_attachment(att.id).read() == b"payload"
    np.testing.assert_equal(a.get_dataset(ds.id).get_array("x").toarray(), np.arange(10))
    (repo / "snapshots" / (first["snapshot"] + ".json")).unlink()
    restore_storage(repo, tmp_path / "last")
    b = LocalStorage(tmp_path / "last")
    assert b.count_attachments() == 0
    np.testing.assert_equal(b.get_dataset(ds.id).get_array("x").toarray(), np.arange(11))
    assert not verify_storage(b.base_path, full=True)["errors"]
    with pytest.raises(FileExistsError):
        restore_storage(repo, out)


def test_backup_rejects_damage_and_overlaps(tmp_path):
    """A failed restore does not publish a partially written target."""
    store = LocalStorage(tmp_path / "src")
    ds = store.create_dataset("d", {}).get()
    ds.append((0,), {"a": 2})
    with pytest.raises(ValueError):
        store.backup(store.base_path / "nested")
    repo = tmp_path / "repo"
    snap = store.backup(repo, compression="lz4")
    doc = json.loads((repo / "snapshots" / (snap["snapshot"] + ".json")).read_bytes())
    key = doc["files"]["storage.db"][0][0]
    path = repo / "objects" / "lz4" / key[:2] / key
    path.write_bytes(b"bad")
    with pytest.raises(StorageIntegrityError):
        restore_storage(repo, tmp_path / "invalid")
    assert not (tmp_path / "invalid").exists()
    ds.get_array("a").file.write_bytes(b"short")
    with pytest.raises(StorageIntegrityError):
        store.backup(repo)
    assert len(list_backups(repo)) == 1


def test_backup_excludes_physical_tail(tmp_path):
    """Uncommitted tail bytes must not propagate to a restored stream."""
    src = LocalStorage(tmp_path / "src", compression="zstd")
    ds = src.create_dataset("scan", {}, machine="r", sample="s").get()
    ds.append((0,), {"raw": np.zeros(8192, dtype="c16")})
    path = ds.get_array("raw").file
    size = path.stat().st_size
    with path.open("ab") as output:
        output.write(b"orphan")
    repo = tmp_path / "repo"
    src.backup(repo, compression="none")
    dest = tmp_path / "new"
    restore_storage(repo, dest)
    result = LocalStorage(dest).get_dataset(ds.id)
    assert (result.machine, result.sample) == ("r", "s")
    assert result.get_array("raw").file.stat().st_size == size
    assert path.stat().st_size == size + 6
    assert not verify_storage(dest, full=True)["warnings"]
