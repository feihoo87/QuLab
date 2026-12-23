"""Portable, chunked 0.1 bundles with data-only plan and journal attachments."""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np

from .model import canonical, plain

DTYPES = {
    "bool": np.dtype("?"),
    **{
        f"{kind}{width * 8}": np.dtype(f"<{kind}{width}")
        for kind, sizes in (
            ("i", (1, 2, 4, 8)),
            ("u", (1, 2, 4, 8)),
            ("f", (4, 8)),
            ("c", (8, 16)),
        )
        for width in sizes
    },
}
_CODES = {d.str: k for k, d in DTYPES.items()}
BLOCK = 1024 * 1024


def digest(data):
    """Hash the exact published bytes."""
    return hashlib.sha256(data).hexdigest()


def code(dtype):
    """Map a local dtype to an explicitly supported wire dtype."""
    key = dtype.newbyteorder("<").str
    if key not in _CODES:
        raise ValueError(f"Unsupported 0.1 dtype: {dtype}")
    return _CODES[key]


def aliases(names):
    """Keep portable IDs and deterministically map other names via the plan."""
    valid = {n: n for n in names if re.fullmatch("[a-zA-Z_][a-zA-Z0-9_-]*", n)}
    for i, name in enumerate(sorted(set(names) - valid.keys())):
        key = f"_id{i}"
        while key in valid.values():
            key += "_"
        valid[name] = key
    return valid


@contextmanager
def publish(destination):
    """Publish a fully written directory on the same filesystem."""
    path = Path(destination)
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as tmp:
        root = Path(tmp) / "bundle"
        root.mkdir()
        yield root
        root.rename(path)


def write_json(root, stem, data):
    """Write canonical JSON plus a checksum."""
    raw = canonical(data).encode()
    (root / f"{stem}.json").write_bytes(raw)
    (root / f"{stem}.sha256").write_bytes((digest(raw) + "\n").encode("ascii"))
    return digest(raw)


class Objects:
    """Generate descriptors and store shared content once, or check against a reader."""

    def __init__(self, put):
        self.put = put
        self.nodes = {}

    def artifact(self, role, fmt, body):
        """Register data-only JSON metadata."""
        data = canonical(body).encode()
        return {
            "role": role,
            "media_type": "application/json",
            "format": fmt,
            "bytes": len(data),
            "sha256": self.put(data),
        }

    def add(self, name, values, dims=(), unit="1"):
        """Materialize a coordinate or configuration table."""
        array = np.asarray(values)
        desc = {"dims": list(dims), "unit": unit}
        if array.dtype.kind == "U":
            desc.update(dtype="utf8", values=array.ravel().tolist())
        else:
            desc.update(dtype=code(array.dtype), chunks=[])
            self.extend(desc, array)
        self.nodes[name] = desc
        return name

    def extend(self, node, array):
        """Append a contiguous block to a numeric node."""
        chunks = node["chunks"]
        offset = chunks[-1]["offset"] + chunks[-1]["length"] if chunks else 0
        raw = array.astype(DTYPES[node["dtype"]], copy=False).tobytes()
        chunks.append({"offset": offset, "length": array.size, "sha256": self.put(raw)})


def _flatten(tree, prefix=""):
    for name, value in tree.items():
        if "." in name:
            continue
        path = prefix + name
        if isinstance(value, dict):
            yield from _flatten(value, path + ".")
        else:
            yield path, value


def _parameters(plan, objects, dims):
    exp = plan.experiment

    def parameter_map(entries, group):
        refs = {}
        for i, (path, value) in enumerate(entries):
            if not isinstance(value, (str, bool, int, float)):
                continue
            if isinstance(value, int) and not -(2**63) <= value < 2**64:
                continue
            unit = exp.bindings[path].unit if path in exp.bindings else "1"
            if plan.target == "simulation/fixture-v1":
                if path.endswith(".Measure.frequency"):
                    unit = "Hz"
                if path == "delay_s":
                    unit = "s"
            refs[path] = {"node": objects.add(f"_{group}{i}", value, unit=unit)}
        return refs

    base = parameter_map(_flatten(plain(plan.snapshot.data)), "base")
    bindings = {}
    for i, (path, col) in enumerate(sorted(exp.bindings.items())):
        node = objects.add(f"_binding{i}", col.values, [dims[d] for d in col.dims], col.unit)
        bindings[path] = {"node": node}
    return {
        "snapshot": {
            "revision": str(plan.snapshot.revision),
            "coverage": "partial",
            "base": base,
        },
        "overrides": parameter_map(sorted(exp.overrides.items()), "override"),
        "bindings": bindings,
        "inputs": parameter_map(sorted(exp.inputs.items()), "input"),
    }


def _spans(log):
    spans = []
    row = 0
    for item in log:
        state = item["status"]
        common = {
            "state": state,
            "selected": state == "ok",
            "attempt": item["attempt"],
            "program": "plan",
        }
        if item["error"]:
            common["reason"] = item["error"]
        if (
            spans
            and spans[-1]["first"] + spans[-1]["length"] == item["step"]
            and all(spans[-1].get(k) == common.get(k) for k in (*common, "reason"))
        ):
            spans[-1]["length"] += 1
        else:
            span = {"first": item["step"], "length": 1, **common}
            if state == "ok":
                span["row"] = row
            spans.append(span)
        row += state == "ok"
    return spans, row


def _results(exp, dimensions, journal, objects):
    fields = {}
    keys = aliases(exp.outputs)
    for i, (name, spec) in enumerate(sorted(journal["types"].items())):
        output = exp.outputs[name]
        dims = ["row", *(dimensions[d] for d in output.point_dims)]
        desc = {"source": output.source, "collect": output.collect}
        if "n_valid" in spec and output.collect not in ("sum", "mean"):
            raise ValueError("0.1 supports counts on aggregate fields only")
        if output.collect == "record":
            desc["shot_axis"] = "shot"
        for key, kind in spec.items():
            ref = f"_field{i}_{key}"
            desc[key] = ref
            objects.nodes[ref] = {
                "dtype": code(np.dtype(kind)),
                "dims": dims,
                "unit": output.unit if key == "value" else "1",
                "chunks": [],
            }
        fields[keys[name]] = desc
    return fields


def manifest(plan, journal, objects):
    """Describe the native 0.1 profile. Numeric result blocks are filled separately."""
    exp = plan.experiment
    info = journal["info"]
    spans, nrows = _spans(journal["log"])
    run = {
        "id": info["id"],
        "started_utc": info["started"].replace("+00:00", "Z"),
        "mode": "simulation" if plan.target.startswith("simulation/") else "measurement",
        "machine": plan.target,
        "sample": "fixture" if plan.target == "simulation/fixture-v1" else "unknown",
        "shots": exp.shots,
        "status": info["execution"],
    }
    if info["workflow"] is not None:
        run.update(workflow=info["workflow"], key=info["request_key"])
    axes = exp.axes + exp.coords
    dims = aliases([a.name for a in axes] + ["shot"])
    sizes = {dims[a.name]: len(a) for a in axes}
    if any(o.collect == "record" for o in exp.outputs.values()):
        sizes["shot"] = exp.shots
    coordinates = {}
    for i, a in enumerate(axes):
        key = dims[a.name]
        coordinates[key] = objects.add(
            f"_axis{i}" if key.startswith("_") else key, a.values, [key], a.unit
        )
    return {
        "format": "qulab.experiment",
        "version": "0.1",
        "requires": [],
        "extensions": {},
        "run": run,
        "axes": [dims[a.name] for a in exp.axes],
        "dimensions": dict(sizes, row=nrows),
        "coordinates": coordinates,
        **_parameters(plan, objects, dims),
        "execution": spans,
        "fields": _results(exp, dims, journal, objects),
        "nodes": objects.nodes,
        "artifacts": {
            "plan": objects.artifact(
                "program_description", "qulab.experiment.plan/1", plan.describe()
            ),
            "journal": objects.artifact("execution_log", "qulab.experiment.journal/1", journal),
        },
    }


def _parts(field):
    parts = {"value": field.values, "valid": field.valid}
    if field.n_valid is not None:
        counts = field.n_valid
        parts["n_valid"] = counts if counts.dtype.kind == "u" else counts.astype(np.uint64)
    return parts


def _types(point):
    return {
        name: {k: v.dtype.str for k, v in _parts(field).items()}
        for name, field in point.fields.items()
    }


def _write_blocks(objects, doc, points, names):
    def flush():
        for ref, arrays in pending.items():
            objects.extend(doc["nodes"][ref], np.stack(arrays))
        pending.clear()

    pending = {}
    size = 0
    for point in points:
        for name, field in point.fields.items():
            target = doc["fields"][names[name]]
            parts = _parts(field)
            if ("n_valid" in target) != ("n_valid" in parts):
                raise ValueError("Inconsistent count availability")
            for key, values in parts.items():
                ref = target[key]
                if code(values.dtype) != doc["nodes"][ref]["dtype"]:
                    raise ValueError("Inconsistent dtype")
                pending.setdefault(ref, []).append(values)
                size += values.nbytes
        if size >= BLOCK:
            flush()
            size = 0
    if pending:
        flush()


def write_bundle(run, root):
    """Export a sealed run. No dense logical grid is allocated."""
    run.plan.verify()
    info = run.archive.inspect(run.id)
    exp = run.plan.experiment
    if info["storage"] != "sealed" or info["execution"] == "running":
        raise ValueError("Only sealed runs can be exported")
    if max(exp.size, exp.shots) >= 2**53:
        raise ValueError("Grid exceeds 0.1 limits")
    directory = root / "objects"
    directory.mkdir()

    def put(raw):
        key = digest(raw)
        path = directory / key
        if not path.exists():
            path.write_bytes(raw)
        if digest(path.read_bytes()) != key:
            raise OSError(f"Corrupt object {key}")
        return key

    objects = Objects(put)
    log = run.attempts()
    first = next((r for r in log if r["status"] == "ok"), None)
    types = _types(run.data.at(first["step"])) if first else {}
    journal = {"info": info, "log": log, "types": types}
    doc = manifest(run.plan, journal, objects)
    _write_blocks(objects, doc, run.data.points(), aliases(exp.outputs))
    return write_json(root, "manifest", doc)


def write_fixture(run, directory):
    """Compatibility entry for the original strict demo workflow."""
    if run.plan.target != "simulation/fixture-v1" or run.info["attempts"] != {
        "ok": run.plan.experiment.size
    }:
        raise ValueError("Expected a complete demo grid")
    return export_run(run, directory)


def export_run(run, directory):
    """Atomically publish one run without overwriting an existing archive."""
    with publish(directory) as root:
        write_bundle(run, root)
    return Path(directory)
