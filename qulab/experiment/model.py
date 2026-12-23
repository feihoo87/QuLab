"""Immutable experiment descriptions and named grid binding. No execution or I/O."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from math import prod
from threading import RLock
from types import MappingProxyType

import numpy as np


def canonical(data):
    """Canonical JSON for finite configuration values and versioned descriptions."""
    return json.dumps(data, allow_nan=False, sort_keys=True, separators=(",", ":"))


def identity(data):
    """Stable identity independent of dictionary insertion order."""
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def plain(value):
    """Detach JSON-like data, rejecting lossy key conversion."""
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) or not key for key in value):
            raise ValueError("Expected nonempty string keys")
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, np.generic):
        return value.item()
    return value


def frozen(value):
    """Recursively freeze validated JSON data."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: frozen(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(frozen(v) for v in value)
    return value


def readonly(values):
    """Take ownership via immutable bytes, including for array views."""
    arr = np.asarray(list(values) if isinstance(values, range) else values)
    if arr.dtype.kind not in "biufcU":
        raise TypeError(f"Unsupported array dtype {arr.dtype}")
    return np.frombuffer(arr.tobytes(), dtype=arr.dtype).reshape(arr.shape)


def is_integer(value):
    """JSON integer, excluding booleans."""
    return isinstance(value, int) and not isinstance(value, bool)


def _name(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Names must be nonempty strings")
    return name


DELETE = object()


@dataclass(frozen=True)
class ConfigSnapshot:
    """Immutable nested JSON tree with explicit dot-path overrides."""

    data: Mapping
    revision: int = 0

    def __post_init__(self):
        if not is_integer(self.revision) or self.revision < 0:
            raise ValueError("Invalid config revision")
        tree = plain(self.data)
        if not isinstance(tree, dict):
            raise TypeError("Configuration must be a mapping")
        canonical(tree)
        object.__setattr__(self, "data", frozen(tree))

    def require(self, path):
        """Read an existing path, including a legitimate null value."""
        node = self.data
        for part in path.split("."):
            if not isinstance(node, Mapping) or part not in node:
                raise KeyError(path)
            node = node[part]
        return node

    def query(self, path, default=None):
        """Read a path or return a caller-provided default."""
        try:
            return self.require(path)
        except KeyError:
            return default

    def overlay(self, patch):
        """Replace whole leaves, copying only changed paths for each point."""
        if not patch:
            return self

        def apply(node, keys, value):
            if not isinstance(node, Mapping):
                raise ValueError(f"Cannot descend into a scalar at {path}")
            branch = dict(node)
            head, *tail = keys
            if tail:
                branch[head] = apply(branch.get(head, {}), tail, value)
            elif value is DELETE:
                del branch[head]
            else:
                value = plain(value)
                canonical(value)
                branch[head] = frozen(value)
            return MappingProxyType(branch)

        data = self.data
        for path, value in patch.items():
            keys = _name(path).split(".")
            if "" in keys or any(".".join(keys[:i]) in patch for i in range(1, len(keys))):
                raise ValueError(f"Ambiguous patch path {path}")
            data = apply(data, keys, value)
        result = object.__new__(ConfigSnapshot)
        object.__setattr__(result, "data", data)
        object.__setattr__(result, "revision", self.revision)
        return result


class ConfigStore:
    """In-memory head with optimistic concurrency control."""

    def __init__(self, data):
        self._head = ConfigSnapshot(data)
        self._lock = RLock()

    def snapshot(self):
        """Return the current immutable head."""
        with self._lock:
            return self._head

    def commit(self, patch, *, expected_revision):
        """Publish the complete patch or reject a stale writer."""
        with self._lock:
            if self._head.revision != expected_revision:
                raise ValueError("CONFIG_CONFLICT")
            self._head = replace(self._head.overlay(patch), revision=expected_revision + 1)
            return self._head


@dataclass(frozen=True, eq=False)
class Axis:
    """A named, ordered, nonempty scan or output dimension."""

    name: str
    values: np.ndarray
    unit: str = "1"

    def __post_init__(self):
        values = readonly(self.values)
        _name(self.name)
        if values.ndim != 1 or not values.size:
            raise ValueError(f"Invalid axis {self.name}")
        if values.dtype.kind == "c" or (
            values.dtype.kind != "U" and not np.isfinite(values).all()
        ):
            raise ValueError(f"Nonfinite axis {self.name}")
        _name(self.unit)
        object.__setattr__(self, "values", values)

    def __len__(self):
        return len(self.values)


@dataclass(frozen=True, eq=False)
class Column:
    """A per-point value table, indexed by dimension name in declared order."""

    dims: tuple[str, ...]
    values: np.ndarray
    unit: str = "1"

    def __post_init__(self):
        dims = tuple(self.dims)
        values = readonly(self.values)
        if len(set(dims)) != len(dims) or values.ndim != len(dims):
            raise ValueError("Expected one unique dimension per column axis")
        if values.dtype.kind not in "biuf" or not np.isfinite(values).all():
            raise ValueError("Bindings must be finite real numbers")
        _name(self.unit)
        object.__setattr__(self, "dims", dims)
        object.__setattr__(self, "values", values)

    def at(self, indices):
        """Resolve the table at a named grid position."""
        return self.values[tuple(indices[d] for d in self.dims)].item()


@dataclass(frozen=True)
class Output:
    """One named consumer. Dims exclude the scan and optional shot axes."""

    source: str
    collect: str
    dims: tuple[str, ...] = ()
    unit: str = "1"

    def __post_init__(self):
        _name(self.source)
        _name(self.unit)
        object.__setattr__(self, "dims", tuple(self.dims))
        if self.collect not in ("record", "mean", "sum", "value"):
            raise ValueError(f"Unknown collector {self.collect}")

    @property
    def point_dims(self):
        """Axes delivered by the backend for one step."""
        return (("shot",) if self.collect == "record" else ()) + self.dims


def record(source, *dims, unit="1"):
    """Keep each shot in its original position."""
    return Output(source, "record", dims, unit)


def mean(source, *dims, unit="1"):
    """Average valid contributions across shots."""
    return Output(source, "mean", dims, unit)


def total(source, *dims, unit="1"):
    """Sum valid contributions across shots."""
    return Output(source, "sum", dims, unit)


@dataclass(frozen=True, kw_only=True)
class Experiment:  # pylint: disable=too-many-instance-attributes
    """Portable definition. The backend resolves the versioned program name."""

    name: str
    program: str
    shots: int
    outputs: Mapping[str, Output]
    axes: tuple[Axis, ...] = ()
    coords: tuple[Axis, ...] = ()
    bindings: Mapping[str, Column] = field(default_factory=dict)
    overrides: Mapping = field(default_factory=dict)
    inputs: Mapping = field(default_factory=dict)

    def __post_init__(self):
        _name(self.name)
        _name(self.program)
        if not is_integer(self.shots) or self.shots <= 0 or not self.outputs:
            raise ValueError("Positive integer shots and outputs required")
        object.__setattr__(self, "axes", tuple(self.axes))
        object.__setattr__(self, "coords", tuple(self.coords))
        for attr in ("bindings", "outputs"):
            object.__setattr__(self, attr, MappingProxyType(dict(getattr(self, attr))))
        for attr in ("overrides", "inputs"):
            data = plain(getattr(self, attr))
            if not isinstance(data, dict):
                raise TypeError(f"{attr} must be a mapping")
            canonical(data)
            object.__setattr__(self, attr, frozen(data))
        self._validate()

    def _validate(self):
        sizes = {a.name: len(a) for a in self.axes}
        inner = {a.name for a in self.coords}
        names = set(sizes) | inner
        if len(names) != len(self.axes + self.coords) or names & {"shot", "row"}:
            raise ValueError("Duplicate or reserved axis")
        for path, col in self.bindings.items():
            _name(path)
            if col.values.shape != tuple(sizes.get(d) for d in col.dims):
                raise ValueError(f"Binding {path} does not match named axes {col.dims}")
        for name, output in self.outputs.items():
            _name(name)
            dims = set(output.dims)
            if len(dims) != len(output.dims) or not dims <= inner:
                raise ValueError(f"Invalid output dimensions for {name}")

    @property
    def shape(self):
        """Grid shape. A scalar experiment still executes once."""
        return tuple(map(len, self.axes))

    @property
    def size(self):
        """Number of independent steps, including repeats."""
        return prod(self.shape)


@dataclass(frozen=True)
class Point:
    """Stable grid identity and resolved configuration changes."""

    step_id: int
    pos: tuple
    coords: Mapping
    patch: Mapping


@dataclass(frozen=True)
class PreparedStep:
    """All point inputs supplied to a versioned backend."""

    experiment: Experiment
    point: Point
    config: ConfigSnapshot


@dataclass(frozen=True)
class ExecutionPlan:
    """Frozen inputs with lazy, row-major point expansion."""

    experiment: Experiment
    snapshot: ConfigSnapshot
    target: str
    request: Mapping = field(default_factory=dict)
    baseline: ConfigSnapshot = field(init=False, repr=False)
    plan_id: str = field(init=False)

    def __post_init__(self):
        _name(self.target)
        data = plain(self.request)
        canonical(data)
        object.__setattr__(self, "request", frozen(data))
        baseline = self.snapshot.overlay(self.experiment.overrides)
        object.__setattr__(self, "baseline", baseline)
        self.preview(pos=(0,) * len(self.experiment.axes))
        object.__setattr__(self, "plan_id", identity(self.describe()))

    def describe(self):
        """Versioned, data-only input sufficient for offline point lookup."""
        exp = self.experiment

        def table(value):
            labels = {"name": value.name} if isinstance(value, Axis) else {"dims": value.dims}
            return dict(
                labels,
                values=value.values.tolist(),
                dtype=value.values.dtype.str,
                unit=value.unit,
            )

        return {
            "version": 1,
            "target": self.target,
            "request": plain(self.request),
            "config": plain(self.snapshot.data),
            "revision": self.snapshot.revision,
            "name": exp.name,
            "program": exp.program,
            "shots": exp.shots,
            "inputs": plain(exp.inputs),
            "overrides": plain(exp.overrides),
            "axes": list(map(table, exp.axes)),
            "coords": list(map(table, exp.coords)),
            "bindings": {k: table(v) for k, v in exp.bindings.items()},
            "outputs": {k: asdict(v) for k, v in exp.outputs.items()},
        }

    def verify(self):
        """Detect mutations of array metadata before a submission."""
        if self.plan_id != identity(self.describe()):
            raise ValueError("PLAN_CHANGED")

    @classmethod
    def restore(cls, data):
        """Read only data, never import program code from the archive."""
        if data["version"] != 1:
            raise ValueError("Unsupported plan version")

        def table(dtype, values, **meta):
            constructor = Axis if "name" in meta else Column
            return constructor(values=np.asarray(values, dtype=dtype), **meta)

        exp = Experiment(
            name=data["name"],
            program=data["program"],
            shots=data["shots"],
            axes=tuple(table(**v) for v in data["axes"]),
            coords=tuple(table(**v) for v in data["coords"]),
            bindings={k: table(**v) for k, v in data["bindings"].items()},
            overrides=data["overrides"],
            inputs=data["inputs"],
            outputs={k: Output(**v) for k, v in data["outputs"].items()},
        )
        return cls(
            exp,
            ConfigSnapshot(data["config"], data["revision"]),
            data["target"],
            data["request"],
        )

    def preview(self, *, pos):
        """Resolve one step without creating a run or contacting hardware."""
        exp = self.experiment
        pos = tuple(pos)
        if len(pos) != len(exp.axes) or any(
            not is_integer(i) or not 0 <= i < n for i, n in zip(pos, exp.shape)
        ):
            raise IndexError(pos)
        indices = {a.name: i for a, i in zip(exp.axes, pos)}
        coords = {a.name: a.values[i].item() for a, i in zip(exp.axes, pos)}
        patch = {k: col.at(indices) for k, col in exp.bindings.items()}
        index = int(np.ravel_multi_index(pos, exp.shape)) if pos else 0
        point = Point(index, pos, frozen(coords), frozen(patch))
        return PreparedStep(exp, point, self.baseline.overlay(patch))

    def step(self, step_id):
        """Resolve a logical point number without expanding the grid."""
        if not is_integer(step_id) or not 0 <= step_id < self.experiment.size:
            raise IndexError(step_id)
        pos = tuple(map(int, np.unravel_index(step_id, self.experiment.shape)))
        return self.preview(pos=pos)

    def __iter__(self):
        for pos in np.ndindex(self.experiment.shape):
            yield self.preview(pos=pos)
