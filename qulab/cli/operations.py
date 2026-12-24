"""Typed, non-interactive QuLab operations shared by human and machine clients."""

from __future__ import annotations

# Public commands and schema discovery must not import a hardware or plotting stack.
# pylint: disable=import-outside-toplevel

import json
import math
from pathlib import Path
from typing import Literal

from pydantic import Field

from ._schema import Inputs, Operation, Root, Run, Text
from .tasks import TASKS
from .config_ops import CONFIG


Label = str | int | float | bool


class NumericRange(Inputs):
    """Inclusive bounds on a numeric plan parameter."""

    start: int | float | None = None
    stop: int | float | None = None


class Search(Root):
    """Page through matching run metadata, newest first."""

    name: Text | None = None
    machine: Text | None = None
    sample: Text | None = None
    execution: Text | None = None
    program: Text | None = None
    target: Text | None = None
    shots: int | None = Field(None, ge=1)
    where: dict[str, Label | NumericRange | None] = Field(
        default_factory=dict,
        description="Exact values or numeric intervals on request, inputs, config or overrides",
        examples=[{"request.shots": 16, "inputs.delay_s": {"stop": 0.00001}}],
    )
    workflow: Text | None = None
    key: Text | None = Field(None, description="Request key within the workflow")
    plan_id: Text | None = None
    storage: Text | None = Field(None, description="Archive status")
    attempt: Text | None = Field(None, description="Match runs with this attempt status")
    text: Text | None = Field(
        None, description="Substring in identifiers, name, program or error"
    )
    axis: Text | None = None
    field: Text | None = None
    readout: Text | None = None
    tags: list[Text] | None = None
    since: Text | None = Field(None, description="Inclusive ISO timestamp with timezone")
    until: Text | None = Field(None, description="Exclusive ISO timestamp with timezone")
    limit: int = Field(20, ge=1, le=100)
    offset: int = Field(0, ge=0)


class Step(Run):
    """One point, including failed attempts."""

    step: int = Field(ge=0)
    config_key: Text | None = Field(None, description="Optional exact configuration path")


class Destination(Run):
    """A new output path, never overwritten."""

    out: Text


class Interval(Inputs):
    """Inclusive coordinate bounds, in acquisition order."""

    start: Label | None = None
    stop: Label | None = None


class IndexSlice(Inputs):
    """Python slice, stop excluded."""

    start: int | None = None
    stop: int | None = None
    step: int | None = None


class Selection(Run):
    """A field and optional selectors. Choose sel or isel for each dimension."""

    field: Text
    sel: dict[str, Label | list[Label] | Interval] = Field(
        default_factory=dict,
        description="Coordinate values, lists or inclusive intervals",
        examples=[{"readout": "Q0"}],
    )
    isel: dict[str, int | list[int] | IndexSlice] = Field(
        default_factory=dict,
        description="Indices, lists or Python slices by dimension",
        examples=[{"prep": {"start": 0, "stop": 2}}],
    )
    partial: bool = Field(False, description="Allow incomplete runs")


class Slice(Selection):
    """A named measurement slice. The output suffix selects CSV or NPZ."""

    out: Text = Field(description="New .npz or .csv file")


class ImportRun(Root):
    """Load a native run directory or a complete collection."""

    source: Text


class Check(Root):
    """Check metadata, and optionally all published data blocks."""

    full: bool = False


class Template(Inputs):
    """A built-in offline simulation."""

    kind: Literal["s21.v1", "t1_probe.v1"]


class Preview(Inputs):
    """Prepare a built-in simulation without opening storage."""

    request: dict = Field(
        description="See sim.describe. At most 100000 points and 1048576 shots.",
        examples=[
            {
                "kind": "t1_probe.v1",
                "key": "pilot",
                "shots": 16,
                "qubits": ["Q0", "Q1"],
                "delay_s": 1e-6,
            }
        ],
    )


class Simulation(Preview, Root):
    """Submit the exact plan and reuse a previously claimed request key."""

    workflow_id: Text = Field(pattern=r"\S")
    plan_id: Text = Field(description="Expected plan_id from sim.plan")


def _archive(args):
    from qulab.experiment import Archive

    return Archive(Path(args.root).expanduser().resolve(), read_only=True)


def _list(args):
    """Find runs by machine, sample, program or other metadata."""
    filters = args.model_dump(exclude={"limit", "offset", "root", "where"}, exclude_none=True)
    if args.where:
        filters["where"] = _selection(args.where)
    rows = _archive(args).search(limit=args.limit + 1, offset=args.offset, **filters)
    return {
        "items": rows[: args.limit],
        "next_offset": args.offset + args.limit if len(rows) > args.limit else None,
    }


def _summary(plan):
    exp = plan.experiment
    sizes = {axis.name: len(axis) for axis in exp.axes + exp.coords}
    sizes["shot"] = exp.shots
    result = {}
    for name, output in exp.outputs.items():
        dims = tuple(a.name for a in exp.axes) + output.point_dims
        result[name] = {
            "dims": dims,
            "shape": [sizes[d] for d in dims],
            "unit": output.unit,
            "collect": output.collect,
        }
    return {
        "plan_id": plan.plan_id,
        "name": exp.name,
        "program": exp.program,
        "target": plan.target,
        "shots": exp.shots,
        "points": exp.size,
        "fields": result,
    }


def _show(args):
    """Inspect status, attempt counts and field layouts without loading samples."""
    from qulab.experiment.model import plain

    run = _archive(args).open(args.run_id, allow_partial=True)
    return {"run": plain(run.info), "dataset_id": run.dataset_id, "plan": _summary(run.plan)}


def _step(args):
    """Return the attempt log and recorded evidence for one logical point."""
    from qulab.experiment.model import plain

    run = _archive(args).open(args.run_id, allow_partial=True)
    if args.step >= run.plan.experiment.size:
        raise IndexError("Step outside plan")
    rows = run.attempts(args.step)
    for row in rows:
        row["evidence"] = json.loads(row["evidence"]) if row["evidence"] else None
    config = {}
    if args.config_key is not None:
        config[args.config_key] = plain(run.config_at(args.step).require(args.config_key))
    return {"run_id": run.id, "step": args.step, "attempts": rows, "config": config}


def _selection(values):
    selections = {}
    for dim, item in values.items():
        if isinstance(item, (Interval, IndexSlice, NumericRange)):
            bounds = item.model_dump(exclude_none=True)
            if not bounds or bounds.get("step") == 0:
                raise ValueError(f"Invalid slice for {dim}")
            item = slice(item.start, item.stop, bounds.get("step"))
        selections[dim] = item
    return selections


def _field(args, *, max_elements=None):
    run = _archive(args).open(args.run_id, allow_partial=args.partial)
    return run.data.read(
        args.field,
        sel=_selection(args.sel),
        isel=_selection(args.isel),
        max_elements=max_elements,
    )


def _numbers(value):
    if isinstance(value, list):
        return [_numbers(item) for item in value]
    if isinstance(value, complex):
        return {"real": _numbers(value.real), "imag": _numbers(value.imag)}
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _preview(args):
    """Return up to 64 selected elements as JSON. For larger selections use runs.read."""
    view = _field(args, max_elements=64)
    return {
        "field": args.field,
        "shape": view.values.shape,
        "dims": view.dims,
        "dtype": view.values.dtype.str,
        "unit": view.unit,
        "coords": {k: _numbers(v.tolist()) for k, v in view.coords.items()},
        "fixed": dict(view.attrs["fixed"]),
        "values": _numbers(view.values.tolist()),
        "valid": view.valid.tolist(),
        "n_valid": view.n_valid.tolist(),
    }


def _output(args):
    path = Path(args.out).expanduser().absolute()
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    return path


def _read(args):
    """Write a selected field to a new .npz or .csv file and return its metadata."""
    path = _output(args)
    if path.suffix not in (".npz", ".csv"):
        raise ValueError("Use a .npz or .csv output path")
    view = _field(args)
    write = view.to_npz if path.suffix == ".npz" else view.to_csv
    write(path)
    return {
        "out": str(path),
        "bytes": path.stat().st_size,
        "field": args.field,
        "shape": view.values.shape,
        "dims": view.dims,
        "dtype": view.values.dtype.str,
        "unit": view.unit,
    }


def _export(args):
    """Export a run and its history to a new directory."""
    path = _output(args)
    run = _archive(args).open(args.run_id, allow_partial=True)
    run.export(path)
    return {"out": str(path), "run_id": run.id}


def _import(args):
    """Import a native bundle or collection transactionally into local storage."""
    from qulab.experiment import Archive

    source = Path(args.source).expanduser().resolve()
    if not source.is_dir():
        raise FileNotFoundError(source)
    collection = (source / "index.json").is_file()
    if not collection and not (source / "manifest.json").is_file():
        raise ValueError("Expected a QuLab run or collection directory")
    archive = Archive(Path(args.root).expanduser().resolve())
    ids = archive.import_runs(source) if collection else [archive.import_run(source).id]
    return {"run_ids": ids}


def _check(args):
    """Verify a local storage database without modifying it."""
    from qulab.storage import verify_storage

    report = verify_storage(Path(args.root).expanduser().resolve(), full=args.full)
    return {"healthy": not report["errors"], "report": report}


class DeviceConfig(Inputs):
    """A local TOML file for a trusted device service."""

    config: Text


def _virtual(_args):
    """Describe the installed virtual chassis provider without opening hardware."""
    from qurpc.loader import plugin

    return {"manager": plugin("chassis", "virtual")("virtual", {}, Path.cwd()).describe()}


def _device_check(args):
    """Validate configuration offline without binding a port or touching hardware."""
    from qurpc.service import check

    return check(args.config)


def _device_status(args):
    """Read the live manager identity, reservation and recovery state."""
    from qurpc.service import query

    return query(args.config)


def _device_inspect(args):
    """Inspect live topology, commands and incremental write permissions."""
    from qurpc.service import query

    return {"manager": query(args.config, detail=True)}


def _describe(args):
    """Get the JSON request schema of a built-in simulation."""
    from qulab.experiment.demo import describe

    return describe(args.kind)


def _prepare(args):
    from qulab.experiment.demo import prepare_simulation

    return prepare_simulation(args.request)


def _plan(args):
    """Validate a simulation request and return its identity and output layouts."""
    return _summary(_prepare(args))


class Conflict(RuntimeError):
    """A submitted identity or archived state does not allow this operation."""


def _simulate(args):
    """Run a built-in simulation locally, keyed by workflow_id and request.key."""
    from qulab.experiment import TaskQueue, TaskWorker
    from qulab.experiment.demo import synthetic_lab

    plan = _prepare(args)
    if plan.plan_id != args.plan_id:
        raise Conflict("Plan ID changed. Preview the request again.")
    lab = synthetic_lab(Path(args.root).expanduser().resolve())
    queue = TaskQueue(lab.archive)
    task, created = queue.submit("sim", plan, workflow_id=args.workflow_id)
    if created:
        TaskWorker(lab, "sim").drain()
        task = queue.get(task["run_id"])
    return {key: task[key] for key in ("run_id", "plan_id", "execution", "storage")}


OPERATIONS = {
    **TASKS,
    **CONFIG,
    "runs.list": Operation(Search, _list, "read", ("items", "next_offset")),
    "runs.show": Operation(Run, _show, "read", ("run", "dataset_id", "plan")),
    "runs.step": Operation(Step, _step, "read", ("run_id", "step", "attempts", "config")),
    "runs.preview": Operation(
        Selection,
        _preview,
        "read",
        (
            "field",
            "shape",
            "dims",
            "dtype",
            "unit",
            "coords",
            "fixed",
            "values",
            "valid",
            "n_valid",
        ),
    ),
    "runs.read": Operation(
        Slice, _read, "create_file", ("out", "bytes", "field", "shape", "dims", "dtype", "unit")
    ),
    "runs.import": Operation(ImportRun, _import, "write_archive", ("run_ids",)),
    "runs.export": Operation(Destination, _export, "create_directory", ("out", "run_id")),
    "device.check": Operation(
        DeviceConfig,
        _device_check,
        "read",
        ("name", "devices", "actions", "host", "port", "tls", "topology"),
    ),
    "device.status": Operation(
        DeviceConfig,
        _device_status,
        "read",
        ("name", "resource_id", "devices", "run_id", "recovery_required"),
    ),
    "device.inspect": Operation(DeviceConfig, _device_inspect, "read", ("manager",)),
    "device.virtual": Operation(Inputs, _virtual, "none", ("manager",)),
    "storage.check": Operation(Check, _check, "read", ("healthy", "report")),
    "sim.describe": Operation(
        Template, _describe, "none", ("kind", "qubits", "schema", "outputs")
    ),
    "sim.plan": Operation(
        Preview,
        _plan,
        "none",
        ("plan_id", "name", "program", "target", "shots", "points", "fields"),
    ),
    "sim.run": Operation(
        Simulation, _simulate, "write_archive", ("run_id", "plan_id", "execution", "storage")
    ),
}
