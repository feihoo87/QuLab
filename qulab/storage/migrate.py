"""Out-of-place migration and optional transcoding for trusted local QuLab stores."""

import os
import sqlite3
import zlib
from contextlib import closing
from importlib import import_module
from types import SimpleNamespace

from . import _blocks, _compression, _schema
from .backup import confined, database_copy, files, separate, staging
from .chunk import CHUNKSIZE, StorageIntegrityError
from .local import LocalStorage

_INSERT = """
INSERT INTO array_records (array_id,stop,length,checksum,position,first_idx,span,layout,checks,codec,raw_length)
VALUES (:array_id,:stop,:length,:checksum,:position,:first_idx,:span,:layout,:checks,:codec,:raw_length)
"""


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _plan(source):
    paths = []
    for name, table, column in (
        ("storage.db", "datasets", "id"),
        ("runs.sqlite3", "fields", "payload"),
    ):
        path = confined(source, name)
        if not path.is_file():
            continue
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            if column not in _columns(db, table):
                raise ValueError(f"Unrecognized {name} layout")
            if (
                name == "storage.db"
                and db.execute("PRAGMA user_version").fetchone()[0] > _schema.VERSION
            ):
                raise ValueError("Source schema is newer than this application")
            paths.append(name)
    if not paths:
        raise FileNotFoundError("No storage.db or runs.sqlite3")
    return paths


def _copy_store(source, target):
    database = target / "storage.db"
    database_copy(source / "storage.db", database)
    with closing(sqlite3.connect(database)) as db:
        db.execute("BEGIN IMMEDIATE")
        for name, path, size in files(source, db):
            dest = confined(target, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            with path.open("rb") as src, dest.open("xb") as out:
                while size:
                    data = src.read(min(size, CHUNKSIZE))
                    if not data:
                        raise StorageIntegrityError(f"Truncated file {name}")
                    out.write(data)
                    size -= len(data)
        db.execute("UPDATE arrays SET file_path=replace(file_path,char(92),'/')")
        if "owner_run" not in _columns(db, "datasets"):
            db.execute("ALTER TABLE datasets ADD COLUMN owner_run TEXT")
            db.execute("CREATE UNIQUE INDEX ix_owner_run ON datasets(owner_run)")
        columns = _columns(db, "array_records")
        if columns and "layout" not in columns:
            db.execute("ALTER TABLE array_records RENAME TO legacy_ranges")
            db.execute("DROP INDEX IF EXISTS ix_array_position")
        db.commit()


def _old_ranges(db, uid, src):
    for pos, stop, length, checksum in db.execute(
        "SELECT position,stop,length,checksum FROM legacy_ranges WHERE array_id=? ORDER BY stop",
        (uid,),
    ):
        if length <= 0 or stop < length:
            raise StorageIntegrityError("Invalid legacy array range")
        src.seek(stop - length)
        raw = src.read(length)
        if len(raw) != length or zlib.crc32(raw) != checksum:
            raise StorageIntegrityError("Legacy array checksum mismatch")
        yield _blocks.entry(
            uid, tuple(map(int, pos.split(","))) if pos else (), stop, "dill", [raw]
        )


def _rewrite(db, path, uid, codec):
    db.execute("INSERT INTO temp.original SELECT * FROM array_records WHERE array_id=?", (uid,))
    db.execute("DELETE FROM array_records WHERE array_id=?", (uid,))
    has_fields = bool(_columns(db, "fields"))
    tmp = path.with_suffix(".repack")
    with path.open("rb") as src, tmp.open("xb") as out:
        for record in db.execute("SELECT * FROM original ORDER BY stop"):
            row = SimpleNamespace(**dict(record))
            entry = _blocks.repack(src, out, row, codec)
            db.execute(_INSERT, entry)
            if has_fields:
                db.execute(
                    "UPDATE fields SET stop=? WHERE array_id=? AND step>=? AND step<?",
                    (entry["stop"], uid, row.first_idx, row.first_idx + row.span),
                )
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, path)
    db.execute("DELETE FROM temp.original")


def _convert(target, codec):
    with closing(sqlite3.connect(target / "storage.db")) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        legacy = bool(_columns(db, "legacy_ranges"))
        if not legacy and codec is None:
            return
        db.execute("CREATE TEMP TABLE original AS SELECT * FROM array_records WHERE 0")
        if _columns(db, "fields"):
            db.execute("CREATE INDEX qulab_migration_array_step ON fields(array_id,step)")
        for uid, ds, file in db.execute(
            "SELECT id,dataset_id,file_path FROM arrays "
            "WHERE storage_type IN ('indexed','numeric')"
        ):
            path = confined(target, f"datasets/{ds}/{file}")
            if not path.exists():
                continue
            if legacy:
                with path.open("rb") as src:
                    db.executemany(_INSERT, _old_ranges(db, uid, src))
            if codec is not None:
                _rewrite(db, path, uid, codec)
        if legacy:
            db.execute("DROP TABLE legacy_ranges")
        if _columns(db, "fields"):
            db.execute("DROP INDEX qulab_migration_array_step")
        db.commit()


def migrate_storage(source, destination, *, compression=None, dry_run=False):
    """Copy a local store and/or import an independent experiment journal, then verify."""
    src, target = separate(source, destination)
    if compression is not None:
        _compression.check(compression)
    plan = _plan(src)
    report = {
        "inputs": plan,
        "destination": str(target),
        "schema": _schema.VERSION,
        "compression": compression or "preserve",
        "dry_run": dry_run,
    }
    if dry_run:
        return report
    with staging(target) as root:
        if "storage.db" in plan:
            _copy_store(src, root)
        store = LocalStorage(root, compression=compression or "none")
        try:
            if "storage.db" in plan:
                _convert(root, compression)
            if "runs.sqlite3" in plan:
                journal = import_module("qulab.experiment._upgrade")
                with closing(
                    sqlite3.connect((src / "runs.sqlite3").as_uri() + "?mode=ro", uri=True)
                ) as db:
                    db.execute("BEGIN")
                    journal.import_journal(db, store)
        finally:
            store.engine.dispose()
    return report
