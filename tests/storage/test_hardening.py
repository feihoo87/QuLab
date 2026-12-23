"""Offline data integrity and transaction contracts for qulab.storage."""

from concurrent.futures import ThreadPoolExecutor
import asyncio
import os
import socket

import dill
import numpy as np
import pytest
from sqlalchemy import event, select

from qulab.storage import LocalStorage, StorageIntegrityError, RemoteStorage, StorageServer
from qulab.storage import verify_storage
from qulab.storage.chunk import load_chunk, save_chunk
from qulab.storage.models import Array as ArrayModel, Config, Script
from qulab.storage.models.dataset import records


def test_one_commit_and_exact_lookup(local_storage, monkeypatch):
    """One commit covers multiple fields and the index retrieves one actual position."""
    ds = local_storage.create_dataset("scan", {}).get()
    calls = []
    event.listen(local_storage.engine, "commit", lambda _: calls.append(1))
    assert (
        ds.append_many(
            (((i, 3), {"iq": np.array([1j, i]), "x": float(i)}) for i in range(2, 18))
        )
        == 16
    )
    assert len(calls) == 1
    fresh = local_storage.get_dataset(ds.id)
    iq = fresh.get_array("iq")
    assert iq.lu == (2, 3) and iq.shape == (16, 1, 2)
    assert iq.toarray()[0, 0, 0] == 1j
    decoded = []
    loads = dill.loads

    def watch(data):
        decoded.append(1)
        return loads(data)

    monkeypatch.setattr(dill, "loads", watch)
    np.testing.assert_array_equal(iq.at((10, 3)), np.array([1j, 10]))
    assert not decoded
    with pytest.raises(KeyError):
        iq.at((0, 0))
    assert not decoded


def test_mutable_buffer_and_repeated_positions(local_storage):
    """A producer may reuse one buffer. Repeated positions keep their history."""
    ds = local_storage.create_dataset("reuse", {}).get()

    def points():
        x = np.zeros(2)
        for i in range(5):
            x.fill(i)
            yield (i % 3,), {"x": x}

    assert ds.append_many(points(), batch_size=2) == 5
    arr = ds.get_array("x")
    np.testing.assert_array_equal(arr.at((0,)), [3, 3])
    assert [v[0] for _, v in arr.iter()] == [0, 1, 2, 3, 4]
    assert arr.shape == (3, 2)
    with pytest.raises(ValueError):
        ds.append((5,), {"x": np.arange(3)})
    with pytest.raises(ValueError):
        ds.append((1, 1), {"x": np.arange(2)})
    assert len(list(arr.iter())) == 5


def test_transaction_failure_and_tail(local_storage):
    """Even an exception after the file writes cannot publish incomplete results."""
    ds = local_storage.create_dataset("fail", {}).get()
    ds.append((0,), {"x": 1, "y": 2})

    def stop(*_):
        raise OSError("simulated lost commit")

    event.listen(local_storage.engine, "commit", stop)
    try:
        with pytest.raises(OSError, match="lost commit"):
            ds.append((1,), {"x": 3, "y": 4})
    finally:
        event.remove(local_storage.engine, "commit", stop)
    assert ds.get_array("x").shape == (1,)
    x = local_storage.get_dataset(ds.id).get_array("x")
    assert list(x.iter()) == [((0,), 1)]
    with pytest.raises(KeyError):
        x.at((1,))
    ds.append((2,), {"x": 5, "y": 6})
    assert list(x.iter()) == [((0,), 1)]
    assert list(ds.get_array("x").iter()) == [((0,), 1), ((2,), 5)]
    assert ds.get_array("y").at((2,)) == 6
    report = verify_storage(local_storage.base_path, full=True)
    assert not report["errors"] and report["warnings"]
    assert ds.get_array("x").toarray(masked=True).mask.tolist() == [False, True, False]


def test_bad_batch_does_not_publish(local_storage):
    """Previously committed batches stay visible and a failing batch is excluded."""
    ds = local_storage.create_dataset("bad", {}).get()
    rows = [((0,), {"a": 1}), ((1,), {"a": 2}), ((2,), {"b": 1, "a": [1, 2]})]
    with pytest.raises(ValueError):
        ds.append_many(rows, batch_size=2)
    assert ds.keys() == ["a"]
    before = ds.get_array("a").file.stat().st_size
    with pytest.raises(ValueError):
        ds.append_many([((2,), {"a": 3}), ((3,), {"a": []})])
    assert ds.get_array("a").file.stat().st_size == before
    root = local_storage.datasets_path / str(ds.id)
    assert [p for p in root.rglob("*") if p.is_file()] == [ds.get_array("a").file]
    assert ds.get_array("a").value() == [1, 2]
    ds.set_array("coord", np.arange(3))
    with pytest.raises(ValueError, match="independent"):
        ds.append((2,), {"coord": 2})
    with pytest.raises(ValueError):
        ds.append_many(rows, batch_size=0)


def test_concurrent_dataset_handles(local_storage):
    """Two dataset handles must merge bounds and never overlap records."""
    ref = local_storage.create_dataset("writers", {})

    def write(start):
        handle = ref.get()
        for i in range(start, start + 20):
            handle.append((i,), {"n": i, "double": 2 * i})

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(write, [0, 20]))
    fresh = ref.get()
    np.testing.assert_array_equal(fresh.get_array("n").toarray(), np.arange(40))
    np.testing.assert_array_equal(fresh.get_array("double").toarray(), 2 * np.arange(40))


def test_raw_chunk_publication(tmp_path):
    """Concurrent publication is idempotent and neither reads nor saves hide corruption."""

    def save(_):
        return save_chunk(b"shared", base_path=tmp_path)

    with ThreadPoolExecutor(6) as pool:
        paths = set(pool.map(save, range(24)))
    assert len(paths) == 1
    ((path, size),) = paths
    assert size == 6
    dest = tmp_path / path
    before = dest.stat().st_ino
    save(1)
    assert before == dest.stat().st_ino
    assert load_chunk(str(path).replace("/", "\\"), base_path=tmp_path) == b"shared"
    dest.write_bytes(b"broken")
    with pytest.raises(StorageIntegrityError):
        load_chunk(path.name, base_path=tmp_path)
    with pytest.raises(StorageIntegrityError):
        save(2)
    assert dest.read_bytes() == b"broken"


def test_array_corruption(local_storage):
    """A bad checksum is detected before dill decoding."""
    ds = local_storage.create_dataset("broken", {}).get()
    ds.append_many([((0,), {"x": 1}), ((1,), {"x": 2})])
    array = ds.get_array("x")
    data = array.file.read_bytes()
    array.file.write_bytes(data[:-1])
    assert array.at((0,)) == 1
    with pytest.raises(StorageIntegrityError):
        array.at((1,))
    with pytest.raises(StorageIntegrityError):
        array.toarray()
    with pytest.raises(StorageIntegrityError):
        ds.append((2,), {"x": 3})


def test_reopen_legacy_stream(local_storage):
    """First append indexes old bytes and fixes the old mismatched scan bounds."""
    ds = local_storage.create_dataset("old", {}).get()
    path = local_storage.datasets_path / str(ds.id) / "old-array"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        dill.dump(((4, 2), np.array([0.0, 1.0])), stream)
        dill.dump(((5, 2), np.array([2.0, 3.0])), stream)
    prefix = path.read_bytes()
    with local_storage.Session.begin() as session:
        session.add(
            ArrayModel(
                dataset_id=ds.id,
                name="raw",
                file_path=path.name,
                lu=[0],
                rd=[6],
                inner_shape=[2],
                storage_type="data",
            )
        )
    assert ds.get_array("raw").at((5, 2))[0] == 2
    assert ds.get_array("raw").toarray().shape == (2, 1, 2)
    old = local_storage.get_dataset(ds.id).get_array("raw")
    ds.append((6, 2), {"raw": np.array([4.0, 5.0])})
    assert old.positions() == [(4, 2), (5, 2)]
    assert path.read_bytes().startswith(prefix)
    reopened = local_storage.get_dataset(ds.id).get_array("raw")
    assert reopened.shape == (3, 1, 2) and reopened.lu == (4, 2)
    np.testing.assert_array_equal(reopened.toarray().ravel(), np.arange(6))


def test_metadata_is_stable_and_attrs_persist(local_storage):
    """Read access never touches modification timestamps. JSON attributes survive reopen."""
    ref = local_storage.create_dataset("scan", {})
    doc = local_storage.create_document("doc", {"data": 3})
    ds = ref.get()
    ds.set_attr("a", 1)
    ds.set_attr("b", 2)
    assert ref.get().attrs == {"a": 1, "b": 2}
    assert ref.get().mtime == ref.get().mtime
    assert doc.get().mtime == doc.get().mtime
    store = LocalStorage(local_storage.base_path, track_access=False)
    commits = []
    event.listen(store.engine, "commit", lambda _: commits.append(1))
    store.get_dataset(ref.id)
    store.get_document(doc.id)
    assert not commits


def test_reference_delete(local_storage):
    """All dataset delete paths release reference counts and owned payload files."""
    refs = [
        local_storage.create_dataset("d", {}, config={"a": 1}, script="test") for _ in range(2)
    ]
    ds = refs[0].get()
    ds.append((0,), {"x": 0})
    path = ds.get_array("x").file
    assert refs[0].delete()
    assert not refs[0].delete()
    assert not path.exists()
    with local_storage.Session() as session:
        assert session.scalar(select(Config.ref_count)) == 1
        assert session.scalar(select(Script.ref_count)) == 1
        assert session.execute(select(records)).first() is None
    assert refs[1].get().config == {"a": 1}
    refs[1].get().delete()
    with local_storage.Session() as session:
        assert session.scalar(select(Config.ref_count)) == 0
        assert session.scalar(select(Script.ref_count)) == 0


def test_remote_handlers_without_network(local_storage, monkeypatch):
    """Exercise the real proxy and handlers locally, including a reused numpy buffer."""
    server = StorageServer(local_storage)
    client = RemoteStorage()

    def call(method, **kwargs):
        return asyncio.run(server.handle({"method": method, **kwargs}))

    monkeypatch.setattr(client, "_call", call)
    ds = client.get_dataset(local_storage.create_dataset("remote", {}).id)

    def points():
        buf = np.zeros(2)
        for i in range(4):
            buf.fill(i)
            yield (i,), {"raw": buf}

    assert ds.append_many(points(), batch_size=3) == 4
    np.testing.assert_array_equal(ds.get_array("raw").at((1,)), [1, 1])


def test_offline_check_never_loads_objects(local_storage, monkeypatch):
    """Inspect chunks, rows and metadata without unpickling measurements."""
    ds = local_storage.create_dataset("a", {}, config={"one": 1}, script="test").get()
    ds.append((3,), {"f": 0})
    ds.append((5,), {"f": 2})
    root = local_storage.base_path
    doc = local_storage.create_document("note", {}, content="abc").get()
    assert (
        local_storage.create_attachment_from_bytes(b"test", "a", "text/plain").get().read()
        == b"test"
    )

    def forbidden(*_):
        raise AssertionError("unexpected deserialize")

    monkeypatch.setattr(dill, "loads", forbidden)
    result = verify_storage(root, full=True)
    assert result["records_verified"] == 2 and result["chunks"] == 5 and not result["errors"]
    digest = doc.content_hash
    (root / "chunks" / digest[:2] / digest[2:4] / digest).write_bytes(b"xyz")
    src = ds.get_array("f").file
    raw = src.read_bytes()
    src.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
    assert not verify_storage(root)["errors"]
    assert len(verify_storage(root, full=True)["errors"]) == 2


def test_deleted_writer_cannot_write_to_reused_id(local_storage):
    """A stale writer cannot take ownership of a new dataset with the same integer ID."""
    old = local_storage.create_dataset("old", {}).get()
    old.append((0,), {"x": 0})
    old.delete()
    new = local_storage.create_dataset("new", {}).get()
    with pytest.raises(KeyError):
        old.append((1,), {"x": 1})
    with pytest.raises(KeyError):
        old.set_array("axis", np.arange(3))
    old.delete()
    assert local_storage.get_dataset(new.id).keys() == []


def test_zero_dimensional_values(local_storage):
    """Standalone and scanned scalars must retain nonzero values."""
    ds = local_storage.create_dataset("scalar", {}).get()
    ds.set_array("one", np.array(42))
    ds.append((), {"x": 3})
    fresh = local_storage.get_dataset(ds.id)
    assert fresh.get_array("x").toarray().item() == 3
    assert fresh.get_array("one").toarray().item() == 42


def test_missing_index_and_illegal_mutation(local_storage):
    """Never treat a damaged index as a missing point or unlink committed data."""
    ds = local_storage.create_dataset("index", {}).get()
    x = ds.create_array("x", inner_shape=(2,))
    with pytest.raises(ValueError):
        x.append((0,), np.arange(3))
    x.append((0,), np.arange(2))
    with pytest.raises(ValueError):
        x.delete()
    with pytest.raises(ValueError):
        x.set_array(np.arange(4))
    assert x.at((0,)).tolist() == [0, 1]
    with local_storage.Session.begin() as session:
        session.execute(records.delete())
    x = local_storage.get_dataset(ds.id).get_array("x")
    with pytest.raises(StorageIntegrityError):
        x.at((0,))
    assert "Missing record index" in verify_storage(local_storage.base_path)["errors"][0]


def test_concurrent_shared_references(local_storage):
    """Creating and dropping shared resources cannot lose a reference update."""

    def create(i):
        if i % 2:
            return local_storage.create_dataset("d", {}, config={"gain": 1}, script="run")
        return local_storage.create_document("doc", {}, script="run")

    with ThreadPoolExecutor(4) as pool:
        refs = list(pool.map(create, range(12)))
        assert not verify_storage(local_storage.base_path)["errors"]
        assert all(pool.map(lambda ref: ref.delete(), refs))
    assert not verify_storage(local_storage.base_path)["errors"]


@pytest.mark.skipif(os.getenv("RUN_REMOTE_TESTS") != "1", reason="Requires local TCP loopback")
def test_storage_server_loopback(local_storage):
    """Exercise the production receive loop, including an idle poll and binary IQ."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = StorageServer(local_storage, host="127.0.0.1", port=port)

    def roundtrip():
        client = RemoteStorage(server.address, timeout=4)
        run = client.create_dataset("loopback", {}).get()
        count = run.append_many(
            (((i,), {"iq": np.array([i, 1j])}) for i in range(24)), batch_size=7
        )
        assert count == 24
        np.testing.assert_array_equal(run.get_array("iq").at((23,)), [23, 1j])
        note = client.create_document("result", {"count": count}, tags=["loopback"])
        assert "loopback" in client.get_document(note.id).tags

    async def serve():
        task = asyncio.create_task(server.run())
        try:
            await asyncio.sleep(1.01)
            await asyncio.to_thread(roundtrip)
        finally:
            server.stop()
            await asyncio.wait_for(task, timeout=3)

    asyncio.run(serve())
