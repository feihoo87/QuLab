"""Content-deduplicated snapshots of a local QuLab store. No payload deserialization."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from . import _assets, _compression, audit
from .chunk import CHUNKSIZE, StorageIntegrityError, _publish

_FORMAT = "qulab.snapshot/1"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _hex(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("Invalid snapshot or object ID")
    return value


def confined(root, name):
    """Reject traversal and symlinks in both database references and manifests."""
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or re.search(r"[:\\\\]", name)
        or str(path) != name
    ):
        raise ValueError(f"Unsafe file path {name!r}")
    current = root
    for part in path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f"Unexpected symbolic link {name}")
    return current


def separate(source, destination):
    """Never store a backup inside the source or restore over a repository."""
    if Path(destination).is_symlink():
        raise ValueError("Refusing linked destination")
    src = Path(source).resolve()
    dest = Path(destination).resolve()
    if src.is_relative_to(dest) or dest.is_relative_to(src):
        raise ValueError("Use separate directories for source and destination")
    return src, dest


@contextmanager
def staging(destination):
    """Publish a verified tree in a single rename without replacing an existing store."""
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".qulab-") as private:
        root = Path(private) / "store"
        root.mkdir()
        for directory in ("chunks", "datasets", "documents"):
            (root / directory).mkdir()
        yield root
        report = audit.verify_storage(root, full=True)
        _require_clean(report)
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(destination)
        root.rename(destination)


def _require_clean(report):
    if report["errors"]:
        raise StorageIntegrityError("; ".join(report["errors"][:4]))


def database_copy(source, target):
    """Capture committed SQLite pages, including the WAL, into an independent database."""
    if not source.is_file() or source.is_symlink():
        raise FileNotFoundError(source)
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(target)) as dest:
            src.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")


def files(root, db):
    """Enumerate only referenced payloads. Physical tails outside the snapshot are excluded."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(attachments)")}
    refs = _assets.REFERENCES
    if "thumbnail_hash" not in columns:
        refs = _assets.references_sql(previews=False)
    for (key,) in db.execute(refs):
        if key is None:
            continue
        if not re.fullmatch("[a-f0-9]{40}", key):
            raise StorageIntegrityError("Invalid chunk key")
        name = f"chunks/{key[:2]}/{key[2:4]}/{key}"
        path = confined(root, name)
        yield name, path, path.stat().st_size

    query = (
        "SELECT id,dataset_id,file_path,storage_type FROM arrays WHERE storage_type!='pattern'"
    )
    for uid, dataset, file, kind in db.execute(query):
        relative = file.replace("\\", "/")
        if not isinstance(dataset, int) or dataset < 1:
            raise StorageIntegrityError("Invalid dataset ID")
        name = f"datasets/{dataset}/{relative}"
        path = confined(root, name)
        if kind in ("numeric", "indexed"):
            limit = db.execute(
                "SELECT max(stop) FROM array_records WHERE array_id=?", (uid,)
            ).fetchone()[0]
            if not limit:
                continue
        else:
            limit = path.stat().st_size if path.exists() else 0
        if limit:
            yield name, path, limit


def _load_manifest(repo, snapshot):
    path = confined(repo, f"snapshots/{_hex(snapshot)}.json")
    raw = path.read_bytes()
    if _digest(raw) != snapshot:
        raise StorageIntegrityError("Snapshot manifest checksum mismatch")
    doc = json.loads(raw)
    if doc.get("format") != _FORMAT or "storage.db" not in doc.get("files", {}):
        raise ValueError("Invalid backup manifest")
    _compression.check(doc["compression"])
    return doc


def list_backups(repository):
    """Return immutable snapshot IDs, newest first, checking every manifest."""
    repo = Path(repository).resolve()
    items = []
    for manifest in confined(repo, "snapshots").glob("*.json"):
        doc = _load_manifest(repo, manifest.stem)
        items.append(
            {
                "snapshot": manifest.stem,
                "created": doc["created"],
                "files": len(doc["files"]),
                "compression": doc["compression"],
            }
        )
    return sorted(items, key=lambda item: (item["created"], item["snapshot"]), reverse=True)


def _object(repo, codec, key):
    return confined(repo, f"objects/{codec}/{_hex(key)[:2]}/{key}")


def _get(repo, codec, ref):
    key, size = ref
    if not isinstance(size, int) or not 0 < size <= CHUNKSIZE:
        raise ValueError("Invalid backup segment length")
    path = _object(repo, codec, key)
    if path.stat().st_size > 2 * CHUNKSIZE:
        raise StorageIntegrityError("Invalid backup object size")
    raw = _compression.expand(path.read_bytes(), codec, size)
    if _digest(raw) != key:
        raise StorageIntegrityError("Backup object checksum mismatch")
    return raw


def _put(repo, raw, codec, stats):
    key = _digest(raw)
    ref = [key, len(raw)]
    path = _object(repo, codec, key)
    if path.exists():
        _get(repo, codec, ref)
        stats["reused_objects"] += 1
    else:
        packed = _compression.compress(raw, codec)
        _publish(path, packed, verify=lambda *_: _get(repo, codec, ref))
        stats["new_objects"] += 1
        stats["written_bytes"] += len(packed)
    stats["logical_bytes"] += len(raw)
    return ref


def _segments(path, size, previous, block_size):
    # Reuse a short final segment when new measurements extend a stream.
    lengths = iter(ref[1] for ref in previous)
    with path.open("rb") as stream:
        while size:
            n = min(size, next(lengths, block_size))
            if not 0 < n <= CHUNKSIZE:
                raise ValueError("Invalid segment boundary")
            data = stream.read(n)
            if len(data) != n:
                raise StorageIntegrityError(f"Truncated file during backup: {path.name}")
            yield data
            size -= n


def _capture(root, database, add):
    add("storage.db", database, database.stat().st_size)
    with closing(sqlite3.connect(database)) as db:
        db.row_factory = sqlite3.Row
        report = audit.inspect_files(db, root, full=True)
        _require_clean(report)
        for name, path, size in files(root, db):
            add(name, path, size)


def _last_files(repo):
    existing = list_backups(repo)
    return _load_manifest(repo, existing[0]["snapshot"])["files"] if existing else {}


def backup_storage(source, repository, *, compression="zstd"):
    """Write a new independent snapshot. Prior snapshots are never edited or required."""
    root, repo = separate(source, repository)
    codec = _compression.check(compression)
    previous = _last_files(repo)
    stats = {"logical_bytes": 0, "written_bytes": 0, "new_objects": 0, "reused_objects": 0}
    entries = {}

    def add(name, path, size):
        block_size = 65536 if name == "storage.db" else CHUNKSIZE
        pieces = _segments(path, size, previous.get(name, []), block_size)
        entries[name] = [_put(repo, raw, codec, stats) for raw in pieces]

    with TemporaryDirectory() as directory:
        database = Path(directory) / "storage.db"
        database_copy(root / "storage.db", database)
        _capture(root, database, add)
    doc = {
        "format": _FORMAT,
        "compression": codec,
        "files": entries,
        "created": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":")).encode()
    snapshot = _digest(raw)
    _publish(confined(repo, f"snapshots/{snapshot}.json"), raw)
    return {"snapshot": snapshot, **stats}


def restore_storage(repository, destination, *, snapshot=None):
    """Verify objects and the reconstructed database before publishing a new directory."""
    repo, target = separate(repository, destination)
    if snapshot is None:
        available = list_backups(repo)
        if not available:
            raise FileNotFoundError("No snapshots")
        snapshot = available[0]["snapshot"]
    doc = _load_manifest(repo, snapshot)
    with staging(target) as root:
        for name, refs in doc["files"].items():
            if name != "storage.db" and not name.startswith(("chunks/", "datasets/")):
                raise ValueError("Unexpected snapshot file")
            path = confined(root, name)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("xb") as stream:
                for ref in refs:
                    stream.write(_get(repo, doc["compression"], ref))
                stream.flush()
                os.fsync(stream.fileno())
    return {"snapshot": snapshot, "destination": str(target)}
