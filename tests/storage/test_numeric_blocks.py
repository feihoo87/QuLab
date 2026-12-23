"""Data layout contracts exercised on disposable local stores."""

import dill
import numpy as np
import pytest
from sqlalchemy import select

from qulab.storage import LocalStorage, StorageIntegrityError, verify_storage
from qulab.storage import _blocks
from qulab.storage.models.dataset import records


def test_dense_scan_is_contiguous_and_not_pickle(local_storage, monkeypatch):
    """2D complex traces need one range per row and no object reader."""

    def forbidden(*_args, **_kwargs):
        raise AssertionError("numeric values must not pass through dill")

    monkeypatch.setattr(dill, "loads", forbidden)
    monkeypatch.setattr(dill, "dumps", forbidden)
    ds = local_storage.create_dataset("raw", {}).get()
    source = np.arange(1200).reshape(3, 100, 4).astype(">c8")
    source[0, 0, 0] = complex(-0.0, 0.0)
    ds.append_many(((i, j - 20), {"iq": source[i, j]}) for i, j in np.ndindex(3, 100))
    iq = local_storage.get_dataset(ds.id).get_array("iq")
    assert iq.file.read_bytes() == source.tobytes()
    assert iq.toarray().tobytes() == source.tobytes()
    assert iq.at((2, 15)).tobytes() == source[2, 35].tobytes()
    blocks = list(iq.iter_blocks())
    assert [p for p, _ in blocks] == [(0, -20), (1, -20), (2, -20)]
    assert all(a.shape == (100, 4) for _, a in blocks)
    result = verify_storage(local_storage.base_path, full=True)
    assert not result["errors"]
    assert (result["records_verified"], result["blocks_verified"]) == (300, 3)


def test_range_boundaries_and_partial_corruption(local_storage):
    """A damaged sample does not force unrelated point reads to decode the entire block."""
    ds = local_storage.create_dataset("sparse", {}).get()
    ds.append_many([((i,), {"x": i}) for i in [0, 1, 2, 4, 4, 5]])
    x = ds.get_array("x")
    assert [len(v) for _, v in x.iter_blocks()] == [3, 1, 2]
    with x.file.open("r+b") as stream:
        stream.write(b"X")
    assert x.at((2,)) == 2
    with pytest.raises(StorageIntegrityError):
        x.at((0,))
    with pytest.raises(StorageIntegrityError):
        x.toarray()
    with pytest.raises(KeyError):
        x.at((3,))


def test_fixed_array_only_reads_intersecting_pages(local_storage):
    """Row cuts need not fetch a later corrupted page, even for non-native input."""
    ds = local_storage.create_dataset("fixed", {}).get()
    source = np.arange(_blocks.PAGE_BYTES, dtype=">f4").reshape(-1, 4)[:, ::-1]
    ds.set_array("x", source)
    x = local_storage.get_dataset(ds.id).get_array("x")
    assert x.toarray().tobytes() == source.tobytes()
    boundary = _blocks.PAGE_BYTES // 16
    np.testing.assert_array_equal(
        x[boundary - 1 : boundary + 1], source[boundary - 1 : boundary + 1]
    )
    with x.file.open("r+b") as stream:
        stream.seek(-1, 2)
        stream.write(b"X")
    np.testing.assert_array_equal(x[0:10], source[0:10])
    with pytest.raises(StorageIntegrityError):
        _ = x[-1]
    assert verify_storage(local_storage.base_path, full=True)["errors"]


def test_mixed_types_and_oversize_point(local_storage):
    """Never coerce adjacent samples to the first dtype or split a logical point."""
    ds = local_storage.create_dataset("mixed", {}).get()
    ds.append_many([((0,), {"v": 1}), ((1,), {"v": 2.5}), ((2,), {"v": 3j})])
    assert ds.get_array("v").toarray().tolist() == [1, 2.5, 3j]
    samples = np.arange(_blocks.PAGE_BYTES // 4 + 1, dtype="f4")
    ds.append_many((((i,), {"big": samples}) for i in range(2)), max_bytes=128)
    np.testing.assert_array_equal(ds.get_array("big").at((1,)), samples)
    with local_storage.engine.connect() as conn:
        assert list(conn.scalars(select(records.c.span))) == [1] * 5
    assert not verify_storage(local_storage.base_path, full=True)["errors"]


def test_readonly_does_not_stage_payloads(local_storage):
    """Read-only access also protects files written before a SQL insert."""
    store = LocalStorage(local_storage.base_path, read_only=True)
    with pytest.raises(PermissionError):
        store.create_document("forbidden", {"x": 1})
    assert not list(store.chunks_path.rglob("*"))
