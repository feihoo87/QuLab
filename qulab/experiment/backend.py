"""Point execution boundary, device batches and pure Python simulation."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping, NamedTuple, Protocol

import numpy as np

from qlispc.commands import READ

from qulab.device import ExecutionUnknown, InvalidBatch

from ._waveforms import ScanOutputs
from .model import PreparedStep, canonical, frozen, plain, readonly


class AttemptKey(NamedTuple):
    """A single execution, stable across retransmissions."""

    run_id: str
    step_id: int
    attempt: int


class Rejected(Exception):
    """Backend guarantees no trigger occurred. Only this failure is retryable."""


@dataclass(frozen=True)
class Field:
    """Values with explicit validity and optional contribution counts."""

    values: np.ndarray
    valid: np.ndarray | bool = True
    n_valid: np.ndarray | int | None = None

    def __post_init__(self):
        values = readonly(self.values)
        mask = np.asarray(self.valid)
        if mask.dtype.kind != "b" or values.dtype.kind not in "biufc":
            raise TypeError("Numeric values and boolean validity required")
        valid = np.broadcast_to(mask, values.shape)
        if not np.isfinite(values).all(where=valid):
            raise ValueError("Nonfinite valid sample")
        if self.n_valid is not None:
            counts = np.broadcast_to(self.n_valid, values.shape)
            if (
                counts.dtype.kind not in "iu"
                or (counts < 0).any()
                or ((counts == 0) & valid).any()
            ):
                raise ValueError("Invalid contribution count")
            object.__setattr__(self, "n_valid", readonly(counts))
        object.__setattr__(self, "values", values)
        object.__setattr__(self, "valid", readonly(valid))


@dataclass(frozen=True)
class StepResult:
    """One attempt, after collection. Evidence is never inferred from plan values."""

    key: AttemptKey
    fields: Mapping[str, Field]
    evidence: Mapping = field(default_factory=dict)

    def __post_init__(self):
        evidence = plain(self.evidence)
        canonical(evidence)
        object.__setattr__(self, "fields", MappingProxyType(dict(self.fields)))
        object.__setattr__(self, "evidence", frozen(evidence))

    def validate(self, exp):
        """Check all fields before any of them become visible."""
        if self.fields.keys() != exp.outputs.keys():
            raise ValueError("Result fields do not match requested outputs")
        sizes = {a.name: len(a) for a in exp.coords}
        sizes["shot"] = exp.shots
        for name, output in exp.outputs.items():
            value = self.fields[name]
            expected = tuple(sizes[d] for d in output.point_dims)
            if value.values.shape != expected:
                raise ValueError(f"{name}: expected {expected}, got {value.values.shape}")
            if output.collect in ("mean", "sum") and value.n_valid is None:
                raise ValueError(f"{name}: missing contribution count")
            if value.n_valid is not None and (value.n_valid > exp.shots).any():
                raise ValueError(f"{name}: more contributions than shots")


class Backend(Protocol):
    """Target includes program and analysis version; prepare is side-effect free."""

    target: str

    def check(self, exp) -> None:
        """Reject unsupported experiments before submission."""

    def execute(self, step: PreparedStep, *, key: AttemptKey) -> StepResult:
        """Execute once. Ambiguous errors must never result in an automatic retry."""


def _collect(source, mode, shots):
    if mode == "value":
        return source
    if not source.values.ndim or source.values.shape[0] != shots:
        raise ValueError("Expected a leading shot dimension")
    if mode == "record":
        return source
    counts = source.valid.sum(axis=0, dtype=np.uint64)
    values = source.values.sum(axis=0, where=source.valid)
    if mode == "mean":
        values = values / np.maximum(counts, 1)
    return Field(values, counts > 0, counts)


def _fields(exp, raw, reduced=()):
    sources = {}
    fields = {}
    for name, output in exp.outputs.items():
        if output.source in reduced:
            count = np.uint64(exp.shots)
            value = raw[output.source]
            if output.collect == "mean":
                value = value / count
            fields[name] = Field(value, True, count)
            continue
        if output.source not in sources:
            value = raw[output.source]
            sources[output.source] = value if isinstance(value, Field) else Field(value)
        fields[name] = _collect(sources[output.source], output.collect, exp.shots)
    return fields


class Simulator:
    """Resolve versioned names in a local mapping of pure step functions."""

    def __init__(self, programs, *, version):
        if not isinstance(version, str) or not version:
            raise ValueError("A simulator version is required")
        self.target = f"simulation/{version}"
        self.programs = MappingProxyType(dict(programs))

    def check(self, exp):
        """Never look up arbitrary code by import path."""
        if exp.program not in self.programs:
            raise ValueError(f"Unsupported program {exp.program}")

    def execute(self, step, *, key):
        """Collect multiple outputs from a single simulated acquisition."""
        exp = step.experiment
        raw = self.programs[exp.program](step)
        return StepResult(key, _fields(exp, raw), {"simulation": True, "program": exp.program})


class DeviceBackend:
    """Execute one concrete qlispc batch per point on a local or remote manager.

    programs maps versioned program names to pure builders accepting PreparedStep.
    decode(step, readings) may adapt device-specific values to arrays or Fields.
    reduce_shots requests sums at the device for dense, fully valid sources whose
    only consumers are mean and total. A raw consumer always takes precedence.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self, devices, programs, *, version, decode=None, reduce_shots=False
    ):
        if not isinstance(version, str) or not version.strip():
            raise ValueError("A driver/program version is required")
        if decode is not None and reduce_shots:
            raise ValueError("A custom decoder requires unmodified raw data")
        if not devices.name:
            raise ValueError("Establish the device session before constructing a backend")
        self.devices = devices
        self.reduce_shots = reduce_shots
        self.target = f"device/{devices.name}/{version}" + ("/sum" if reduce_shots else "")
        self.programs = MappingProxyType(dict(programs))
        self.decode = decode
        self._outputs = None

    @property
    def resource_id(self):
        """All clients of a single open manager share one local scheduler lane."""
        return self.devices.resource_id

    def reserve(self, run_id):
        """Claim the complete sequence including all retries and final publication."""
        return self.devices.reserve(run_id)

    @contextmanager
    def scan_scope(self):
        """Bound waveform state to one scan, inside the manager reservation."""
        outputs = ScanOutputs(self.devices)
        self._outputs = outputs
        try:
            yield
        finally:
            self._outputs = None
            try:
                outputs.clear()
            except Exception as exc:
                raise ExecutionUnknown(f"Waveform cleanup unconfirmed: {exc}") from exc

    def check(self, exp):
        """Look up a registered builder without invoking it or contacting hardware."""
        if not callable(self.programs.get(exp.program)):
            raise ValueError(f"Unsupported device program {exp.program}")

    def _dispatch(self, commands, uid, reduced):
        point = self._outputs.point(commands) if self._outputs else nullcontext((commands, []))
        try:
            with point as (batch, zeroed):
                reply = self.devices.execute(batch, request_id=uid, sum_shots=reduced)
                if reply.request_id != uid:
                    raise ExecutionUnknown("Unconfirmed attempt identity")
        except InvalidBatch as exc:
            raise Rejected(str(exc)) from exc
        return reply, zeroed

    def execute(self, step, *, key):
        """Forward attempt identity. A driver error or lost reply cannot be retried."""
        exp = step.experiment
        commands = tuple(self.programs[exp.program](step))
        if self.decode is None:
            reads = {cmd.address for cmd in commands if isinstance(cmd, READ)}
            if any(out.source not in reads for out in exp.outputs.values()):
                raise Rejected("Missing READ for a requested output")
        reduced = {}
        if self.reduce_shots:
            raw = {o.source for o in exp.outputs.values() if o.collect not in ("mean", "sum")}
            reduced = {o.source: exp.shots for o in exp.outputs.values() if o.source not in raw}
        uid = f"{key.run_id}:{key.step_id}:{key.attempt}"
        reply, zeroed = self._dispatch(commands, uid, reduced)
        try:
            data = reply.values if self.decode is None else self.decode(step, reply.values)
            fields = _fields(exp, data, reduced)
        except Rejected as exc:
            raise ExecutionUnknown("Decoder failed after acquisition") from exc
        evidence = {
            "program": exp.program,
            "target": self.target,
            "request_id": uid,
            "commands": reply.commands,
            "elapsed_ns": reply.elapsed_ns,
            "zeroed_waveforms": zeroed,
            "skipped_writes": list(reply.skipped_writes),
            "waveform_hits": reply.waveform_hits,
            "reused_writes": reply.reused_writes,
            "summed_at_device": sorted(reduced),
        }
        return StepResult(key, fields, evidence)
