"""Metadata-only searches. Values and user-supplied paths are bound parameters."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from .model import canonical, is_integer

TABLES = """
CREATE TABLE IF NOT EXISTS receipts(run_id TEXT PRIMARY KEY, signature TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS catalog(
    run_id TEXT PRIMARY KEY, name TEXT, program TEXT, target TEXT,
    shots INTEGER, size INTEGER, labels TEXT
);
CREATE TABLE IF NOT EXISTS facets(
    run_id TEXT, kind TEXT, value TEXT, PRIMARY KEY(run_id, kind, value)
) WITHOUT ROWID;
"""
SCHEMA = (
    TABLES
    + """
CREATE INDEX IF NOT EXISTS by_facet ON facets(kind, value, run_id);
CREATE INDEX IF NOT EXISTS by_name ON catalog(name, run_id);
CREATE INDEX IF NOT EXISTS by_start ON runs(started DESC, id DESC);
CREATE INDEX IF NOT EXISTS by_state ON runs(execution, started DESC);
CREATE INDEX IF NOT EXISTS by_plan ON runs(plan_id);
CREATE INDEX IF NOT EXISTS by_point ON fields(run_id, step, attempt, name);
CREATE INDEX IF NOT EXISTS by_status ON attempts(run_id, status);
"""
)


def index_plan(db, uid, plan):
    """Index only descriptors. No results are deserialized during migration."""
    axes = plan["axes"]
    channels = next((a["values"] for a in plan["coords"] if a["name"] == "readout"), [])
    labels = {
        "axis": [a["name"] for a in axes],
        "field": list(plan["outputs"]),
        "readout": channels,
    }
    size = 1
    for axis in axes:
        size *= len(axis["values"])
    db.execute(
        "INSERT INTO catalog VALUES(?,?,?,?,?,?,?)",
        (
            uid,
            plan["name"],
            plan["program"],
            plan["target"],
            plan["shots"],
            size,
            canonical(labels),
        ),
    )
    db.executemany(
        "INSERT OR IGNORE INTO facets VALUES(?,?,?)",
        ((uid, k, str(v)) for k, values in labels.items() for v in values),
    )


def _values(value):
    values = (value,) if isinstance(value, str) else tuple(value)
    if not all(isinstance(v, str) and v.strip() for v in values):
        raise ValueError("Expected nonempty strings")
    return tuple(dict.fromkeys(values))


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Use a timezone-aware timestamp")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _parameters(mapping):
    for key, value in mapping.items():
        parts = key.split(".")
        if (
            parts[0] not in {"config", "request", "inputs", "overrides"}
            or len(parts) < 2
            or any(not p or '"' in p or "\\" in p for p in parts)
        ):
            raise ValueError(f"Invalid plan path {key}")
        if parts[0] == "overrides":
            parts = [parts[0], ".".join(parts[1:])]
        path = "$" + "".join(f'."{p}"' for p in parts)
        if isinstance(value, slice):
            if value.step is not None:
                raise ValueError("Parameter ranges do not accept a stride")
            yield "json_type(r.plan,?) IN ('integer','real')", [path]
            for op, bound in ((">=", value.start), ("<=", value.stop)):
                if bound is not None:
                    if isinstance(bound, bool) or not isinstance(bound, (int, float)):
                        raise TypeError("Expected numeric bounds")
                    canonical(bound)
                    yield f"json_extract(r.plan,?) {op} ?", [path, bound]
        else:
            raw = canonical(value)
            yield (
                (
                    "json_type(r.plan,?)=json_type(?) AND "
                    "json_extract(r.plan,?) IS json_extract(?, '$')"
                ),
                [path, raw, path, raw],
            )


_COLUMNS = {k: f"r.{k}" for k in ("id", "workflow", "plan_id", "execution", "storage")}
_COLUMNS.update({k: f"c.{k}" for k in ("name", "program", "target", "shots")})
_COLUMNS.update(machine="d.machine", sample="d.sample")
_COLUMNS["key"] = "r.request_key"


def _conditions(filters):
    for key, value in filters.items():
        if key in _COLUMNS:
            values = tuple(value) if isinstance(value, (tuple, list, set)) else (value,)
            if not values:
                yield "0", []
            else:
                marks = ",".join("?" for _ in values)
                yield f"{_COLUMNS[key]} IN ({marks})", values
        elif key in ("axis", "field", "readout", "tags"):
            for item in _values(value):
                yield (
                    "r.id IN (SELECT run_id FROM facets WHERE kind=? AND value=?)",
                    [key, item],
                )
        elif key in ("since", "until"):
            op = ">=" if key == "since" else "<"
            yield f"r.started {op} ?", [_utc(value)]
        elif key == "where":
            yield from _parameters(value)
        elif key == "text":
            fields = [
                "r.id",
                "c.name",
                "c.program",
                "c.target",
                "r.workflow",
                "r.request_key",
                "r.error",
            ]
            yield (
                "(" + " OR ".join(f"instr(lower({f}),lower(?))" for f in fields) + ")",
                [value] * len(fields),
            )
        elif key == "attempt":
            yield "EXISTS (SELECT 1 FROM attempts WHERE run_id=r.id AND status=?)", [value]
        else:
            raise ValueError(f"Unknown search filter {key}")


def _query(filters):
    sql = (" FROM runs r JOIN catalog c ON c.run_id=r.id "
           "JOIN datasets d ON d.owner_run=r.id WHERE 1")
    args = []
    for clause, values in _conditions(filters):
        sql += " AND " + clause
        args.extend(values)
    return sql, args


def tags_for(db, uid):
    """Return independent, editable catalog labels."""
    return [
        row[0]
        for row in db.execute(
            "SELECT value FROM facets WHERE run_id=? AND kind='tags' ORDER BY value", (uid,)
        )
    ]


def set_labels(db, uid, tags):
    """Replace all labels inside the caller's transaction."""
    values = _values(tags)
    db.execute("DELETE FROM facets WHERE run_id=? AND kind='tags'", (uid,))
    db.executemany("INSERT INTO facets VALUES(?,'tags',?)", ((uid, t) for t in values))


def temporary_catalog(db):
    """Build an ephemeral index when browsing a pre-catalog journal read-only."""
    db.executescript(TABLES.replace("CREATE TABLE", "CREATE TEMP TABLE"))
    for uid, descriptor in db.execute("SELECT id,plan FROM runs"):
        index_plan(db, uid, json.loads(descriptor))


class CatalogMixin:
    """Metadata operations shared by local archives."""

    def search(self, *, limit=100, offset=0, newest=True, **filters):
        """Return a page of summaries. Time range is [since, until) in UTC."""
        if not all(is_integer(v) and v >= 0 for v in (limit, offset)):
            raise ValueError("limit and offset must be nonnegative integers")
        sql, args = _query(filters)
        order = "DESC" if newest else "ASC"
        columns = (
            "SELECT r.id,r.plan_id,r.workflow,r.request_key,r.started,r.ended,"
            "d.machine,d.sample,r.execution,r.storage,r.error,"
            "c.name,c.program,c.target,c.size,c.shots,c.labels,"
            "(SELECT json_group_array(value) FROM facets WHERE run_id=r.id AND kind='tags') AS tags"
        )
        with self.transaction() as db:
            if self.legacy_catalog:
                temporary_catalog(db)
            rows = db.execute(
                columns + sql + f" ORDER BY r.started {order},r.id {order} LIMIT ? OFFSET ?",
                [*args, limit, offset],
            )
            page = []
            for row in rows:
                item = dict(row)
                item["tags"] = json.loads(item["tags"])
                item.update(json.loads(item.pop("labels")))
                page.append(item)
            return page

    def iter_ids(self, *, newest=True, **filters):
        """Stream matching identifiers under one stable read snapshot."""
        sql, args = _query(filters)
        order = "DESC" if newest else "ASC"
        with self.transaction() as db:
            if self.legacy_catalog:
                temporary_catalog(db)
            for row in db.execute(
                "SELECT r.id" + sql + f" ORDER BY r.started {order},r.id {order}", args
            ):
                yield row[0]

    def count(self, **filters):
        """Count matching runs with the same predicates as search."""
        sql, args = _query(filters)
        with self.transaction() as db:
            if self.legacy_catalog:
                temporary_catalog(db)
            return db.execute("SELECT count(*)" + sql, args).fetchone()[0]

    def set_tags(self, run_id, tags):
        """Change catalog tags without changing a sealed measurement."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone():
                raise KeyError(run_id)
            set_labels(db, run_id, tags)
            return tags_for(db, run_id)
