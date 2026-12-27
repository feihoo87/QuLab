"""Append-only evidence and model journals in the QuLab storage transaction."""

from datetime import datetime, timezone
import json

from qulab.config.model import canonical, plain
from qulab.storage import LocalStorage, StorageIntegrityError
from qulab.storage._locks import exclusive
from qulab.storage.models.base import reserve_writer

from .records import ModelVersion, Observation, digest, freeze, label, timestamp

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cal_observations (
    id TEXT PRIMARY KEY, machine TEXT, sample TEXT, subject TEXT, quantity TEXT,
    observed TEXT, context TEXT, run TEXT, method TEXT, body TEXT, checksum TEXT
);
CREATE INDEX IF NOT EXISTS cal_lookup ON cal_observations(
    machine, sample, subject, quantity, observed);
CREATE INDEX IF NOT EXISTS cal_runs ON cal_observations(run);
CREATE TABLE IF NOT EXISTS cal_reviews (
    evidence TEXT, revision INTEGER, status TEXT, author TEXT, reason TEXT, created TEXT,
    PRIMARY KEY(evidence, revision)
);
CREATE TABLE IF NOT EXISTS cal_models (
    name TEXT, revision INTEGER, body TEXT, checksum TEXT,
    PRIMARY KEY(name, revision)
);
CREATE TABLE IF NOT EXISTS cal_inputs (
    evidence TEXT, name TEXT, revision INTEGER,
    PRIMARY KEY(evidence, name, revision)
);
"""
_JOIN = """SELECT o.*, r.status, r.revision FROM cal_observations o
    JOIN cal_reviews r ON o.id=r.evidence WHERE
    r.revision=(SELECT max(revision) FROM cal_reviews WHERE evidence=o.id)"""


class Conflict(ValueError):
    """Inconsistent retry or an obsolete review/model revision."""


def _now():
    return timestamp(datetime.now(timezone.utc))


def _decode(row):
    data = json.loads(row["body"])
    if digest(data) != row["checksum"]:
        raise StorageIntegrityError("Calibration checksum mismatch")
    return data


def _read(row):
    obs = Observation.from_dict(_decode(row))
    if obs.id != row["id"]:
        raise StorageIntegrityError("Wrong observation identity")
    return obs


def _revision(value):
    if type(value) is not int or value < 0:
        raise ValueError("Expected a nonnegative revision")
    return value


class CalibrationStore:
    """Local journal. Pass an existing archive.storage or a new local root."""

    def __init__(self, root, *, read_only=False):
        if isinstance(root, LocalStorage):
            if read_only and not root.read_only:
                root = LocalStorage(root.base_path, read_only=True)
            self.storage = root
        elif read_only:
            self.storage = LocalStorage(root, read_only=True)
        else:
            with exclusive(root, "initialize"):
                self.storage = LocalStorage(root, track_access=False)
        if not self.storage.read_only:
            with self.storage.transaction() as db:
                db.executescript(_SCHEMA)

    def append(self, observations):
        """Add a batch atomically. Identical retries return the same IDs."""
        self.storage.require_write()
        records = []
        for obs in observations:
            body = obs.as_dict()
            records.append((obs, obs.id, canonical(body), digest(body)))
        with self.storage.transaction() as db:
            reserve_writer(db.session)
            for obs, key, body, checksum in records:
                old = db.execute(
                    "SELECT checksum FROM cal_observations WHERE id=?", (key,)
                ).fetchone()
                if old:
                    if old[0] != checksum:
                        raise Conflict(f"Changed result for {key}, version the analysis")
                    continue
                db.execute(
                    "INSERT INTO cal_observations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        key,
                        obs.machine,
                        obs.sample,
                        obs.subject,
                        obs.quantity,
                        timestamp(obs.observed_at),
                        digest(obs.context),
                        obs.source.run_id,
                        obs.method,
                        body,
                        checksum,
                    ),
                )
                db.execute(
                    "INSERT INTO cal_reviews VALUES(?,0,?,?,?,?)",
                    (key, obs.status, obs.source.analysis, "initial", _now()),
                )
        return [row[1] for row in records]

    def get(self, key):
        """Fetch the original observation, including its initial decision."""
        with self.storage.transaction() as db:
            row = db.execute("SELECT * FROM cal_observations WHERE id=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            return _read(row)

    def query(
        self,
        *,
        machine=None,
        sample=None,
        subject=None,
        quantity=None,
        context=None,
        run_id=None,
        method=None,
        since=None,
        before=None,
        status="accepted",
        limit=None,
    ):
        """Return observations ordered by acquisition, filtered by *current* review.

        Use status=None for all evidence. Historical replay must use a frozen
        input set or original decisions, never reviews made after a prediction.
        """
        sql, params = _JOIN, []
        for column, value in (
            ("o.machine", machine),
            ("o.sample", sample),
            ("o.subject", subject),
            ("o.quantity", quantity),
            ("o.run", run_id),
            ("o.method", method),
            ("r.status", status),
            ("o.context", None if context is None else digest(context)),
        ):
            if value is not None:
                sql += f" AND {column}=?"
                params.append(value)
        for op, value in ((">=", since), ("<", before)):
            if value is not None:
                sql += f" AND o.observed{op}?"
                params.append(timestamp(value))
        sql += " ORDER BY o.observed,o.id"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_revision(limit))
        with self.storage.transaction() as db:
            return [_read(row) for row in db.execute(sql, params)]

    def reviews(self, key):
        """Inspect all decisions including rejected and superseded evidence."""
        with self.storage.transaction() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM cal_reviews WHERE evidence=? ORDER BY revision", (key,)
                )
            ]

    def review(self, key, status, *, expected_revision, author, reason):
        """Record a decision without modifying evidence or historical models."""
        self.storage.require_write()
        if status not in {"accepted", "rejected", "candidate"}:
            raise ValueError("Unknown decision")
        with self.storage.transaction() as db:
            reserve_writer(db.session)
            row = db.execute(_JOIN + " AND o.id=?", (key,)).fetchone()
            if row is None:
                raise KeyError(key)
            if row["revision"] != _revision(expected_revision):
                raise Conflict("Review changed")
            rev = expected_revision + 1
            db.execute(
                "INSERT INTO cal_reviews VALUES(?,?,?,?,?,?)",
                (key, rev, status, label(author), label(reason), _now()),
            )
            return rev

    def save_model(self, name, payload, evidence, *, expected_revision, author):
        """Freeze a candidate with its ordered, accepted inputs. First revision is 1."""
        self.storage.require_write()
        ids = tuple(evidence)
        if not ids or len(set(ids)) != len(ids):
            raise ValueError("Expected distinct evidence IDs")
        data = dict(
            name=label(name),
            revision=_revision(expected_revision) + 1,
            author=label(author),
            created=_now(),
            evidence=list(ids),
            payload=plain(freeze(payload)),
        )
        with self.storage.transaction() as db:
            reserve_writer(db.session)
            head = db.execute("SELECT max(revision) FROM cal_models WHERE name=?", (name,))
            if (head.fetchone()[0] or 0) != expected_revision:
                raise Conflict("Model changed")
            seen = set()
            for key in ids:
                row = db.execute(_JOIN + " AND o.id=?", (key,)).fetchone()
                if row is None:
                    raise KeyError(key)
                if row["status"] != "accepted":
                    raise Conflict(f"Unaccepted evidence {key}")
                raw = _read(row).input_id
                if raw in seen:
                    raise Conflict("Repeated analysis of the same input")
                seen.add(raw)
            checksum = digest(data)
            db.execute(
                "INSERT INTO cal_models VALUES(?,?,?,?)",
                (name, data["revision"], canonical(data), checksum),
            )
            db.executemany(
                "INSERT INTO cal_inputs VALUES(?,?,?)",
                [(key, name, data["revision"]) for key in ids],
            )
        return ModelVersion(**freeze(data), digest=checksum)

    def model(self, name, revision=None):
        """Load a specific snapshot or the latest candidate."""
        sql = "SELECT * FROM cal_models WHERE name=?"
        params = [name]
        if revision is not None:
            sql += " AND revision=?"
            params.append(_revision(revision))
        with self.storage.transaction() as db:
            row = db.execute(sql + " ORDER BY revision DESC LIMIT 1", params).fetchone()
            if row is None:
                raise KeyError((name, revision))
            data = _decode(row)
            if (data["name"], data["revision"]) != (name, row["revision"]):
                raise StorageIntegrityError("Wrong model identity")
            return ModelVersion(**freeze(data), digest=row["checksum"])

    def versions(self, name=None):
        """Return lightweight model history, without materializing fitted arrays."""
        sql = "SELECT name, revision, checksum FROM cal_models"
        params = ()
        if name is not None:
            sql += " WHERE name=?"
            params = (label(name),)
        with self.storage.transaction() as db:
            return [dict(row) for row in db.execute(sql + " ORDER BY name,revision", params)]

    def affected(self, key):
        """Find all candidate versions that depend on an observation."""
        with self.storage.transaction() as db:
            return [
                tuple(r)
                for r in db.execute(
                    "SELECT name,revision FROM cal_inputs WHERE evidence=? ORDER BY name,revision",
                    (key,),
                )
            ]
