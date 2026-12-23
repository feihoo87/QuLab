"""Durable task projections over the run journal. One task is exactly one run."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .model import ExecutionPlan, canonical


SCHEMA = """
CREATE TABLE IF NOT EXISTS run_tasks(
    seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL UNIQUE REFERENCES runs(id),
    resource TEXT NOT NULL, mode TEXT NOT NULL, acquired TEXT, worker_pid INTEGER,
    cancel_requested TEXT, done INTEGER NOT NULL DEFAULT 0, current_step INTEGER
);
CREATE INDEX IF NOT EXISTS task_fifo ON run_tasks(resource, seq)
    WHERE acquired IS NULL AND cancel_requested IS NULL;
CREATE TABLE IF NOT EXISTS task_wakeups(resource TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS task_plans(
    resource TEXT NOT NULL, plan_id TEXT NOT NULL, plan TEXT NOT NULL,
    name TEXT NOT NULL, target TEXT NOT NULL, points INTEGER NOT NULL,
    PRIMARY KEY(resource, plan_id)
);
CREATE TABLE IF NOT EXISTS task_holds(
    resource TEXT PRIMARY KEY, run_id TEXT NOT NULL
);
"""

_STATE = """CASE
    WHEN r.execution='running' AND t.cancel_requested IS NOT NULL THEN 'cancel_requested'
    WHEN r.storage='failed' THEN 'archive_failed'
    ELSE r.execution END"""
_FROM = " FROM run_tasks t JOIN runs r ON r.id=t.run_id "
_SELECT = f"""
SELECT r.id AS run_id, r.plan_id, r.workflow AS workflow_id, r.request_key AS key,
       r.execution, r.storage, r.error, r.started AS submitted, r.ended,
       t.resource, t.mode, t.acquired, t.worker_pid, t.cancel_requested,
       t.done, t.current_step, c.size AS total, c.name, c.target, d.machine, d.sample,
       {_STATE} AS state,
       CASE WHEN r.execution='queued' THEN (
           SELECT COUNT(*) FROM run_tasks x JOIN runs y ON y.id=x.run_id
           WHERE x.resource=t.resource AND x.seq<=t.seq AND y.execution='queued'
             AND x.acquired IS NULL AND x.cancel_requested IS NULL
       ) END AS position
{_FROM} JOIN catalog c ON c.run_id=r.id JOIN datasets d ON d.owner_run=r.id
"""


def now():
    """UTC clock used for journal transitions."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class TaskConflict(RuntimeError):
    """A request conflicts with a resource or an existing task identity."""

    def __init__(self, message):
        super().__init__(f"TASK_CONFLICT: {message}")


@dataclass(frozen=True)
class Ticket:
    """Admission constraints checked inside the workflow claim transaction."""

    resource: str
    mode: str
    capacity: int = 64

    def admit(self, db):
        """Reject before creating a dataset, a run, or a workflow key."""
        if not self.resource.strip() or len(self.resource) > 160:
            raise ValueError("Invalid resource name")
        if (
            self.capacity <= 0
            or db.execute(
                "SELECT count(*) FROM run_tasks WHERE resource=? "
                "AND acquired IS NULL AND cancel_requested IS NULL",
                (self.resource,),
            ).fetchone()[0]
            >= self.capacity
        ):
            raise TaskConflict(f"Queue full: {self.resource}")

    def check_existing(self, db, uid):
        """Reusing a request cannot silently move it to another persistent queue."""
        row = db.execute(
            "SELECT resource,mode FROM run_tasks WHERE run_id=?", (uid,)
        ).fetchone()
        if self.mode == "worker" and (not row or tuple(row) != (self.resource, self.mode)):
            raise TaskConflict("Workflow key already used outside this queue")


def _task(row):
    if row is None:
        raise KeyError("Task not found")
    item = dict(row)
    item["terminal"] = item["ended"] is not None
    return item


def _activate(db, uid):
    changed = db.execute(
        "UPDATE runs SET execution='running' WHERE id=? AND execution='queued'", (uid,)
    ).rowcount
    if changed:
        db.execute(
            "UPDATE run_tasks SET acquired=?,worker_pid=? WHERE run_id=?",
            (now(), os.getpid(), uid),
        )
    return bool(changed)


class TaskQueue:
    """Query any scheduled run. Enqueue data-only plans for a named worker."""

    def __init__(self, archive):
        self.archive = archive

    def get(self, run_id):
        """One snapshot without opening the plan, attempts, or measurements."""
        with self.archive.transaction() as db:
            return _task(db.execute(_SELECT + " WHERE r.id=?", (run_id,)).fetchone())

    def list(
        self, *, resource=None, state=None, workflow_id=None, key=None, limit=20, offset=0
    ):  # pylint: disable=too-many-arguments
        """Newest submissions first. Use position for the FIFO order."""
        where, params = [], []
        for name, value in (
            ("t.resource", resource),
            (_STATE, state),
            ("r.workflow", workflow_id),
            ("r.request_key", key),
        ):
            if value is not None:
                where.append(name + "=?")
                params.append(value)
        sql = _SELECT + (" WHERE " + " AND ".join(where) if where else "")
        with self.archive.transaction() as db:
            rows = db.execute(
                sql + " ORDER BY t.seq DESC LIMIT ? OFFSET ?", (*params, limit, offset)
            )
            return [_task(row) for row in rows]

    def resources(self):
        """Report active owners, waiting counts and recovery holds within this archive."""
        with self.archive.transaction() as db:
            rows = db.execute("""
                WITH groups AS (
                    SELECT resource FROM run_tasks WHERE mode='worker'
                    UNION SELECT resource FROM task_plans
                    UNION SELECT resource FROM run_tasks JOIN runs ON runs.id=run_id
                        WHERE execution IN ('queued','running')
                )
                SELECT g.resource,
                    MAX(CASE WHEN r.execution='running' THEN r.id END) AS run_id,
                    MAX(CASE WHEN r.execution='running' THEN t.worker_pid END) AS worker_pid,
                    SUM(CASE WHEN r.execution='queued' THEN 1 ELSE 0 END) AS queued,
                    h.run_id AS recovery_required
                FROM groups g LEFT JOIN run_tasks t USING(resource)
                LEFT JOIN runs r ON r.id=t.run_id LEFT JOIN task_holds h USING(resource)
                GROUP BY g.resource ORDER BY g.resource
            """)
            return [dict(row) for row in rows]

    def wait(self, run_id, timeout=30):
        """Bounded observation. A timeout returns the current snapshot, never cancels."""
        deadline = time.monotonic() + timeout
        while True:
            task = self.get(run_id)
            remaining = deadline - time.monotonic()
            if task["terminal"] or remaining <= 0:
                return task
            time.sleep(min(0.1, remaining))

    def cancel(self, run_id):
        """Queued cancels immediately. Active requests stop before the next intent."""
        with self.archive.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT r.execution" + _FROM + "WHERE r.id=?", (run_id,)
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            if row[0] in ("queued", "running"):
                stamp = now()
                db.execute(
                    "UPDATE run_tasks SET cancel_requested=COALESCE(cancel_requested,?) "
                    "WHERE run_id=?",
                    (stamp, run_id),
                )
                db.execute(
                    "UPDATE runs SET execution='canceled',storage='sealed',ended=? "
                    "WHERE id=? AND execution='queued'",
                    (stamp, run_id),
                )
            return _task(db.execute(_SELECT + " WHERE r.id=?", (run_id,)).fetchone())

    def activate_local(self, uid):
        """Only the original local executor may start its claim."""
        with self.archive.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute(
                "SELECT 1 FROM run_tasks WHERE run_id=? AND mode='local'", (uid,)
            ).fetchone():
                raise TaskConflict("Expected a local claim")
            return _activate(db, uid)

    def wake_simulator(self, launch, *, force=False):
        """Coalesce concurrent submissions until the drainer atomically observes an empty FIFO."""
        with self.archive.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            first = db.execute("INSERT OR IGNORE INTO task_wakeups VALUES('sim')").rowcount
            if first or force:
                return launch(self)
            return None

    def take(self, resource):
        """Claim the oldest worker task while holding the resource's process lock."""
        with self.archive.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM task_holds WHERE resource=?", (resource,)).fetchone():
                return None
            row = db.execute(
                "SELECT r.id"
                + _FROM
                + "WHERE t.resource=? AND t.mode='worker' AND r.execution='queued' "
                "AND t.acquired IS NULL AND t.cancel_requested IS NULL ORDER BY t.seq LIMIT 1",
                (resource,),
            ).fetchone()
            if row is None:
                db.execute("DELETE FROM task_wakeups WHERE resource=?", (resource,))
                return None
            _activate(db, row[0])
            return row[0]

    def plans(self, resource=None):
        """List operator-published plan IDs without revealing configuration snapshots."""
        with self.archive.transaction() as db:
            rows = db.execute(
                "SELECT resource,plan_id,name,target,points, "
                "json_extract(plan,'$.request.key') AS request_key FROM task_plans "
                "WHERE ? IS NULL OR resource=? ORDER BY resource,name,plan_id",
                (resource, resource),
            )
            return [dict(row) for row in rows]

    def published(self, resource, plan_id):
        """Restore a fixed plan. A CLI caller cannot supply a driver, code, or overrides."""
        with self.archive.transaction() as db:
            row = db.execute(
                "SELECT plan FROM task_plans WHERE resource=? AND plan_id=?",
                (resource, plan_id),
            ).fetchone()
        if not row:
            raise KeyError(f"Plan not published on {resource}")
        plan = ExecutionPlan.restore(json.loads(row[0]))
        if plan.plan_id != plan_id:
            raise TaskConflict("Published plan identity mismatch")
        return plan

    def publish(self, resource, plan):
        """Declare a plan for discovery. Workers independently check their allowlist."""
        plan.verify()
        with self.archive.transaction() as db:
            db.execute(
                "INSERT OR IGNORE INTO task_plans VALUES(?,?,?,?,?,?)",
                (
                    resource,
                    plan.plan_id,
                    canonical(plan.describe()),
                    plan.experiment.name,
                    plan.target,
                    plan.experiment.size,
                ),
            )

    def submit(self, resource, plan, *, workflow_id, key=None, machine=None, sample=None):  # pylint: disable=too-many-arguments
        """Atomically enqueue once. Repeated keys return the existing task at any state."""
        if resource.startswith("local:"):
            raise ValueError("Reserved local resource name")
        requested = plan.request.get("key")
        key = requested if key is None else key
        if (
            not workflow_id
            or not workflow_id.strip()
            or not isinstance(key, str)
            or not key.strip()
        ):
            raise ValueError("Expected workflow_id and request key")
        if requested is not None and requested != key:
            raise ValueError("Workflow key differs from request")
        uid, created = self.archive.claim(
            plan,
            workflow_id,
            key,
            machine=machine,
            sample=sample,
            ticket=Ticket(resource, "worker"),
        )
        return self.get(uid), created
