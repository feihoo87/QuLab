"""Named, orthogonal selections on point-indexed result fields."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from itertools import groupby
from math import prod
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING

import numpy as np

from .backend import AttemptKey, StepResult
from .codec import decode
from .model import canonical, frozen, is_integer, plain, readonly

if TYPE_CHECKING:
    from .archive import Run


def _position(axis, index, label):
    if label:
        found = np.flatnonzero(axis == index)
        if len(found) != 1:
            raise KeyError(f"Expected one match for {index!r}, found {len(found)}")
        return int(found[0])
    if isinstance(index, (bool, np.bool_)) or not isinstance(index, (int, np.integer)):
        raise TypeError("Use integers for positional indexing")
    if not -len(axis) <= int(index) < len(axis):
        raise IndexError(index)
    return int(index) % len(axis)


def _indices(axis, key, label):
    if isinstance(key, slice):
        if label:
            if key.step is not None:
                raise ValueError("Coordinate intervals are inclusive without a stride")
            keep = np.ones(len(axis), bool)
            if key.start is not None:
                keep &= axis >= key.start
            if key.stop is not None:
                keep &= axis <= key.stop
            return np.flatnonzero(keep)
        return range(*key.indices(len(axis)))
    if isinstance(key, (list, tuple, np.ndarray, range)):
        return np.array([_position(axis, k, label) for k in key], dtype=np.intp)
    return _position(axis, key, label)


def _selection(coords, isel, sel):
    extra = (isel.keys() | sel.keys()) - coords.keys()
    if extra:
        raise KeyError(extra)
    if isel.keys() & sel.keys():
        raise ValueError("Choose either label or position for each dimension")
    indices = []
    selected = {}
    for dim, axis in coords.items():
        key = sel[dim] if dim in sel else isel.get(dim, slice(None))
        index = _indices(axis, key, dim in sel)
        indices.append(index)
        if not isinstance(index, int):
            selected[dim] = axis[key] if isinstance(index, range) else readonly(axis[index])
    return indices, selected


def _take(values, indices):
    for dim, key in reversed(list(enumerate(indices))):
        if isinstance(key, range) and key == range(values.shape[dim]):
            continue
        values = np.take(values, key, axis=dim)
    return values


def _attributes(attrs, coordinates, indices):
    fixed = dict(attrs.get("fixed", {}))
    for (name, axis), i in zip(coordinates.items(), indices):
        if isinstance(i, int):
            fixed[name] = axis[i].item()
    return {**attrs, "fixed": fixed}


def _view(coords, unit, values, counts, attrs):
    for array in (values, counts):
        array.setflags(write=False)
        array.harden_mask()
    return FieldView(
        tuple(coords), MappingProxyType(coords), unit, values, counts, frozen(attrs)
    )


@dataclass(frozen=True)
class FieldView:
    """A selected array, its named coordinates, units, masks and actual counts."""

    dims: tuple
    coords: dict
    unit: str
    values: np.ma.MaskedArray
    n_valid: np.ma.MaskedArray
    attrs: dict = field(default_factory=dict)

    @property
    def valid(self):
        """Element-wise validity."""
        return ~np.ma.getmaskarray(self.values)

    def _slice(self, isel, sel):
        indices, coords = _selection(self.coords, isel, sel)

        def subset(arr):
            return np.ma.array(
                _take(arr.data, indices), mask=_take(np.ma.getmaskarray(arr), indices)
            )

        return _view(
            coords,
            self.unit,
            subset(self.values),
            subset(self.n_valid),
            _attributes(self.attrs, self.coords, indices),
        )

    def isel(self, **indexers):
        """Select by position, slice or an ordered list on each named dimension."""
        return self._slice(indexers, {})

    def sel(self, **labels):
        """Exact unique labels, lists, or inclusive value intervals in acquisition order."""
        return self._slice({}, labels)

    def to_csv(self, path):
        """Write one row per selected element with masks, counts and split complex values."""
        is_complex = np.iscomplexobj(self.values)
        with Path(path).open("x", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            columns = ["real", "imag"] if is_complex else ["value"]
            fixed = self.attrs.get("fixed", {})
            writer.writerow(
                [
                    *("coord." + d for d in (*self.dims, *fixed)),
                    *columns,
                    "unit",
                    "valid",
                    "n_valid",
                    "run_id",
                    "field",
                ]
            )
            for pos in np.ndindex(self.values.shape):
                labels = [self.coords[d][i].item() for d, i in zip(self.dims, pos)]
                valid = not np.ma.is_masked(self.values[pos])
                value = self.values.data[pos].item()
                row = [value.real, value.imag] if is_complex else [value]
                count = self.n_valid[pos]
                writer.writerow(
                    [
                        *labels,
                        *fixed.values(),
                        *(row if valid else [""] * len(row)),
                        self.unit,
                        int(valid),
                        "" if np.ma.is_masked(count) else int(count),
                        self.attrs.get("run_id", ""),
                        self.attrs.get("field", ""),
                    ]
                )
        return Path(path)

    def to_npz(self, path):
        """Write a standalone analysis slice without Python object arrays."""
        arrays = {f"coord_{i}": self.coords[d] for i, d in enumerate(self.dims)}
        with Path(path).open("xb") as stream:
            np.savez_compressed(
                stream,
                descriptor=canonical([1, self.dims, self.unit, plain(self.attrs)]),
                values=self.values.data,
                valid=self.valid,
                counts=self.n_valid.data,
                known=~np.ma.getmaskarray(self.n_valid),
                **arrays,
            )
        return Path(path)

    @staticmethod
    def from_npz(path):
        """Restore a slice for analysis without creating a fictitious Run."""
        with np.load(path, allow_pickle=False) as data:
            version, dims, unit, attrs = json.loads(str(data["descriptor"]))
            coords = {d: readonly(data[f"coord_{i}"]) for i, d in enumerate(dims)}
            values, valid, counts, known = (
                data[k] for k in ("values", "valid", "counts", "known")
            )
        shape = tuple(map(len, coords.values()))
        if (
            version != 1
            or not isinstance(attrs, dict)
            or list(coords) != dims
            or any(a.ndim != 1 for a in coords.values())
            or any(a.shape != shape for a in (values, valid, counts, known))
        ):
            raise ValueError("Invalid slice dimensions")
        if (
            values.dtype.kind not in "biufc"
            or counts.dtype.kind != "u"
            or known.dtype.kind != "b"
            or valid.dtype.kind != "b"
        ):
            raise ValueError("Invalid analysis slice")
        return _view(
            coords,
            unit,
            np.ma.array(values, mask=~valid),
            np.ma.array(counts, mask=~known),
            attrs,
        )


def _batches(shape, outer):
    dims = tuple(len(index) for index in outer if not isinstance(index, int))
    size = prod(dims)
    for start in range(0, size, 512):
        wanted = {}
        for flat in range(start, min(start + 512, size)):
            pos = np.unravel_index(flat, dims)
            selected = 0
            step = 0
            for key, n in zip(outer, shape):
                if isinstance(key, int):
                    index = key
                else:
                    index = key[pos[selected]]
                    selected += 1
                step = step * n + int(index)
            wanted.setdefault(step, []).append(pos)
        yield wanted


def _rows(db, uid, name, shape, outer):
    # Avoid enumerating a full grid for sparse data when the scan is unrestricted.
    sql = "SELECT * FROM field_records WHERE run_id=? AND name=?"
    if all(isinstance(key, range) and key == range(n) for key, n in zip(outer, shape)):
        for step, sample in db.samples(uid, name):
            yield np.unravel_index(step, shape), sample
        return
    for wanted in _batches(shape, outer):
        marks = ",".join("?" for _ in wanted)
        for row in db.execute(sql + f" AND step IN ({marks})", (uid, name, *wanted)):
            sample = db.sample(row)
            for pos in wanted[row["step"]]:
                yield pos, sample


def _assemble(rows, inner, shape, dtype):
    values = np.ma.array(np.zeros(shape, dtype=dtype), mask=True)
    counts = np.ma.array(np.zeros(shape, dtype=np.uint64), mask=True)
    for pos, blob in rows:
        item = decode(blob)
        values.data[pos] = _take(item.values, inner)
        values.mask[pos] = ~_take(item.valid, inner)
        if item.n_valid is not None:
            counts[pos] = _take(item.n_valid, inner)
    return values, counts


@dataclass(frozen=True)
class Dataset:
    """Indexed local data. Select scan points before fetching their payloads."""

    run: Run

    def keys(self):
        """Available output names, including fields without observations yet."""
        return self.run.plan.experiment.outputs.keys()

    def describe(self, name):
        """Return logical dimensions, units and stored dtype without fetching any arrays."""
        exp = self.run.plan.experiment
        output = exp.outputs[name]
        sizes = {a.name: len(a) for a in exp.axes + exp.coords}
        sizes["shot"] = exp.shots
        dims = tuple(a.name for a in exp.axes) + output.point_dims
        with self.run.archive.transaction() as db:
            first = db.execute(
                "SELECT dtype FROM fields WHERE run_id=? AND name=? LIMIT 1",
                (self.run.id, name),
            ).fetchone()
        return {
            "dims": dims,
            "shape": tuple(sizes[d] for d in dims),
            "unit": output.unit,
            "source": output.source,
            "collect": output.collect,
            "dtype": first[0] if first is not None else None,
        }

    def _projection(self, fields):
        if fields is None:
            return "", ()
        names = (fields,) if isinstance(fields, str) else tuple(fields)
        if not names or set(names) - self.keys():
            raise KeyError(names)
        return " AND f.name IN (" + ",".join("?" for _ in names) + ")", names

    def at(self, step_id, *, attempt=None, fields=None):
        """Read one attempt, optionally restricting the field names."""
        info = self.run.evidence(step_id, attempt=attempt)
        key = AttemptKey(self.run.id, step_id, info["attempt"])
        if info["status"] not in ("ok", "partial"):
            raise KeyError(key)
        where, names = self._projection(fields)
        with self.run.archive.transaction() as db:
            query = "SELECT * FROM field_records f WHERE run_id=? AND step=? AND attempt=?"
            rows = db.execute(query + where, (*key, *names))
            result = {row["name"]: decode(db.sample(row)) for row in rows}
        return StepResult(key, result, info["evidence"])

    def points(self, *, fields=None, include_partial=False):
        """Stream attempts in publication order with a single SQL cursor."""
        where, names = self._projection(fields)
        query = (
            "SELECT a.step,a.attempt,a.evidence,f.* FROM attempts a"
            " CROSS JOIN field_records f USING(run_id,step,attempt) WHERE a.run_id=? AND "
            + ("a.status IN ('ok','partial')" if include_partial else "a.status='ok'")
            + where
            + " ORDER BY a.rowid"
        )
        with self.run.archive.transaction() as db:
            rows = db.execute(query, (self.run.id, *names))
            for (step, attempt), group in groupby(rows, lambda r: (r[0], r[1])):
                result = {}
                evidence = None
                for row in group:
                    evidence = row["evidence"]
                    result[row["name"]] = decode(db.sample(row))
                yield StepResult(
                    AttemptKey(self.run.id, step, attempt), result, json.loads(evidence or "{}")
                )

    def coordinates(self, name):
        """Return only coordinate arrays, without any field I/O."""
        exp = self.run.plan.experiment
        output = exp.outputs[name]
        labels = {a.name: a.values for a in exp.coords}
        if output.collect == "record":
            labels["shot"] = readonly(np.arange(exp.shots))
        coords = {a.name: a.values for a in exp.axes}
        coords.update({d: labels[d] for d in output.point_dims})
        return MappingProxyType(coords)

    def _metadata(self, name, axes):
        exp = self.run.plan.experiment
        units = {a.name: a.unit for a in exp.axes + exp.coords if a.name in axes}
        if "shot" in axes:
            units["shot"] = "1"
        return {
            "run_id": self.run.id,
            "plan_id": self.run.plan.plan_id,
            "field": name,
            "coord_units": units,
            "shots": exp.shots,
            "collect": exp.outputs[name].collect,
        }

    def read(self, name, *, isel=None, sel=None, max_elements=None):
        """Select by position and label, optionally bounding the result before field I/O."""
        exp = self.run.plan.experiment
        axes = self.coordinates(name)
        indices, coords = _selection(axes, isel or {}, sel or {})
        shape = tuple(map(len, coords.values()))
        if max_elements is not None:
            if not is_integer(max_elements) or max_elements < 1:
                raise ValueError("max_elements must be a positive integer")
            # Also bound any coordinate vector when another dimension is empty.
            if prod(shape) > max_elements or any(n > max_elements for n in shape):
                raise ValueError(f"Selection exceeds {max_elements} elements. Narrow sel or isel.")
        with self.run.archive.transaction() as db:
            db.execute("BEGIN")
            dtype = db.execute(
                "SELECT dtype FROM fields WHERE run_id=? AND name=? LIMIT 1",
                (self.run.id, name),
            ).fetchone()
            if dtype is None:
                raise KeyError(f"No measurements for {name}")
            rows = _rows(db, self.run.id, name, exp.shape, indices[: len(exp.axes)])
            values, counts = _assemble(rows, indices[len(exp.axes) :], shape, dtype[0])
        return _view(
            coords,
            exp.outputs[name].unit,
            values,
            counts,
            _attributes(self._metadata(name, axes), axes, indices),
        )

    def __getitem__(self, name):
        return self.read(name)
