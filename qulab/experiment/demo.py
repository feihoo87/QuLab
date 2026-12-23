"""Synthetic S21 and T1 workflows. No apparatus, settings writes or network access."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import replace
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .archive import Archive
from .backend import Simulator
from .exchange import write_fixture
from .lab import Lab
from .model import Axis, Column, ConfigStore, ExecutionPlan, Experiment, canonical, mean, plain

Positive = Annotated[float, Field(gt=0)]
Name = Annotated[str, Field(min_length=1, pattern=r"^[^.\s]+$")]


class Spec(BaseModel):
    """One validation schema for Python and JSON clients."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, allow_inf_nan=False)


class Linear(Spec):
    """Inclusive linear coordinate range."""

    start: float
    stop: float
    points: int = Field(ge=2)

    def values(self):
        """Expand once during preparation."""
        return np.linspace(self.start, self.stop, self.points)


class Request(Spec):
    """A group of jointly acquired readouts."""

    key: str = Field(min_length=1)
    qubits: tuple[Name, ...] = Field(min_length=1)
    shots: int = Field(gt=0)

    @model_validator(mode="after")
    def check_targets(self):
        """Do not silently merge readouts."""
        if len(set(self.qubits)) != len(self.qubits):
            raise ValueError("duplicate readout")
        return self


class S21(Request):
    """Per-readout centers with a shared frequency offset axis."""

    kind: Literal["s21.v1"] = "s21.v1"
    centers_hz: dict[Name, Positive]
    offsets_hz: Linear
    repeats: int = Field(ge=1)

    @model_validator(mode="after")
    def check_centers(self):
        """Reject missing, extra and nonphysical frequency bindings."""
        missing = set(self.qubits) - self.centers_hz.keys()
        extra = self.centers_hz.keys() - set(self.qubits)
        if missing or extra:
            raise ValueError(f"centers_hz missing={sorted(missing)}, extra={sorted(extra)}")
        if (
            min(self.centers_hz.values()) + min(self.offsets_hz.start, self.offsets_hz.stop)
            <= 0
        ):
            raise ValueError("Nonpositive absolute frequency")
        return self

    def expand(self):
        """Bind by qubit name, independently of mapping insertion order."""
        df = self.offsets_hz.values()
        return Experiment(
            name="S21",
            program=self.kind,
            shots=self.shots,
            axes=(Axis("repeat", range(self.repeats)), Axis("df", df, "Hz")),
            coords=(Axis("readout", self.qubits),),
            bindings={
                f"{q}.Measure.frequency": Column(("df",), self.centers_hz[q] + df, "Hz")
                for q in self.qubits
            },
            outputs={"iq_avg": mean("iq", "readout")},
        )


class T1Probe(Request):
    """Synthetic ground/excited pair at a single delay."""

    kind: Literal["t1_probe.v1"] = "t1_probe.v1"
    delay_s: Positive

    def expand(self):
        """Keep preparation independent of shot count."""
        return Experiment(
            name="T1Probe",
            program=self.kind,
            shots=self.shots,
            axes=(Axis("prep", (0, 1)),),
            coords=(Axis("readout", self.qubits),),
            inputs={"delay_s": self.delay_s},
            outputs={"population": mean("p", "readout")},
        )


TEMPLATES = {"s21.v1": S21, "t1_probe.v1": T1Probe}
REQUEST = TypeAdapter(Annotated[S21 | T1Probe, Field(discriminator="kind")])
CENTERS = {"Q0": 6700e6, "Q1": 6820e6, "Q2": 6940e6}


def describe(kind):
    """Report the simulator capability and the request schema shared by Python and JSON."""
    return {
        "kind": kind,
        "qubits": list(CENTERS),
        "schema": TEMPLATES[kind].model_json_schema(),
        "outputs": (
            {"iq_avg": ["repeat", "df", "readout"]}
            if kind == "s21.v1"
            else {"population": ["prep", "readout"]}
        ),
    }


def parse_request(payload: str | bytes) -> S21 | T1Probe:
    """Parse a versioned request with structured Pydantic validation errors."""
    return REQUEST.validate_json(payload)


class FixtureSimulator(Simulator):
    """Only allow the three simulated readouts in this fixture."""

    def check(self, exp):
        super().check(exp)
        if len(exp.coords) != 1 or exp.coords[0].name != "readout":
            raise ValueError("Expected one readout dimension")
        unknown = set(exp.coords[0].values.tolist()) - CENTERS.keys()
        if unknown:
            raise ValueError(f"Unsupported readouts: {sorted(unknown)}")


def _band(step):
    dips = {"Q0": 6698.5e6, "Q1": 6823e6, "Q2": 6952e6}
    values = []
    for q in step.experiment.coords[0].values:
        freq = step.config.require(f"{q}.Measure.frequency")
        values.append(1 - 0.7 / (1 + 1j * (freq - dips[q]) / 0.45e6))
    return {"iq": np.broadcast_to(values, (step.experiment.shots, len(values)))}


def _probe(step):
    times = {"Q0": 6e-6, "Q1": 18e-6, "Q2": 35e-6}
    delay = step.experiment.inputs["delay_s"]
    values = [
        step.point.coords["prep"] * math.exp(-delay / times[q])
        for q in step.experiment.coords[0].values
    ]
    return {"p": np.broadcast_to(values, (step.experiment.shots, len(values)))}


def synthetic_lab(directory=None):
    """Build the fixture. Without a directory only prepare and preview are available."""
    config = ConfigStore({q: {"Measure": {"frequency": f}} for q, f in CENTERS.items()})
    backend = FixtureSimulator({"s21.v1": _band, "t1_probe.v1": _probe}, version="fixture-v1")
    return Lab(config, backend, Archive(directory) if directory is not None else None)


def prepare_simulation(data):
    """Bound user-supplied dimensions before expanding a supported CLI fixture."""
    request = parse_request(json.dumps(plain(data), allow_nan=False))
    if not request.key.strip():
        raise ValueError("request.key must include a non-whitespace character")
    if not set(request.qubits) <= CENTERS.keys():
        raise ValueError("Unsupported simulator readouts")
    repeats = getattr(request, "repeats", 1)
    points = getattr(getattr(request, "offsets_hz", None), "points", 2)
    if points * repeats > 100000 or request.shots > 1048576:
        raise ValueError("CLI simulation exceeds 100000 points or 1048576 shots")
    return synthetic_lab().prepare(request)


def interior_dips(run):
    """Demonstration only. Omit minima at the scan boundary."""
    selected = {}
    view = run.data["iq_avg"]
    if not view.valid.all():
        raise ValueError("Incomplete S21")
    for q in view.coords["readout"].tolist():
        values = view.sel(readout=q).values.mean(axis=0)
        i = int(np.argmin(np.abs(values)))
        if 0 < i < len(values) - 1:
            freqs = run.plan.experiment.bindings[f"{q}.Measure.frequency"]
            selected[q] = float(freqs.values[i])
    return selected


def locate(snapshot, qubits):
    """Refine only readouts with a coarse minimum inside the band."""
    coarse = yield S21(
        key="coarse",
        qubits=qubits,
        repeats=3,
        shots=1024,
        centers_hz={q: snapshot.require(f"{q}.Measure.frequency") for q in qubits},
        offsets_hz=Linear(start=-10e6, stop=10e6, points=41),
    )
    centers = interior_dips(coarse)
    if not centers:
        return {"centers_hz": {}, "excluded": qubits}
    fine = yield S21(
        key="fine",
        qubits=tuple(centers),
        centers_hz=centers,
        repeats=1,
        shots=1024,
        offsets_hz=Linear(start=-0.5e6, stop=0.5e6, points=21),
    )
    found = interior_dips(fine)
    return {"centers_hz": found, "excluded": tuple(q for q in qubits if q not in found)}


def pilot(snapshot, qubits):
    """Demonstrate a deterministic adaptive policy on synthetic data."""
    del snapshot
    active = qubits
    for us in (4, 8, 16, 32, 64):
        if not active:
            break
        run = yield T1Probe(key=f"probe/{us}us", qubits=active, delay_s=us * 1e-6, shots=1024)
        view = run.data["population"]
        if not view.valid.all():
            raise ValueError("Incomplete T1")
        contrast = view.values[1] - view.values[0]
        active = tuple(q for q, delta in zip(active, contrast) if delta > 0.2)
    return {"unresolved": active}


def export_fixture(run, directory):
    """Validate the exact request expansion before using the demo-only 0.1 writer."""
    request = parse_request(canonical(plain(run.plan.request)))
    derived = replace(run.plan, experiment=request.expand())
    if derived.plan_id != run.plan.plan_id:
        raise ValueError("Plan differs from fixture request")
    return write_fixture(run, directory)


def main():
    """Run the offline example, or replay the specified workflow without new execution."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, nargs="?")
    exclusive = parser.add_mutually_exclusive_group()
    exclusive.add_argument("--describe", choices=tuple(TEMPLATES))
    exclusive.add_argument("--preview", type=Path, help="Validate and expand a JSON request")
    parser.add_argument("--workflow", choices=("locate", "pilot"), default="locate")
    exclusive.add_argument("--resume", metavar="WORKFLOW_ID")
    exclusive.add_argument("--export", action="store_true", help="Export each new run as 0.1")
    args = parser.parse_args()
    if args.describe:
        print(json.dumps(describe(args.describe), indent=2))
        return
    if args.directory is None:
        parser.error("directory is required for execution or replay")
    lab = synthetic_lab(args.directory)
    if args.preview:
        plan = lab.prepare(parse_request(args.preview.read_bytes()))
        print(json.dumps({"plan_id": plan.plan_id, "plan": plan.describe()}, indent=2))
        return
    workflow_id = args.resume or uuid4().hex
    print("workflow", workflow_id)
    workflow = locate if args.workflow == "locate" else pilot
    while True:
        item = lab.resume(workflow_id, workflow, tuple(CENTERS))
        if not isinstance(item, ExecutionPlan):
            print(item)
            break
        print(item.request["key"], item.experiment.size, "points", item.plan_id)
        if args.resume:
            break
        run = lab.run(item, workflow_id=workflow_id)
        print(run.id, run.execution_status, run.archive_status)
        if args.export:
            print("export", export_fixture(run, args.directory / "exports" / run.id))


if __name__ == "__main__":
    main()
