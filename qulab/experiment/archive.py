"""Local P0 journal. One durable intent and one atomic publication per attempt."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from qulab.storage import LocalStorage

from . import bundles, tasks
from ._locks import exclusive
from .exchange import export_run
from .catalog import SCHEMA, CatalogMixin, index_plan, tags_for
from .codec import encode, publish
from .dataset import Dataset
from .model import ExecutionPlan, canonical, frozen, plain


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, plan TEXT NOT NULL,
    workflow TEXT, request_key TEXT, execution TEXT NOT NULL, storage TEXT NOT NULL,
    started TEXT NOT NULL, ended TEXT, error TEXT, UNIQUE(workflow,request_key)
);
CREATE TABLE IF NOT EXISTS attempts(
    run_id TEXT, step INTEGER, attempt INTEGER, status TEXT NOT NULL,
    started TEXT NOT NULL, ended TEXT, evidence TEXT, error TEXT,
    PRIMARY KEY(run_id,step,attempt)
);
CREATE UNIQUE INDEX IF NOT EXISTS selected ON attempts(run_id,step) WHERE status='ok';
CREATE TABLE IF NOT EXISTS fields(
    run_id TEXT, name TEXT, step INTEGER, attempt INTEGER, dtype TEXT,
    array_id INTEGER NOT NULL, stop INTEGER NOT NULL,
    PRIMARY KEY(run_id,name,step,attempt),
    FOREIGN KEY(run_id,step,attempt) REFERENCES attempts(run_id,step,attempt),
    FOREIGN KEY(array_id,stop) REFERENCES array_records(array_id,stop)
) WITHOUT ROWID;
CREATE VIEW IF NOT EXISTS field_records AS
    SELECT f.run_id,f.name,f.step,f.attempt,f.dtype,r.*,a.file_path,a.dataset_id,
           a.name AS array_name,d.owner_run
    FROM fields f JOIN array_records r USING(array_id,stop)
    JOIN arrays a ON a.id=r.array_id JOIN datasets d ON d.id=a.dataset_id;
"""


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Archive(CatalogMixin):
    """Directory-backed journal. Reopening never runs or imports experiment programs."""

    def __init__(self, directory, *, read_only=False):
        if isinstance(directory, LocalStorage):
            self.storage = directory
            if read_only and not directory.read_only:
                self.storage = LocalStorage(directory.base_path, read_only=True)
        elif read_only:
            self.storage = LocalStorage(directory, read_only=True)
        else:
            # The ORM checks tables before creating them. Cold writers may otherwise race.
            with exclusive(directory, "initialize"):
                self.storage = LocalStorage(directory, track_access=False)
        self.path = self.storage.database
        self.read_only = self.storage.read_only
        self.legacy_catalog = False
        if self.read_only:
            if not self.path.is_file():
                raise FileNotFoundError(self.path)
            with self.transaction() as db:
                if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
                    raise ValueError("No experiment journal in this store")
                self.legacy_catalog = not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog'"
                ).fetchone()
            return
        with self.transaction() as db:
            db.executescript(_SCHEMA + SCHEMA + tasks.SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            missing = (
                "SELECT id,plan FROM runs r WHERE NOT EXISTS"
                " (SELECT 1 FROM catalog c WHERE c.run_id=r.id)"
            )
            for uid, descriptor in db.execute(missing):
                index_plan(db, uid, json.loads(descriptor))

    def transaction(self):
        """Share storage's connection, writer lock and publication boundary."""
        return self.storage.transaction()

    def claim(  # pylint: disable=too-many-arguments
        self, plan, workflow, key, *, machine=None, sample=None, ticket=None
    ):
        """Atomically reserve a workflow key. A replay never acquires execution rights."""
        plan.verify()
        plan_id = plan.plan_id
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT r.id,r.plan_id,d.machine,d.sample FROM runs r "
                "JOIN datasets d ON d.owner_run=r.id WHERE workflow=? AND request_key=?",
                (workflow, key),
            ).fetchone()
            if prior:
                if prior["plan_id"] != plan_id:
                    raise ValueError(f"PLAN_CONFLICT: {key}")
                if (machine is not None and machine != prior["machine"]) or (
                    sample is not None and sample != prior["sample"]
                ):
                    raise ValueError(f"DATASET_CONFLICT: {key}")
                if ticket:
                    ticket.check_existing(db, prior["id"])
                return prior["id"], False
            if ticket:
                ticket.admit(db)
            run_id = uuid4().hex
            db.execute(
                "INSERT INTO runs VALUES(?,?,?,?,?,?,'open',?,NULL,NULL)",
                (
                    run_id,
                    plan_id,
                    canonical(plan.describe()),
                    workflow,
                    key,
                    "queued" if ticket else "running",
                    _now(),
                ),
            )
            if ticket:
                db.execute(
                    "INSERT INTO run_tasks(run_id,resource,mode) VALUES(?,?,?)",
                    (run_id, ticket.resource, ticket.mode),
                )
            db.create_series(run_id, plan.experiment.name, machine=machine, sample=sample)
            index_plan(db, run_id, plan.describe())
            return run_id, True

    def history(self, workflow):
        """Ordered references for deterministic, read-only workflow replay."""
        with self.transaction() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT id,request_key,plan_id FROM runs WHERE workflow=?"
                    " ORDER BY started,rowid",
                    (workflow,),
                )
            ]

    def inspect(self, run_id):
        """Fetch status and point counts without reading arrays."""
        with self.transaction() as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT r.id,plan_id,workflow,request_key,execution,storage,started,ended,error,"
                "d.machine,d.sample FROM runs r JOIN datasets d ON d.owner_run=r.id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            if not row:
                raise KeyError(run_id)
            counts = dict(
                db.execute(
                    "SELECT status,count(*) FROM attempts WHERE run_id=? GROUP BY status",
                    (run_id,),
                )
            )
            return dict(
                row, attempts=counts, tags=[] if self.legacy_catalog else tags_for(db, run_id)
            )

    def open(self, run_id, *, allow_partial=False):
        """Require explicit opt-in to inspect incomplete or interrupted measurements."""
        info = self.inspect(run_id)
        if not allow_partial and (info["execution"], info["storage"]) != (
            "completed",
            "sealed",
        ):
            raise RuntimeError(f"INCOMPLETE: {run_id} ({info['execution']}, {info['storage']})")
        with self.transaction() as db:
            raw = db.execute("SELECT plan FROM runs WHERE id=?", (run_id,)).fetchone()[0]
        plan = ExecutionPlan.restore(json.loads(raw))
        if plan.plan_id != info["plan_id"]:
            raise ValueError("Plan identity mismatch")
        return Run(self, plan, frozen(info))

    def import_run(self, directory):
        """Import one sealed directory transactionally, without running code."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            uid = bundles.load_bundle(db, Path(directory))
        return self.open(uid, allow_partial=True)

    def export_runs(self, directory, **filters):
        """Export the complete filtered collection, oldest first."""
        return bundles.export_runs(self, directory, filters)

    def import_runs(self, directory):
        """Restore a whole collection, returning its ordered run IDs."""
        return bundles.import_runs(self, directory)

    @staticmethod
    def _require_open(db, run_id):
        row = db.execute(
            "SELECT 1 FROM runs WHERE id=? AND execution='running' AND storage='open'",
            (run_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"No open run: {run_id}")

    def start(self, key, *, skipped=False):
        """Reserve the attempt before execution. A lost reply remains unknown."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_open(db, key.run_id)
            if db.execute(
                "SELECT 1 FROM run_tasks WHERE run_id=? AND cancel_requested IS NOT NULL",
                (key.run_id,),
            ).fetchone():
                return False
            db.execute(
                "UPDATE run_tasks SET current_step=?,done=done+? WHERE run_id=?",
                (key.step_id, int(skipped), key.run_id),
            )
            db.execute(
                "INSERT INTO attempts VALUES(?,?,?,?,?,?,NULL,NULL)",
                (
                    *key,
                    "skipped" if skipped else "unknown",
                    _now(),
                    _now() if skipped else None,
                ),
            )

        return True

    def fail(self, key, status, error):
        """Preserve rejection or uncertainty without touching a published result."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_open(db, key.run_id)
            db.execute(
                "UPDATE attempts SET status=?,error=?,ended=?"
                " WHERE run_id=? AND step=? AND attempt=? AND status='unknown'",
                (status, str(error), _now(), *key),
            )

    def commit(self, result):
        """Publish all fields together. Identical retransmissions are harmless."""
        key = result.key
        evidence = canonical(plain(result.evidence))
        payloads = {k: encode(v) for k, v in result.fields.items()}
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT status,evidence,ended FROM attempts"
                " WHERE run_id=? AND step=? AND attempt=?",
                key,
            ).fetchone()
            if current and current["status"] == "ok":
                rows = db.execute(
                    "SELECT * FROM field_records WHERE run_id=? AND step=? AND attempt=?", key
                )
                saved = {row["name"]: db.sample(row) for row in rows}
                if saved == payloads and current["evidence"] == evidence:
                    return
                raise ValueError("Conflicting retransmission")
            self._require_open(db, key.run_id)
            if not current or current["status"] != "unknown" or current["ended"]:
                raise ValueError("No open attempt")
            for name in payloads:
                dtype = result.fields[name].values.dtype.str
                prior = db.execute(
                    "SELECT dtype FROM fields WHERE run_id=? AND name=? LIMIT 1",
                    (key.run_id, name),
                ).fetchone()
                if prior and prior[0] != dtype:
                    raise ValueError(f"Result dtype changed for {name}")
            publish(db, key.run_id, [(key, payloads)])
            db.execute(
                "UPDATE run_tasks SET done=done+1,current_step=NULL WHERE run_id=?",
                (key.run_id,),
            )
            db.execute(
                "UPDATE attempts SET status='ok',evidence=?,ended=?"
                " WHERE run_id=? AND step=? AND attempt=?",
                (evidence, _now(), *key),
            )

    def finish(self, run_id, execution, storage="sealed", error=None):
        """Execution and durable archival have independent outcomes."""
        with self.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_open(db, run_id)
            if storage == "sealed":
                for name, block in db.compact_series(run_id):
                    db.execute(
                        "UPDATE fields SET stop=? WHERE run_id=? AND name=? AND step>=? AND step<?",
                        (
                            block.stop,
                            run_id,
                            name,
                            block.first_idx,
                            block.first_idx + block.span,
                        ),
                    )
            db.execute("UPDATE run_tasks SET current_step=NULL WHERE run_id=?", (run_id,))
            if execution == "unknown":
                db.execute(
                    "INSERT OR REPLACE INTO task_holds(resource,run_id) "
                    "SELECT resource,run_id FROM run_tasks WHERE run_id=? AND mode='worker' "
                    "AND resource!='sim'",
                    (run_id,),
                )
            db.execute(
                "UPDATE runs SET execution=?,storage=?,ended=?,error=? WHERE id=?",
                (execution, storage, _now(), error, run_id),
            )


@dataclass(frozen=True)
class Run:
    """Recorded execution. Metadata access never loads arrays."""

    archive: Archive
    plan: ExecutionPlan
    info: dict

    @property
    def id(self):
        """Globally scoped run identity."""
        return self.info["id"]

    @property
    def dataset_id(self):
        """Local dataset identifier. Portable bundles preserve the run ID instead."""
        with self.archive.transaction() as db:
            row = db.execute("SELECT id FROM datasets WHERE owner_run=?", (self.id,)).fetchone()
            if row is None:
                raise KeyError(self.id)
            return row[0]

    @property
    def dataset(self):
        """Native storage dataset, indexed by logical step, with archive-owned arrays."""
        return self.archive.storage.get_dataset(self.dataset_id)

    @property
    def execution_status(self):
        """Execution outcome at open time."""
        return self.info["execution"]

    @property
    def archive_status(self):
        """Storage outcome at open time."""
        return self.info["storage"]

    @property
    def data(self):
        """Lazy field-wise access."""
        return Dataset(self)

    def export(self, directory):
        """Export the full sealed run with execution history, masks and tags."""
        return export_run(self, directory)

    def attempts(self, step_id=None):
        """Ordered log, including failed and unknown attempts."""
        sql = (
            "SELECT run_id,step,attempt,status,NULLIF(started,'') AS started,ended,evidence,error"
            " FROM attempts WHERE run_id=?"
        )
        args = [self.id]
        if step_id is not None:
            sql += " AND step=?"
            args.append(step_id)
        with self.archive.transaction() as db:
            return [dict(r) for r in db.execute(sql + " ORDER BY rowid", args)]

    def evidence(self, step_id, *, attempt=None):
        """Recorded facts only. Missing evidence is never reconstructed."""
        for row in self.attempts(step_id):
            if row["status"] == "ok" if attempt is None else row["attempt"] == attempt:
                return dict(row, evidence=json.loads(row["evidence"] or "{}"))
        raise KeyError((step_id, attempt))

    def config_at(self, step_id, *, attempt=None):
        """Point entry configuration, distinct from actual sent/read-back values."""
        self.evidence(step_id, attempt=attempt)
        return self.plan.step(step_id).config
