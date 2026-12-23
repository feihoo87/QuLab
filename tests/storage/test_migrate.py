"""Storage migration, provenance and administrative CLI integration."""

from contextlib import closing
import io
import json
import sqlite3
import struct
import zlib

from click.testing import CliRunner
import numpy as np
import pytest
from PIL import Image

from qulab.cli.commands import cli
from qulab.experiment import Archive, Axis, ConfigStore, Experiment, Lab, Simulator, record
from qulab.storage import LocalStorage, StorageIntegrityError, migrate_storage, verify_storage
from qulab.storage.cli import main


def _run(path):
    def acquire(step):
        return {"q": np.full(2048, step.point.step_id, dtype="c8")}

    lab = Lab(ConfigStore({}), Simulator({"read": acquire}, version="test"), Archive(path))
    exp = Experiment(
        name="scan",
        program="read",
        axes=(Axis("x", range(8)),),
        shots=2048,
        outputs={"iq": record("q")},
    )
    run = lab.run(exp, workflow_id="w", key="sweep", machine="rig1", sample="chip A")
    with pytest.raises(ValueError, match="DATASET_CONFLICT"):
        lab.run(exp, workflow_id="w", key="sweep", machine="rig1", sample="chip B")
    run.archive.set_tags(run.id, ["tag"])
    return run


def test_dataset_origin(tmp_path):
    """Machine and sample are independent of the run key and plan target."""
    store = LocalStorage(tmp_path / "source")
    ref = store.create_dataset("scan", {}, machine="rig2", sample="chip A")
    assert ref.get().owner_run is None
    assert ref.machine == "rig2" and ref.sample == "chip A"
    with pytest.raises(ValueError):
        store.create_dataset("invalid", {}, machine=" ")
    run = _run(store)
    assert run.dataset.owner_run == run.id
    assert store.count_datasets(sample="chip A") == 2
    assert store.count_datasets(machine="rig2", sample="chip B") == 0
    hit = next(store.query_datasets(name="scan", machine="rig1", sample="chip A"))
    assert hit.id == run.dataset_id and hit.machine == "rig1" and hit.get().sample == "chip A"
    assert run.archive.search(machine="rig1", sample="chip A")[0]["sample"] == "chip A"
    assert not run.archive.search(machine="rig2")
    other = Archive(tmp_path / "archive").import_run(run.export(tmp_path / "export"))
    assert other.info["machine"] == "rig1" and other.dataset.sample == "chip A"


def test_transcode(tmp_path):
    """The copied journal must address new physical offsets, including on second conversion."""
    root = tmp_path / "src"
    run = _run(root)
    ds = run.archive.storage.create_dataset("fixed", {}).get()
    values = np.tile([3.0, 4.0, 1.0, 1.0, 0.0], 90000)
    ds.set_array("values", values)
    target = tmp_path / "dest"
    start = run.dataset.get_array("iq").file.stat().st_size
    assert migrate_storage(root, target, dry_run=True)["inputs"] == ["storage.db"]
    assert not target.exists()
    migrate_storage(root, target, compression="zstd")
    with pytest.raises(FileExistsError):
        migrate_storage(root, target)
    loaded = Archive(target, read_only=True).open(run.id)
    assert loaded.dataset.get_array("iq").file.stat().st_size < start
    assert loaded.dataset.machine == "rig1" and loaded.info["tags"] == ("tag",)
    assert loaded.data.at(5).fields["iq"].values[10] == 5
    assert run.dataset.get_array("iq").file.stat().st_size == start
    plain = tmp_path / "plain"
    migrate_storage(target, plain, compression="none")
    assert not verify_storage(plain, full=True)["errors"]
    array = LocalStorage(plain).get_dataset(ds.id).get_array("values")
    assert array.file.stat().st_size == values.nbytes
    np.testing.assert_equal(array.toarray(), values)
    np.testing.assert_equal(
        Archive(plain).open(run.id).data["iq"].values, run.data["iq"].values
    )


def _old_payload(step):
    values = np.full(2048, step, dtype="c8")
    if step % 2 == 0:
        buf = io.BytesIO()
        np.savez(buf, values=values, valid=np.array(True))
        return buf.getvalue()
    header = json.dumps([values.dtype.str, list(values.shape), True, None, False]).encode()
    body = header + values.tobytes()
    return b"QLF1" + struct.pack("<HI", len(header), zlib.crc32(body)) + body


def test_old_journal(tmp_path):
    """Migrate both legacy field formats without consulting any instrument."""
    run = _run(tmp_path / "ref")
    folder = tmp_path / "old"
    folder.mkdir()
    old = folder / "runs.sqlite3"
    with closing(sqlite3.connect(old)) as db:
        db.execute("ATTACH DATABASE ? AS src", (str(run.archive.path),))
        for table in ("runs", "attempts", "facets", "receipts"):
            db.execute(f"CREATE TABLE {table} AS SELECT * FROM src.{table}")
        db.execute("CREATE TABLE fields(run_id,name,step,attempt,dtype,payload)")
        db.executemany(
            "INSERT INTO fields VALUES(?,?,?,?,?,?)",
            ((run.id, "iq", i, 0, "<c8", _old_payload(i)) for i in range(8)),
        )
        db.commit()
    target = tmp_path / "unified"
    migrate_storage(folder, target, compression="lz4")
    imported = Archive(target).open(run.id)
    np.testing.assert_equal(imported.data["iq"].values, run.data["iq"].values)
    assert imported.info["tags"] == ("tag",)
    assert imported.dataset.machine is None and imported.dataset.sample is None
    with closing(sqlite3.connect(old)) as db:
        db.execute("UPDATE fields SET payload=? WHERE step=1", (_old_payload(1)[:-1],))
        db.commit()
    with pytest.raises(StorageIntegrityError):
        migrate_storage(folder, tmp_path / "broken")
    assert not (tmp_path / "broken").exists()


def test_upgrade_unversioned(tmp_path):
    """Backfill thumbnails, links and numeric descriptors, leaving the old schema untouched."""
    old = LocalStorage(tmp_path / "source")
    buf = io.BytesIO()
    Image.new("RGB", (100, 200)).save(buf, "PNG")
    ref = old.create_attachment_from_bytes(buf.getvalue(), "a.png", "image/png")
    ds = old.create_dataset("scan", {}, content=f"attachment://{ref.id}").get()
    ds.append((0,), {"v": 123})
    old.engine.dispose()
    with closing(sqlite3.connect(old.database)) as db:
        db.executescript("""
        PRAGMA user_version=0;
        DROP INDEX ix_datasets_machine;
        DROP INDEX ix_datasets_sample;
        ALTER TABLE datasets DROP COLUMN machine;
        ALTER TABLE datasets DROP COLUMN sample;
        DROP INDEX ix_thumbnail;
        DROP TRIGGER recycle_attachment;
        DROP TRIGGER release_attachment_mentions;
        DELETE FROM attachment_mentions;
        ALTER TABLE attachments DROP COLUMN thumbnail_hash;
        ALTER TABLE array_records DROP COLUMN codec;
        ALTER TABLE array_records DROP COLUMN raw_length;
        """)
    new = tmp_path / "copy"
    migrate_storage(old.base_path, new)
    with closing(sqlite3.connect(old.database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
    for path in (new, old.base_path):
        reopened = LocalStorage(path)
        assert reopened.get_dataset(ds.id).machine is None
        assert reopened.get_dataset(ds.id).get_array("v").at((0,)) == 123
        assert reopened.get_attachment(ref.id).thumbnail()
        assert reopened.get_attachment(ref.id).ref_count == 1


def test_cli(tmp_path):
    """Both CLI spellings use the same migration and backup services."""
    runner = CliRunner()
    src, repo, dest = map(str, (tmp_path / "src", tmp_path / "repo", tmp_path / "dest"))
    LocalStorage(src).create_document("note", {"a": 1})
    for cmd in (
        ["migrate", src, dest, "--dry-run"],
        ["storage", "backup", src, repo],
        ["backups", repo],
        ["restore", repo, dest],
    ):
        result = runner.invoke(main, cmd)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)
    assert LocalStorage(dest).count_documents() == 1
    assert runner.invoke(main, ["restore", repo, dest]).exit_code == 1


def test_before_unification(tmp_path):
    """Migrate old per-record checksums and preserve uninterpreted object bytes."""
    src = LocalStorage(tmp_path / "src")
    ds = src.create_dataset("legacy", {}).get()
    ds.append((3,), {"payload": "result"})
    raw = ds.get_array("payload").file.read_bytes()
    src.engine.dispose()
    with closing(sqlite3.connect(src.database)) as db:
        db.executescript("""
        PRAGMA user_version=0;
        ALTER TABLE datasets RENAME COLUMN owner_run TO unused;
        DROP TABLE array_records;
        CREATE TABLE array_records(array_id,position,stop,length,checksum);
        """)
        db.execute(
            "INSERT INTO array_records SELECT id,'3',?,?,? FROM arrays",
            (len(raw), len(raw), zlib.crc32(raw)),
        )
        db.commit()
    dest = tmp_path / "copy"
    migrate_storage(src.base_path, dest)
    result = LocalStorage(dest).get_dataset(ds.id)
    assert result.owner_run is None
    assert result.get_array("payload").file.read_bytes() == raw
    assert result.get_array("payload").at((3,)) == "result"


def test_future_schema(tmp_path):
    """An unknown version must not be downgraded or published."""
    src = LocalStorage(tmp_path / "src")
    with closing(sqlite3.connect(src.database)) as db:
        db.execute("PRAGMA user_version=999")
    with pytest.raises(ValueError, match="newer"):
        migrate_storage(src.base_path, tmp_path / "future")
    assert not (tmp_path / "future").exists()
    with pytest.raises(ValueError, match="future"):
        LocalStorage(src.base_path)



def test_root_storage_cli(tmp_path):
    """The root CLI exposes dataset creation and filtering by machine and sample."""
    runner = CliRunner()
    prefix = ["storage", "dataset"]
    options = ["--data-path", str(tmp_path), "--machine", "rig3", "--sample", "chip-Z"]
    created = runner.invoke(cli, prefix + ["create", "probe"] + options)
    assert created.exit_code == 0, created.output
    listed = runner.invoke(cli, prefix + ["query"] + options)
    assert listed.exit_code == 0, listed.output
    assert "probe" in listed.output and "rig3" in listed.output and "chip-Z" in listed.output
