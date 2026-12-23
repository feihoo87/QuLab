"""Attachment ownership and deferred, reference-checked file reclamation."""

import io
import re
import warnings

from PIL import Image, ImageOps
from sqlalchemy import text

from .chunk import save_chunk
from .models.base import reserve_writer
from .models.attachment import Attachment as Model

_SOURCES = (
    ("documents", "chunk_hash"),
    ("documents", "content_hash"),
    ("datasets", "content_hash"),
    ("attachments", "chunk_hash"),
    ("attachments", "thumbnail_hash"),
    ("configs", "config_hash"),
    ("scripts", "script_hash"),
)


def references_sql(*, previews=True):
    """List immutable chunks, including previews when the source schema supports them."""
    return " UNION ".join(
        f"SELECT {column} FROM {table}"
        for table, column in _SOURCES
        if previews or column != "thumbnail_hash"
    )


REFERENCES = references_sql()
_UNOWNED = "SELECT digest FROM attachment_gc g WHERE " + " AND ".join(
    f"NOT EXISTS (SELECT 1 FROM {table} WHERE {column}=g.digest)" for table, column in _SOURCES
)

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS attachment_gc (digest TEXT PRIMARY KEY)",
    """CREATE TABLE IF NOT EXISTS attachment_mentions (
       kind TEXT, owner INTEGER, attachment_id INTEGER REFERENCES attachments(id),
       PRIMARY KEY(kind,owner,attachment_id))""",
    """CREATE VIEW IF NOT EXISTS attachment_links AS
       SELECT 'dataset' kind,dataset_id owner,attachment_id FROM dataset_attachments
       UNION SELECT 'document',document_id,attachment_id FROM document_attachments
       UNION SELECT kind,owner,attachment_id FROM attachment_mentions""",
    """CREATE TRIGGER IF NOT EXISTS recycle_attachment AFTER DELETE ON attachments BEGIN
       INSERT OR IGNORE INTO attachment_gc VALUES(OLD.chunk_hash);
       INSERT OR IGNORE INTO attachment_gc SELECT OLD.thumbnail_hash
           WHERE OLD.thumbnail_hash IS NOT NULL;
       END""",
)


def initialize(conn):
    """Install indexes and last-owner cleanup inside the schema transaction."""
    for sql in _SCHEMA:
        conn.exec_driver_sql(sql)
    conn.exec_driver_sql(
        "CREATE INDEX IF NOT EXISTS ix_thumbnail ON attachments(thumbnail_hash)"
    )
    for kind in ("dataset", "document"):
        conn.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS drop_{kind}_mentions
            AFTER DELETE ON {kind}s BEGIN
            DELETE FROM attachment_mentions WHERE kind='{kind}' AND owner=OLD.id;
            END""")
    for table in ("dataset_attachments", "document_attachments", "attachment_mentions"):
        conn.exec_driver_sql(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_owner ON {table}(attachment_id)"
        )
        conn.exec_driver_sql(f"""CREATE TRIGGER IF NOT EXISTS release_{table}
            AFTER DELETE ON {table} BEGIN
            DELETE FROM attachments WHERE id=OLD.attachment_id AND NOT EXISTS
                (SELECT 1 FROM attachment_links WHERE attachment_id=OLD.attachment_id);
            END""")


def references(session, uid):
    """Count distinct owning documents and datasets, including Markdown links."""
    return session.scalar(
        text("SELECT count(*) FROM attachment_links WHERE attachment_id=:uid"), {"uid": uid}
    )


def mentions(session, kind, owner, content):
    """Apply a set difference so a retained link never temporarily loses its last owner."""
    if hasattr(session, "get_bind") and session.get_bind().dialect.name != "sqlite":
        return
    params = {"kind": kind, "owner": owner}
    prior = set(
        session.scalars(
            text(
                "SELECT attachment_id FROM attachment_mentions "
                "WHERE kind=:kind AND owner=:owner"
            ),
            params,
        )
    )
    current = {
        int(i)
        for i in re.findall(r"attachment://([0-9]{1,19})(?![0-9])", content or "")
        if int(i) < 1 << 63
    }
    for uid in current - prior:
        session.execute(
            text(
                "INSERT INTO attachment_mentions SELECT :kind,:owner,id "
                "FROM attachments WHERE id=:uid"
            ),
            dict(params, uid=uid),
        )
    for uid in prior - current:
        session.execute(
            text(
                "DELETE FROM attachment_mentions WHERE kind=:kind "
                "AND owner=:owner AND attachment_id=:uid"
            ),
            dict(params, uid=uid),
        )


def thumbnail(data):
    """Decode only a bounded image, orient the first frame and strip source metadata."""
    try:
        with warnings.catch_warnings(), io.BytesIO(data) as stream:
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(
                stream, formats=("JPEG", "PNG", "GIF", "WEBP", "TIFF", "BMP", "ICO")
            ) as source:
                if source.width * source.height > 32_000_000:
                    return None
                source.thumbnail((256, 256), Image.Resampling.LANCZOS)
                image = ImageOps.exif_transpose(source).convert("RGBA")
                image.info.clear()
                output = io.BytesIO()
                image.save(output, "PNG")
                return output.getvalue()
    except (
        OSError,
        ValueError,
        SyntaxError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
    ):
        return None


def persist_thumbnail(root, data):
    """Store thumbnails in the shared immutable chunk pool."""
    preview = thumbnail(data)
    return save_chunk(preview, base_path=root)[0].name if preview else None


def delete(storage, uid):
    """Delete an unowned upload and reclaim its chunks after the metadata commit."""
    storage.require_write()
    with storage.Session.begin() as session:
        reserve_writer(session)
        att = session.get(Model, uid)
        if att is None or references(session, uid):
            return False
        session.delete(att)
    collect(storage)
    return True


def collect(storage):
    """Recheck all possible owners while holding the SQLite writer slot."""
    if storage.read_only or storage.engine.dialect.name != "sqlite":
        return
    with storage.engine.begin() as conn:
        if not conn.exec_driver_sql("SELECT 1 FROM attachment_gc LIMIT 1").first():
            return
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        keys = conn.exec_driver_sql(_UNOWNED).scalars().all()
        for key in keys:
            if not re.fullmatch("[0-9a-f]{40}", key):
                raise ValueError("Invalid attachment key")
            path = storage.chunks_path / key[:2] / key[2:4] / key
            if path.is_symlink() or not path.resolve().is_relative_to(storage.base_path):
                raise ValueError("Invalid chunk path")
            path.unlink(missing_ok=True)
        conn.exec_driver_sql("DELETE FROM attachment_gc")
