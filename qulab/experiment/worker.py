"""Trusted bindings for persistent FIFO queues. No network service or code loading."""

from __future__ import annotations

from ._locks import exclusive
from ._runner import Job, lane_for
from .tasks import TaskConflict, TaskQueue


class TaskWorker:
    """Bind one trusted Lab and a set of approved plans to one named resource."""

    def __init__(self, lab, resource):
        if not resource.strip() or resource.startswith("local:") or len(resource) > 160:
            raise ValueError("Invalid worker resource")
        self.lab = lab
        self.resource = resource
        self.queue = TaskQueue(lab.archive)
        self._allowed = set()
        if resource == "sim" and lab.backend.target != "simulation/fixture-v1":
            raise ValueError("The sim queue is reserved for the built-in fixture")

    def publish(self, plan):
        """Allow this exact frozen plan on this worker and publish it to local clients."""
        if self.resource == "sim":
            raise ValueError("Use sim.plan for built-in simulation requests")
        self.lab.check_plan(plan)
        self.queue.publish(self.resource, plan)
        self._allowed.add(plan.plan_id)
        return plan.plan_id

    def _recover(self):
        # Only the holder of the OS lock may classify an earlier worker as lost.
        with self.lab.archive.transaction() as db:
            active = db.execute(
                "SELECT id FROM runs JOIN run_tasks t ON t.run_id=runs.id "
                "WHERE resource=? AND mode='worker' AND execution='running'",
                (self.resource,),
            ).fetchall()
        for row in active:
            self.lab.archive.finish(
                row[0], "unknown", error="Worker lost. No automatic replay."
            )

    def confirm_recovered(self, run_id):
        """Operator only. Clear an identified hold after checking the actual device."""
        with self.lab.archive.transaction() as db:
            if not db.execute(
                "DELETE FROM task_holds WHERE resource=? AND run_id=?", (self.resource, run_id)
            ).rowcount:
                raise TaskConflict("No matching recovery hold")

    def _execute(self, uid):
        try:
            plan = self.lab.archive.open(uid, allow_partial=True).plan
            if self.resource == "sim":
                from .demo import prepare_simulation  # pylint: disable=import-outside-toplevel

                if prepare_simulation(plan.request).plan_id != plan.plan_id:
                    raise TaskConflict("Simulation plan mismatch")
            elif plan.plan_id not in self._allowed:
                raise TaskConflict("Plan not approved by this worker")
        except Exception as exc:  # pylint: disable=broad-exception-caught
            self.lab.archive.finish(uid, "failed", error=str(exc))
            return
        Job(self.lab, plan).run(uid)

    def _drain(self, stop=None):
        count = 0
        while stop is None or not stop.is_set():
            with lane_for(self.lab.backend).execution:
                uid = self.queue.take(self.resource)
                if uid is None:
                    break
                self._execute(uid)
                count += 1
        return count

    def drain(self):
        """Run until empty or on hold. A crashed worker's active run is never retried."""
        with exclusive(self.lab.archive.path.parent, "worker:" + self.resource):
            self._recover()
            return self._drain()

    def serve(self, stop, *, interval=0.25):
        """Wait for supervised work. Setting the Event stops after the current run."""
        if interval <= 0:
            raise ValueError("Expected positive polling interval")
        with exclusive(self.lab.archive.path.parent, "worker:" + self.resource):
            self._recover()
            while not stop.is_set():
                self._drain(stop)
                stop.wait(interval)
