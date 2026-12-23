"""Noninteractive task operations. Only the built-in simulator can be launched here."""

from __future__ import annotations

# pylint: disable=import-outside-toplevel

import os
import subprocess
import sys
from pathlib import Path
from typing import Literal

from pydantic import Field

from ._schema import Operation, Root, Run, Text


class Submit(Root):
    """Submit a previewed simulation or an exact worker-published plan."""

    resource: Text = Field("sim", description="sim or resource from tasks.plans")
    workflow_id: Text = Field(pattern=r"\S")
    plan_id: Text = Field(description="Expected ID from sim.plan or tasks.plans")
    request: dict | None = Field(None, description="Only for sim. Same request as sim.plan")
    key: Text | None = Field(None, description="Idempotency key. Defaults to request.key")
    machine: Text | None = None
    sample: Text | None = None
    defer: bool = Field(False, description="Do not start a new simulator worker")


class Scope(Root):
    """Optional resource filter."""

    resource: Text | None = None


class Search(Scope):
    """List tasks including queued, canceling and terminal runs."""

    workflow_id: Text | None = None
    key: Text | None = None
    state: (
        Literal[
            "queued",
            "running",
            "cancel_requested",
            "completed",
            "canceled",
            "failed",
            "unknown",
            "archive_failed",
        ]
        | None
    ) = None
    limit: int = Field(20, ge=1, le=100)
    offset: int = Field(0, ge=0)


class Wait(Run):
    """Time-limited observation. Check task.terminal when the call returns."""

    timeout: int = Field(30, ge=0, le=3600, description="Maximum waiting time in seconds")


def _queue(args, *, write=False, create=False):
    from qulab.experiment import Archive, TaskQueue

    path = Path(args.root).expanduser().resolve()
    if not create and not (path / "storage.db").is_file():
        raise FileNotFoundError(path / "storage.db")
    return TaskQueue(Archive(path, read_only=not write))


def _launch(queue):
    # Never attach a child's output handles to the agent's JSON pipe.
    options = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    child = subprocess.Popen(  # pylint: disable=consider-using-with
        [sys.executable, "-m", "qulab.experiment._sim_worker", str(queue.archive.path.parent)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **options,
    )
    return child.pid


def _submit(args):
    """Enqueue once by workflow and key. Returns a task with a durable run_id."""
    from qulab.experiment import TaskConflict
    from qulab.experiment.demo import prepare_simulation

    if args.resource == "sim":
        if args.request is None:
            raise ValueError("Provide the request previewed by sim.plan")
        plan = prepare_simulation(args.request)
        if plan.plan_id != args.plan_id:
            raise TaskConflict("Preview the changed simulation plan again")
    else:
        if args.request is not None or args.defer:
            raise ValueError(
                "Named workers accept only published plans, without request or defer"
            )
        plan = _queue(args).published(args.resource, args.plan_id)
    queue = _queue(args, write=True, create=args.resource == "sim")
    task, created = queue.submit(
        args.resource,
        plan,
        workflow_id=args.workflow_id,
        key=args.key,
        machine=args.machine,
        sample=args.sample,
    )
    if created and args.resource == "sim" and not args.defer:
        queue.wake_simulator(_launch)
    return {"task": task, "created": created}


def _start(args):
    """Start a finite offline simulator worker, including for deferred submissions."""
    queue = _queue(args, write=True)
    return {"pid": queue.wake_simulator(_launch, force=True)}


def _list(args):
    """Page through submissions, newest first. FIFO position starts at one."""
    rows = _queue(args).list(
        resource=args.resource,
        state=args.state,
        workflow_id=args.workflow_id,
        key=args.key,
        limit=args.limit + 1,
        offset=args.offset,
    )
    return {
        "items": rows[: args.limit],
        "next_offset": args.offset + args.limit if len(rows) > args.limit else None,
    }


def _show(args):
    """Read task status, worker, cancellation, progress and outcome without sample I/O."""
    return {"task": _queue(args).get(args.run_id)}


def _wait(args):
    """Wait until terminal or timeout. Never cancel or resubmit."""
    return {"task": _queue(args).wait(args.run_id, args.timeout)}


def _cancel(args):
    """Cancel if queued, or stop at the next safe boundary. Terminal calls are idempotent."""
    return {"task": _queue(args, write=True).cancel(args.run_id)}


def _resources(args):
    """Inspect archive-local resource ownership, queue depths and recovery holds."""
    return {"resources": _queue(args).resources()}


def _plans(args):
    """List approved plan IDs and names. No device access or configuration dump."""
    return {"plans": _queue(args).plans(args.resource)}


TASKS = {
    "tasks.plans": Operation(Scope, _plans, "read", ("plans",)),
    "tasks.submit": Operation(Submit, _submit, "enqueue", ("task", "created")),
    "tasks.list": Operation(Search, _list, "read", ("items", "next_offset")),
    "tasks.show": Operation(Run, _show, "read", ("task",)),
    "tasks.wait": Operation(Wait, _wait, "read", ("task",)),
    "tasks.cancel": Operation(Run, _cancel, "cancel", ("task",)),
    "tasks.resources": Operation(Root, _resources, "read", ("resources",)),
    "tasks.start": Operation(Root, _start, "start_simulator", ("pid",)),
}
