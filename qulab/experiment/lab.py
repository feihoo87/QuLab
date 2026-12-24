"""Prepare immutable plans and submit them to a shared resource scheduler."""

from __future__ import annotations

from ._runner import Job, RunHandle, lane_for
from .model import ExecutionPlan, canonical, is_integer, plain

__all__ = ["Lab", "RunHandle"]


class Lab:
    """Only run and submit may initiate a measurement."""

    def __init__(self, config, backend, archive, *, queue_capacity=64):
        self.config = config
        self.backend = backend
        self.archive = archive
        if not is_integer(queue_capacity) or queue_capacity < 1:
            raise ValueError("queue_capacity must be positive")
        self.queue_capacity = queue_capacity
        self._lane = lane_for(backend)

    def prepare(self, experiment, *, snapshot=None):
        """Resolve either a declarative experiment or a versioned request."""
        request = {}
        if hasattr(experiment, "expand"):
            # Detach mutable fields of a frozen request and validate the exact wire data.
            model = type(experiment).model_validate_json(experiment.model_dump_json())
            request = model.model_dump(mode="json")
            experiment = model.expand()
        self.backend.check(experiment)
        return ExecutionPlan(
            experiment, snapshot or self.config.snapshot(), self.backend.target, request
        )

    def check_plan(self, plan):
        """Verify a plan before admission and again after gaining execution rights."""
        plan.verify()
        head = self.config.snapshot()
        if (
            plan.target != self.backend.target
            or head.revision != plan.snapshot.revision
            or head.source != plan.snapshot.source
            or head.schema != plan.snapshot.schema
            or canonical(plain(head.data)) != canonical(plain(plan.snapshot.data))
        ):
            raise ValueError("CONFIG_OR_TARGET_CONFLICT")
        self.backend.check(plan.experiment)

    def submit(  # pylint: disable=too-many-arguments
        self,
        plan,
        *,
        workflow_id=None,
        key=None,
        retries=0,
        include=None,
        machine=None,
        sample=None,
    ):
        """Claim a checked plan. Repeating a workflow key only inspects its original run."""
        if not isinstance(plan, ExecutionPlan):
            raise TypeError("submit requires a prepared plan")
        if not is_integer(retries) or retries < 0:
            raise ValueError("retries must be a nonnegative integer")
        if workflow_id is not None:
            requested = plan.request.get("key")
            if key is None:
                key = requested
            if (
                not isinstance(workflow_id, str)
                or not workflow_id.strip()
                or not isinstance(key, str)
                or not key.strip()
            ):
                raise ValueError("Invalid workflow key")
            if requested is not None and requested != key:
                raise ValueError("Workflow key differs from request")
            if include is not None:
                raise ValueError("Workflow filters must be part of the request")
        elif key is not None:
            raise ValueError("A key requires workflow_id")
        self.check_plan(plan)
        return self._lane.submit(
            Job(self, plan, retries, include), workflow_id, key, machine=machine, sample=sample
        )

    def run(self, experiment, **options):
        """Execute a fresh run synchronously and return its recorded outcome."""
        plan = experiment if isinstance(experiment, ExecutionPlan) else self.prepare(experiment)
        return self.submit(plan, **options).wait()

    def resume(self, workflow_id, workflow, *args):
        """Replay a deterministic generator. Return the next plan or its final answer."""
        snapshot = self.config.snapshot()
        history = self.archive.history(workflow_id)
        cursor = workflow(snapshot, *args)
        seen = set()
        reply = None
        try:
            while True:
                try:
                    request = cursor.send(reply)
                except StopIteration as end:
                    if len(seen) != len(history):
                        raise ValueError("HISTORY_DIVERGED: workflow ended early") from end
                    return end.value
                if request.key in seen:
                    raise ValueError(f"DUPLICATE_KEY: {request.key}")
                plan = self.prepare(request, snapshot=snapshot)
                if len(seen) == len(history):
                    return plan
                prior = history[len(seen)]
                if request.key != prior["request_key"] or plan.plan_id != prior["plan_id"]:
                    raise ValueError(f"HISTORY_DIVERGED: {request.key}")
                seen.add(request.key)
                reply = self.archive.open(prior["id"])
        finally:
            cursor.close()
