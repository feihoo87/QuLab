"""Named configuration journals in the same SQLite database as QuLab experiments."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from qulab.storage import LocalStorage, StorageIntegrityError
from qulab.storage._compression import compress, expand
from qulab.storage._locks import exclusive

from .model import (
    DELETE,
    ConfigRef,
    ConfigSnapshot,
    ConfigStore,
    canonical,
    identity,
    is_integer,
    overlaps,
    path_of,
    plain,
    split_path,
)
from .schema import check_rules, validate
from .spec import schema_of


_SCHEMA = """
CREATE TABLE IF NOT EXISTS config_trees (
    uid TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, rules TEXT NOT NULL,
    parent TEXT, fork_revision INTEGER
);
CREATE TABLE IF NOT EXISTS config_versions (
    uid TEXT NOT NULL, revision INTEGER NOT NULL, digest TEXT NOT NULL,
    created TEXT NOT NULL, author TEXT NOT NULL, reason TEXT NOT NULL,
    source_run TEXT, action TEXT NOT NULL, base_revision INTEGER,
    origin TEXT, changes TEXT NOT NULL, checkpoint BLOB, size INTEGER,
    request_key TEXT, request_hash TEXT,
    PRIMARY KEY(uid,revision), UNIQUE(uid,request_key)
);
CREATE INDEX IF NOT EXISTS config_sources ON config_versions(uid,source_run,revision);
CREATE INDEX IF NOT EXISTS config_authors ON config_versions(uid,author,revision);
CREATE TABLE IF NOT EXISTS config_paths (
    uid TEXT NOT NULL, revision INTEGER NOT NULL, path TEXT NOT NULL,
    PRIMARY KEY(uid,revision,path)
);
CREATE INDEX IF NOT EXISTS config_parameter ON config_paths(uid,path,revision);
"""
_INTERVAL = 32
_META = "revision,digest,created,author,reason,source_run,action,base_revision,origin,request_key"
_ABSENT = object()


class ConfigConflict(ValueError):
    """The writer's assumptions do not hold. No portion of the patch was applied."""

    def __init__(self, expected, actual, paths=(), message="Version changed"):
        self.expected = expected
        self.actual = actual
        self.paths = sorted(set(paths))
        super().__init__(f"CONFIG_CONFLICT: {message} (expected {expected}, current {actual})")


def _text(value, key):
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ValueError(f"Expected nonempty {key}")
    return value


def _rev(n):
    if not is_integer(n) or n < 0:
        raise ValueError("Expected a nonnegative revision")
    return n


def _storage(root, read_only=False, create=False):
    if isinstance(root, LocalStorage):
        if not read_only or root.read_only:
            return root
        root = root.base_path
    root = Path(root).expanduser().resolve()
    if not create and not (root / "storage.db").is_file():
        raise FileNotFoundError(root / "storage.db")
    if read_only:
        return LocalStorage(root, read_only=True)
    with exclusive(root, "initialize"):
        return LocalStorage(root, track_access=False)


def _tree(db, name):
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='config_trees'"
    ).fetchone():
        row = db.execute("SELECT * FROM config_trees WHERE name=?", (name,)).fetchone()
        if row:
            tree = dict(row)
            # Legacy trees stored the path rule dictionary directly.
            descriptor = json.loads(tree["rules"])
            tree["schema"] = None
            if isinstance(descriptor, list):
                version, rules, spec, checksum = descriptor
                if version != 1 or identity([version, rules, spec]) != checksum:
                    raise StorageIntegrityError("Damaged configuration template")
                tree["schema"] = schema_of(spec)
                tree["rules"] = canonical(rules)
            return tree
    raise KeyError(f"Unknown configuration {name!r}")


def _version(db, uid, rev):
    if rev is None:
        sql = (
            "SELECT revision,digest FROM config_versions WHERE uid=? ORDER BY revision DESC LIMIT 1"
        )
        row = db.execute(sql, (uid,)).fetchone()
    else:
        row = db.execute(
            "SELECT revision,digest FROM config_versions WHERE uid=? AND revision=?",
            (uid, _rev(rev)),
        ).fetchone()
    if row is None:
        raise KeyError(f"Unknown revision {rev}")
    return row["revision"], row["digest"]


def _value(snap, path):
    return snap.query(path, _ABSENT)


def _entry(path, before, after):
    record = {"path": path}
    if before is not _ABSENT:
        record["before"] = plain(before)
    if after is not _ABSENT:
        record["after"] = plain(after)
    return record


def _same(a, b):
    if a is _ABSENT or b is _ABSENT:
        return a is b
    return canonical(plain(a)) == canonical(plain(b))


def _diff(before, after, parts=()):
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        for k in sorted(set(before) | set(after)):
            yield from _diff(before.get(k, _ABSENT), after.get(k, _ABSENT), (*parts, k))
    elif not _same(before, after):
        yield _entry(path_of(*parts), before, after)


def _patch(changes):
    return {v["path"]: v.get("after", DELETE) for v in changes}


def _load(db, tree, rev=None):
    uid = tree["uid"]
    number, digest = _version(db, uid, rev)
    base = number - number % _INTERVAL
    row = db.execute(
        "SELECT size,checkpoint FROM config_versions WHERE uid=? AND revision=?", (uid, base)
    ).fetchone()
    if row is None or row["checkpoint"] is None:
        raise StorageIntegrityError("Missing configuration checkpoint")
    snap = ConfigSnapshot(json.loads(expand(row["checkpoint"], "zstd", row["size"])))
    last = base
    for r in db.execute(
        "SELECT revision,changes FROM config_versions "
        "WHERE uid=? AND revision>? AND revision<=? ORDER BY revision",
        (uid, base, number),
    ):
        last += 1
        if last != r["revision"]:
            raise StorageIntegrityError("Missing configuration change")
        snap = snap.overlay(_patch(json.loads(r["changes"])))
    if last != number or identity(snap.as_dict()) != digest:
        raise StorageIntegrityError(f"Damaged configuration revision {number}")
    if tree["schema"] is not None:
        tree["schema"].validate(snap.data)
    return ConfigSnapshot._from_frozen(
        snap.data, number, ConfigRef(tree["name"], uid, number, digest), tree["schema"]
    )


def _save(
    db,
    tree,
    data,
    number,
    changes,
    *,
    author,
    reason,
    action,
    source_run=None,
    base=None,
    origin=None,
    request_key=None,
    request_hash=None,
):
    uid = tree["uid"]
    for key, value in (
        ("author", author),
        ("reason", reason),
        ("source_run", source_run),
        ("key", request_key),
    ):
        if value is not None or key in ("author", "reason"):
            _text(value, key)
    digest = identity(data)
    raw = canonical(data).encode() if number % _INTERVAL == 0 else None
    db.execute(
        "INSERT INTO config_versions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            uid,
            number,
            digest,
            datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            author,
            reason,
            source_run,
            action,
            base,
            canonical(origin) if origin else None,
            canonical(changes),
            compress(raw, "zstd") if raw else None,
            len(raw) if raw else None,
            request_key,
            request_hash,
        ),
    )
    db.executemany(
        "INSERT INTO config_paths VALUES(?,?,?)", [(uid, number, c["path"]) for c in changes]
    )
    return ConfigSnapshot(
        data, number, ConfigRef(tree["name"], uid, number, digest), tree["schema"]
    )


def _create(db, name, data, author, reason, rules, origin=None, schema=None):
    _text(name, "name")
    if db.execute("SELECT 1 FROM config_trees WHERE name=?", (name,)).fetchone():
        raise FileExistsError(f"Configuration {name!r} already exists")
    tree = dict(uid=uuid4().hex, name=name, schema=schema)
    descriptor = rules
    if schema is not None:
        descriptor = [1, rules, schema.describe()]
        descriptor.append(identity(descriptor))
    check_rules(rules)
    validate(data, rules)
    db.execute(
        "INSERT INTO config_trees VALUES(?,?,?,?,?)",
        (
            tree["uid"],
            name,
            canonical(descriptor),
            origin.uid if origin else None,
            origin.revision if origin else None,
        ),
    )
    return _save(
        db,
        tree,
        data,
        0,
        [],
        author=author,
        reason=reason,
        action="fork" if origin else "create",
        origin=asdict(origin) if origin else None,
    )


def _collision(db, uid, base, paths):
    matches = set()
    for row in db.execute(
        "SELECT DISTINCT path FROM config_paths WHERE uid=? AND revision>?", (uid, base)
    ):
        for path in paths:
            if overlaps(path, row["path"]):
                matches.add(row["path"])
    return matches


class PersistentConfigStore(ConfigStore):
    """A named immutable revision sequence. Writes are serialized by LocalStorage."""

    def __init__(self, root, name="default", read_only=False):
        self.storage = _storage(root, read_only)
        self.name = _text(name, "name")
        with self.storage.transaction() as db:
            self._tree = dict(_tree(db, self.name))

    @classmethod
    def initialize(cls, root, data, name, author, reason, rules, schema=None):
        storage = _storage(root, create=True)
        storage.require_write()
        schema = schema_of(schema)
        initial = ConfigSnapshot(schema.instantiate(data) if schema else data, schema=schema)
        with storage.transaction() as db:
            db.executescript(_SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            _create(
                db,
                name,
                initial.as_dict(),
                author,
                reason,
                {} if rules is None else plain(rules),
                schema=schema,
            )
        return cls(storage, name)

    @staticmethod
    def list(root):
        with _storage(root, True).transaction() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='config_trees'").fetchone():
                return []
            return [
                dict(r)
                for r in db.execute(
                    "SELECT name,uid,max(revision) AS revision FROM config_trees "
                    "JOIN config_versions USING(uid) GROUP BY uid ORDER BY name"
                )
            ]

    @property
    def rules(self):
        return json.loads(self._tree["rules"])

    @property
    def schema(self):
        return self._tree["schema"]

    def snapshot(self, revision=None):
        with self.storage.transaction() as db:
            db.execute("BEGIN")
            return _load(db, self._tree, revision)

    def diff(self, start, end=None, *, path=None):
        with self.storage.transaction() as db:
            db.execute("BEGIN")
            a, b = _load(db, self._tree, _rev(start)), _load(db, self._tree, end)
        if path is not None:
            return list(_diff(_value(a, path), _value(b, path), split_path(path)))
        return list(_diff(a.data, b.data))

    def fork(self, name, *, author, reason, revision=None):
        """Start a separate history from a pinned snapshot of this tree."""
        self.storage.require_write()
        with self.storage.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            snap = _load(db, self._tree, revision)
            _create(
                db,
                name,
                snap.as_dict(),
                author,
                reason,
                self.rules,
                snap.source,
                schema=snap.schema,
            )
        return type(self)(self.storage, name)

    def history(self, path=None, *, author=None, source_run=None, limit=50, before=None):
        """Newest first. Pass the last revision as before for stable paging."""
        if not is_integer(limit) or not 1 <= limit <= 500:
            raise ValueError("limit must be 1..500")
        if path is not None:
            split_path(path)
        uid = self._tree["uid"]
        where = ["uid=?"]
        args = [uid]
        if before is not None:
            where.append("revision<?")
            args.append(_rev(before))
        for column, value in (("author", author), ("source_run", source_run)):
            if value is not None:
                where.append(column + "=?")
                args.append(value)
        if path is not None:
            parts = split_path(path)
            parents = [path_of(*parts[: i + 1]) for i in range(len(parts))]
            where.append(
                "(revision=0 OR revision IN (SELECT revision FROM config_paths "
                "WHERE uid=? AND (path IN ("
                + ",".join("?" for _ in parents)
                + ") OR substr(path,1,?)=?)))"
            )
            args.extend([uid, *parents, len(path) + 1, path + "."])
        query = "SELECT " + _META + ",changes FROM config_versions WHERE " + " AND ".join(where)
        result = []
        with self.storage.transaction() as db:
            db.execute("BEGIN")
            for row in db.execute(query + " ORDER BY revision DESC", args):
                rec = dict(row)
                rec["origin"] = json.loads(rec["origin"]) if rec["origin"] else None
                changes = json.loads(rec.pop("changes"))
                if path is None:
                    rec["changes"] = changes
                elif not rec["revision"]:
                    value = _value(_load(db, self._tree, 0), path)
                    if value is _ABSENT:
                        continue
                    rec["changes"] = [_entry(path, _ABSENT, value)]
                else:
                    rec["changes"] = []
                    for event in changes:
                        if not overlaps(path, event["path"]):
                            continue
                        # For a parent replacement show the requested parameter's old/new
                        # value, and omit unrelated changes in the same replacement.
                        tail = split_path(path)[len(split_path(event["path"])) :]
                        if not tail:
                            rec["changes"].append(event)
                            continue

                        def leaf(key):
                            item = event.get(key, _ABSENT)
                            for component in tail:
                                if not isinstance(item, dict):
                                    return _ABSENT
                                item = item.get(component, _ABSENT)
                            return item

                        a, b = leaf("before"), leaf("after")
                        if not _same(a, b):
                            rec["changes"].append(_entry(path, a, b))
                    if not rec["changes"]:
                        continue
                result.append(rec)
                if len(result) == limit:
                    break
        return result

    def commit(
        self,
        patch,
        *,
        expected_revision,
        author,
        reason,
        source_run=None,
        rebase=False,
        watch=(),
        request_key=None,
    ):
        """Compare-and-swap. Explicit rebase also checks every watched dependency."""
        return self._write(
            "commit",
            expected_revision,
            author,
            reason,
            source_run,
            request_key,
            fields=patch,
            rebase=rebase,
            watch=watch,
        )

    def commit_from_run(self, run, patch, *, author, reason, request_key=None):
        """Publish a calibration only if the recorded persistent base is still current."""
        if run.archive.storage.database != self.storage.database:
            raise ValueError("Run must belong to the same archive")
        saved = run.archive.open(run.id)
        if saved.execution_status != "completed" or saved.archive_status != "sealed":
            raise ValueError("Expected a completed sealed run")
        snapshot = saved.plan.snapshot
        ref = snapshot.source
        if (
            not ref
            or ref.uid != self._tree["uid"]
            or self.snapshot(ref.revision).source != ref
            or identity(snapshot.as_dict()) != ref.digest
            or snapshot.schema != self.schema
        ):
            raise ValueError("Run was not prepared from this configuration")
        return self._write(
            "publish", ref.revision, author, reason, saved.id, request_key, fields=patch
        )

    def rollback(self, revision, *, expected_revision, author, reason, path=None, request_key=None):
        """Restore a parameter, subtree or complete configuration as a new version."""
        if path is not None:
            split_path(path)
        return self._write(
            "rollback",
            expected_revision,
            author,
            reason,
            None,
            request_key,
            revision=_rev(revision),
            path=path,
        )

    def merge(self, name, *, revision, expected_revision, author, reason, request_key=None):
        """Publish a reviewed fork with an exact source and target revision."""
        return self._write(
            "merge",
            expected_revision,
            author,
            reason,
            None,
            request_key,
            revision=_rev(revision),
            branch=_text(name, "name"),
        )

    def _write(
        self,
        action,
        expected,
        author,
        reason,
        source_run,
        request_key,
        *,
        fields=None,
        rebase=False,
        watch=(),
        revision=None,
        path=None,
        branch=None,
    ):
        self.storage.require_write()
        uid = self._tree["uid"]
        _rev(expected)
        if not isinstance(rebase, bool) or not isinstance(watch, (list, tuple)):
            raise ValueError("Expected a boolean rebase and a sequence of watched paths")
        for item in watch:
            split_path(item)
        if action in ("commit", "publish"):
            if not isinstance(fields, Mapping) or not fields:
                raise ValueError("Expected a nonempty patch")
            for key in fields:
                split_path(key)
            fields = [
                _entry(k, _ABSENT, _ABSENT if v is DELETE else v) for k, v in sorted(fields.items())
            ]
        fingerprint = identity(
            [
                action,
                expected,
                author,
                reason,
                source_run,
                fields,
                rebase,
                sorted(set(watch)),
                revision,
                path,
                branch,
            ]
        )
        with self.storage.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            current, _ = _version(db, uid, None)
            if request_key is not None:
                _text(request_key, "key")
                prior = db.execute(
                    "SELECT request_hash,revision FROM config_versions "
                    "WHERE uid=? AND request_key=?",
                    (uid, request_key),
                ).fetchone()
                if prior:
                    if fingerprint != prior["request_hash"]:
                        raise ConfigConflict(expected, current, message="Request key already used")
                    return _load(db, self._tree, prior["revision"])
            if expected != current:
                paths = [v["path"] for v in fields or []] + list(watch)
                conflicts = (
                    _collision(db, uid, expected, paths) if expected < current and paths else ()
                )
                if not rebase or expected > current or conflicts:
                    raise ConfigConflict(expected, current, conflicts)
            head = _load(db, self._tree, current)
            origin = None
            if action in ("commit", "publish"):
                patch = _patch(fields)
            elif action == "rollback":
                old = _load(db, self._tree, revision)
                origin = asdict(old.source)
                patch = (
                    {path: old.query(path, DELETE)}
                    if path is not None
                    else _patch(_diff(head.data, old.data))
                )
            else:
                other = _tree(db, branch)
                if other["parent"] != uid:
                    raise ValueError("Can only merge a direct fork")
                incoming = _load(db, other)
                if incoming.revision != revision:
                    raise ConfigConflict(revision, incoming.revision, message="Fork changed")
                base = other["fork_revision"]
                original = _load(db, self._tree, base)
                origin = asdict(incoming.source)
                patch = _patch(_diff(original.data, incoming.data))
                clashes = _collision(db, uid, base, patch)
                if clashes:
                    raise ConfigConflict(base, current, clashes, "Fork conflicts with parent")
            result = head.overlay(patch)
            changes = []
            for key in sorted(patch):
                prev, new = _value(head, key), _value(result, key)
                if not _same(prev, new):
                    changes.append(_entry(key, prev, new))
            if not changes:
                raise ValueError("Patch makes no changes")
            validate(result.data, self.rules, head.data)
            return _save(
                db,
                self._tree,
                result.as_dict(),
                current + 1,
                changes,
                author=author,
                reason=reason,
                source_run=source_run,
                base=expected,
                action=action,
                origin=origin,
                request_key=request_key,
                request_hash=fingerprint,
            )
