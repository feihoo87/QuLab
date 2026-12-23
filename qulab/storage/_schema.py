"""Versioned metadata upgrades. File conversions run only on an isolated migration copy."""

from sqlalchemy import text

from . import _assets
from .chunk import load_chunk

VERSION = 2


def check_version(conn):
    """Reject newer schemas before changing their metadata."""
    version = conn.exec_driver_sql("PRAGMA user_version").scalar()
    if version > VERSION:
        raise ValueError(f"Unsupported future storage schema {version}")
    return version


def initialize(storage):
    """Upgrade an unversioned unified database, backfilling only additive metadata."""
    with storage.engine.begin() as conn:
        if check_version(conn) == VERSION:
            return
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        prior = check_version(conn)
        if prior == VERSION:
            return
        for table, name, kind in (
            ("datasets", "machine", "TEXT"),
            ("datasets", "sample", "TEXT"),
            ("array_records", "codec", "TEXT NOT NULL DEFAULT 'none'"),
            ("array_records", "raw_length", "INTEGER"),
            ("attachments", "thumbnail_hash", "VARCHAR(40)"),
        ):
            columns = {r[1] for r in conn.exec_driver_sql(f"PRAGMA table_info({table})")}
            if name not in columns:
                conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
        conn.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_array_dataset_name ON arrays(dataset_id,name)"
        )
        for key in ("machine", "sample"):
            conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS ix_datasets_{key} ON datasets({key})"
            )
        _assets.initialize(conn)
        if prior == 0:
            _backfill(conn, storage.base_path)
        conn.exec_driver_sql(f"PRAGMA user_version={VERSION}")


def _backfill(conn, root):
    for uid, digest in conn.exec_driver_sql(
        "SELECT id,chunk_hash FROM attachments WHERE thumbnail_hash IS NULL"
    ):
        preview = _assets.persist_thumbnail(root, load_chunk(digest, base_path=root))
        if preview:
            conn.execute(
                text("UPDATE attachments SET thumbnail_hash=:key WHERE id=:uid"),
                {"key": preview, "uid": uid},
            )
    for kind in ("dataset", "document"):
        for uid, digest in conn.exec_driver_sql(
            f"SELECT id,content_hash FROM {kind}s WHERE content_hash IS NOT NULL"
        ):
            body = load_chunk(digest, base_path=root).decode("utf8")
            _assets.mentions(conn, kind, uid, body)
