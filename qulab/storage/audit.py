"""Read-only checks for the default LocalStorage layout. Never deserialize payloads."""

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from types import SimpleNamespace

from . import _blocks
from .chunk import verify_chunk

from ._assets import REFERENCES as _REFERENCES


def _metadata(db, report):
    for row in db.execute("PRAGMA quick_check"):
        if row[0] != "ok":
            report["errors"].append(row[0])
    for table, uid, _, _ in db.execute("PRAGMA foreign_key_check"):
        report["errors"].append(f"Missing foreign key in {table} row {uid}")
    for uid, name in db.execute(
        "SELECT dataset_id,name FROM arrays GROUP BY dataset_id,name HAVING count(*)>1"
    ):
        report["errors"].append(f"Duplicate array {uid}/{name}")
    for table, query in (
        ("configs", "SELECT config_id FROM datasets"),
        ("scripts", "SELECT script_id FROM datasets UNION ALL SELECT script_id FROM documents"),
    ):
        sql = (
            f"WITH refs(owner) AS ({query}), totals AS "
            "(SELECT owner,count(*) n FROM refs GROUP BY owner) "
            f"SELECT id,ref_count,coalesce(n,0) FROM {table} LEFT JOIN totals ON id=owner "
            "WHERE ref_count!=coalesce(n,0)"
        )
        for uid, count, actual in db.execute(sql):
            report["errors"].append(f"{table} {uid}: references {count}, expected {actual}")


def _journal(db, report):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'"
    ).fetchone():
        return
    for (uid,) in db.execute("SELECT id FROM runs EXCEPT SELECT owner_run FROM datasets"):
        report["errors"].append(f"Missing dataset for run {uid}")
    for uid, name, step in db.execute(
        "SELECT run_id,name,step FROM field_records WHERE owner_run!=run_id "
        "OR array_name!=name OR step<first_idx OR step>=first_idx+span"
    ):
        report["errors"].append(f"Incorrect field reference {uid}/{name} step {step}")
    for uid, name, stop in db.execute(
        "SELECT d.owner_run,a.name,r.stop FROM array_records r JOIN arrays a ON a.id=r.array_id "
        "JOIN datasets d ON d.id=a.dataset_id WHERE d.owner_run IS NOT NULL "
        "AND r.span!=(SELECT count(*) FROM fields f WHERE f.run_id=d.owner_run AND f.name=a.name "
        "AND f.step>=r.first_idx AND f.step<r.first_idx+r.span "
        "AND f.array_id=a.id AND f.stop=r.stop)"
    ):
        report["errors"].append(f"Missing field reference {uid}/{name} at {stop}")


def _chunks(db, root, report, full):
    for (key,) in db.execute(_REFERENCES):
        if key is None:
            continue
        report["chunks"] += 1
        try:
            if not re.fullmatch("[0-9a-f]{40}", key):
                raise ValueError(f"Malformed chunk key {key}")
            path = root / "chunks" / key[:2] / key[2:4] / key
            if not path.resolve().is_relative_to(root) or not path.is_file():
                raise FileNotFoundError(f"Missing chunk {key}")
            if full:
                verify_chunk(path, key)
        except (OSError, ValueError) as exc:
            report["errors"].append(str(exc))


def _check_index(db, uid, path, report, lower):
    size = path.stat().st_size if path.exists() else 0
    limit = (
        db.execute("SELECT max(stop) FROM array_records WHERE array_id=?", (uid,)).fetchone()[0]
        or 0
    )
    if not limit and lower:
        raise ValueError("Missing record index")
    if limit > size:
        raise ValueError(f"Truncated file ({size} of {limit} bytes)")
    if size > limit:
        report["warnings"].append(f"Array {uid}: {size - limit} unpublished trailing bytes")
    if not report["full"] or not limit:
        return
    previous = 0
    with path.open("rb") as stream:
        sql = "SELECT * FROM array_records WHERE array_id=? ORDER BY stop"
        for record in db.execute(sql, (uid,)):
            row = SimpleNamespace(**dict(record))
            stop, length = row.stop, row.length
            start = stop - length
            if length <= 0 or start < previous:
                raise ValueError("Overlapping or invalid record range")
            if start > previous:
                report["warnings"].append(f"Array {uid}: {start - previous} unindexed bytes")
            _blocks.verify(stream, row)
            previous = stop
            report["records_verified"] += row.span
            report["blocks_verified"] += 1


def _arrays(db, root, report):
    for row in db.execute(
        "SELECT id,dataset_id,file_path,storage_type,lu,inner_shape FROM arrays"
    ):
        uid, ds, relative, kind, lower, inner = row
        report["arrays"] += 1
        if kind == "pattern":
            continue
        try:
            folder = root / "datasets" / str(ds)
            path = folder / relative
            if not path.resolve().is_relative_to(
                folder.resolve()
            ) or not folder.resolve().is_relative_to(root):
                raise ValueError("Path outside dataset")
            if kind in ("indexed", "numeric"):
                _check_index(
                    db, uid, path, report, kind == "numeric" or json.loads(lower or "[]")
                )
            elif not path.is_file() and (
                kind == "fixed" or json.loads(lower or "[]") or json.loads(inner or "[]")
            ):
                raise ValueError("Missing data file")
            elif path.exists() or json.loads(inner or "[]"):
                report["unverified_arrays"] += 1
        except (ValueError, OSError, sqlite3.Error) as exc:
            report["errors"].append(f"Dataset {ds} array {uid}: {exc}")


def verify_storage(directory, *, full=False):
    """Inspect a local SQLite store without creating a database, migrating or repairing it."""
    root = Path(directory).resolve()
    database = root / "storage.db"
    if not database.is_file():
        raise FileNotFoundError(database)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return inspect_files(db, root, full=full)


def inspect_files(db, root, *, full):
    """Check payloads against a pinned metadata snapshot."""
    report = {
        "errors": [],
        "warnings": [],
        "chunks": 0,
        "arrays": 0,
        "records_verified": 0,
        "blocks_verified": 0,
        "unverified_arrays": 0,
        "full": full,
    }
    try:
        _metadata(db, report)
        _journal(db, report)
        _chunks(db, root, report, full)
        _arrays(db, root, report)
    except sqlite3.Error as exc:
        report["errors"].append(str(exc))
    return report
