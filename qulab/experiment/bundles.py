"""Verified import of data-only experiment archives. No drivers or program lookup."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, deque
from datetime import datetime
from math import prod
from pathlib import Path

import numpy as np

from .backend import AttemptKey, Field, StepResult
from .catalog import index_plan, set_labels
from .codec import encode, publish as publish_fields
from .exchange import (
    DTYPES,
    Objects,
    aliases,
    digest,
    manifest,
    publish,
    write_bundle,
    write_json,
)
from .model import ExecutionPlan, canonical, is_integer
from .legacy import legacy_journal, legacy_layout


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return obj


def _parse(data):
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    canonical(obj)
    return obj


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or unsafe file {path.name}")
    return path.read_bytes()


def _document(root, stem, expected=None):
    if root.is_symlink():
        raise ValueError("Refusing linked directory")
    data = _read(root / (stem + ".json"))
    check = digest(data)
    if _read(root / (stem + ".sha256")) != (check + "\n").encode() or expected not in (
        None,
        check,
    ):
        raise ValueError(f"Invalid {stem} checksum")
    return _parse(data), check


def _blob(root, key):
    if not re.fullmatch("[a-f0-9]{64}", key) or (root / "objects").is_symlink():
        raise ValueError("Unsafe object reference")
    data = _read(root / "objects" / key)
    if digest(data) != key:
        raise ValueError(f"Invalid object checksum {key}")
    return data


def _artifact(root, doc, name):
    ref = doc["artifacts"][name]
    data = _blob(root, ref["sha256"])
    if ref["bytes"] != len(data):
        raise ValueError("Artifact length mismatch")
    return _parse(data)


def _plan(root, doc):
    if (doc["format"], doc["version"], doc["requires"]) != ("qulab.experiment", "0.1", []):
        raise ValueError("Unsupported format or required extensions")
    if "plan" not in doc["artifacts"]:
        raise ValueError("This archive needs the qulab.experiment.plan/1 attachment")
    data = _artifact(root, doc, "plan")
    for item in (*data["axes"], *data["coords"], *data["bindings"].values()):
        if not re.fullmatch(r"[<>|](?:[biuf]\d{1,2}|U\d{1,7})", item["dtype"]):
            raise ValueError("Unsupported plan dtype")
        if np.dtype(item["dtype"]).kind == "U":
            chars = np.dtype(item["dtype"]).itemsize // 4
            if chars * len(item["values"]) > 64_000_000:
                raise ValueError("Oversized label array")
    plan = ExecutionPlan.restore(data)
    if doc["artifacts"]["plan"]["sha256"] != plan.plan_id:
        raise ValueError("Plan identity mismatch")
    return plan


def _validate_log(plan, journal):
    info = journal["info"]
    log = journal["log"]
    counts = Counter()
    selected = set()
    previous = {}
    for entry in log:
        step, attempt, state = entry["step"], entry["attempt"], entry["status"]
        if (
            entry["run_id"] != info["id"]
            or not is_integer(step)
            or not 0 <= step < plan.experiment.size
            or step in selected
        ):
            raise ValueError("Invalid logical step")
        if not is_integer(attempt) or attempt != previous.get(step, -1) + 1:
            raise ValueError("Invalid attempt sequence")
        previous[step] = attempt
        if state not in ("ok", "skipped", "failed", "unknown"):
            raise ValueError(f"Unsupported attempt state {state}")
        if state in ("ok", "skipped", "unknown"):
            selected.add(step)
        if entry["evidence"] is not None:
            evidence = json.loads(entry["evidence"], object_pairs_hook=_unique)
            if not isinstance(evidence, dict):
                raise ValueError("Expected evidence mapping")
            canonical(evidence)
        counts[state] += 1
    if dict(counts) != info["attempts"] or info["plan_id"] != plan.plan_id:
        raise ValueError("Inconsistent execution journal")
    if (
        info["execution"] == "completed"
        and counts["ok"] + counts["skipped"] != plan.experiment.size
    ):
        raise ValueError("Incomplete grid")
    if set(journal["types"]) != (set(plan.experiment.outputs) if counts["ok"] else set()):
        raise ValueError("Field set mismatch")


def _validate_info(info):
    if info["execution"] not in ("completed", "canceled", "failed", "unknown"):
        raise ValueError("Invalid execution status")
    if info["storage"] != "sealed" or not isinstance(info["id"], str) or not info["id"]:
        raise ValueError("Expected a sealed Run")
    pair = (info["workflow"], info["request_key"])
    if pair != (None, None) and not all(isinstance(s, str) and s for s in pair):
        raise ValueError("Expected workflow and key together")
    stamp = datetime.fromisoformat(info["started"])
    if stamp.tzinfo is None or stamp.utcoffset().total_seconds() != 0:
        raise ValueError("Expected UTC start time")


def _validate_description(root, doc, plan, journal):
    def verify(raw):
        key = digest(raw)
        if _blob(root, key) != raw:
            raise ValueError("Object contents differ")
        return key

    if "journal" in doc["artifacts"]:
        expected = manifest(plan, journal, Objects(verify))
    else:
        expected = manifest(plan, journal, Objects(digest))
        legacy_layout(expected, plan)
        for node in expected["nodes"].values():
            for ref in node.get("chunks", []):
                _blob(root, ref["sha256"])
    for field in expected["fields"].values():
        for part in ("value", "valid", "n_valid"):
            if part in field:
                ref = field[part]
                expected["nodes"][ref]["chunks"] = doc["nodes"][ref]["chunks"]
    if canonical(expected) != canonical(doc):
        raise ValueError("Manifest and archived plan disagree")


def _column(root, doc, ref, kind):
    node = doc["nodes"][ref]
    shape = tuple(doc["dimensions"][d] for d in node["dims"][1:])
    width = prod(shape)
    dtype = DTYPES[node["dtype"]]
    offset = 0
    for chunk in node["chunks"]:
        n = chunk["length"]
        if (
            not is_integer(n)
            or n <= 0
            or n % width
            or chunk["offset"] != offset
            or offset + n > width * doc["dimensions"]["row"]
        ):
            raise ValueError("Invalid row chunk layout")
        data = _blob(root, chunk["sha256"])
        if len(data) != n * dtype.itemsize:
            raise ValueError("Object length mismatch")
        if dtype.kind == "b" and np.frombuffer(data, dtype="u1").max() > 1:
            raise ValueError("Invalid boolean bytes")
        array = np.frombuffer(data, dtype=dtype).astype(kind, copy=False)
        if shape:
            yield from array.reshape((-1, *shape))
        else:
            # A numpy scalar would normalize the original byte order.
            for i in range(n):
                yield array[i : i + 1].reshape(())
        offset += n
    if offset != width * doc["dimensions"]["row"]:
        raise ValueError("Missing result rows")


def _streams(root, doc, plan, journal):
    streams = {}
    names = aliases(plan.experiment.outputs)
    for name, types in journal["types"].items():
        desc = doc["fields"][names[name]]
        if set(types) not in ({"value", "valid"}, {"value", "valid", "n_valid"}):
            raise ValueError("Malformed result components")
        if types["valid"] != "|b1" or any(
            not re.fullmatch(r"[<>|][biufc]\d{1,2}", v) for v in types.values()
        ):
            raise ValueError("Invalid field dtype")
        if "n_valid" in types and np.dtype(types["n_valid"]).kind != "u":
            raise ValueError("Invalid count dtype")
        streams[name] = {k: _column(root, doc, desc[k], kind) for k, kind in types.items()}
    return streams


def _point(key, streams):
    fields = {}
    try:
        for name, columns in streams.items():
            data = {k: next(values) for k, values in columns.items()}
            fields[name] = Field(data["value"], data["valid"], data.get("n_valid"))
    except StopIteration as exc:
        raise ValueError("Short result column") from exc
    return StepResult(key, fields)


def _insert_run(db, plan, info, signature):
    uid = info["id"]
    prior = db.execute("SELECT signature FROM receipts WHERE run_id=?", (uid,)).fetchone()
    if prior and prior[0] == signature:
        return False
    try:
        db.execute(
            "INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                uid,
                plan.plan_id,
                canonical(plan.describe()),
                info["workflow"],
                info["request_key"],
                info["execution"],
                info["storage"],
                info["started"],
                info["ended"],
                info["error"],
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"Run or workflow key conflict: {uid}") from exc
    db.create_series(uid, plan.experiment.name, machine=info.get("machine"),
                     sample=info.get("sample"))
    index_plan(db, uid, plan.describe())
    set_labels(db, uid, info["tags"])
    db.execute("INSERT INTO receipts VALUES(?,?)", (uid, signature))
    return True


def _restore(db, plan, journal, streams, signature):
    info = journal["info"]
    writing = _insert_run(db, plan, info, signature)
    if writing:
        db.executemany(
            "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?)",
            (
                (
                    row["run_id"],
                    row["step"],
                    row["attempt"],
                    row["status"],
                    row["started"] or "",
                    row["ended"],
                    row["evidence"],
                    row["error"],
                )
                for row in journal["log"]
            ),
        )

    def points():
        for row in journal["log"]:
            if row["status"] == "ok":
                key = AttemptKey(row["run_id"], row["step"], row["attempt"])
                point = _point(key, streams)
                point.validate(plan.experiment)
                if writing:
                    yield key, {k: encode(v) for k, v in point.fields.items()}

    if writing:
        publish_fields(db, info["id"], points())
    else:
        # Re-import still validates every external object without publishing another run.
        deque(points(), maxlen=0)
    for columns in streams.values():
        for column in columns.values():
            if next(column, None) is not None:
                raise ValueError("Surplus result rows")
    return info["id"]


def load_bundle(db, root, expected=None):
    """Validate and insert within the owning transaction, including on repeated imports."""
    doc, signature = _document(root, "manifest", expected)
    plan = _plan(root, doc)
    journal = (
        _artifact(root, doc, "journal")
        if "journal" in doc["artifacts"]
        else legacy_journal(doc, plan)
    )
    _validate_info(journal["info"])
    _validate_log(plan, journal)
    _validate_description(root, doc, plan, journal)
    streams = _streams(root, doc, plan, journal)
    return _restore(db, plan, journal, streams, signature)


def export_runs(archive, directory, filters):
    """Export an ordered collection of sealed runs matching the search predicates."""
    with publish(directory) as root:
        entries = []
        if filters.keys() & {"offset", "limit", "newest"}:
            raise ValueError("Batch export requires filters without pagination")
        ids = archive.iter_ids(**{"storage": "sealed", **filters}, newest=False)
        for i, uid in enumerate(ids):
            child = root / str(i)
            child.mkdir()
            run = archive.open(uid, allow_partial=True)
            entries.append(write_bundle(run, child))
        write_json(
            root, "index", {"format": "qulab.experiment.collection/1", "manifests": entries}
        )
    return Path(directory)


def import_runs(archive, directory):
    """Restore all members atomically or roll the entire collection back."""
    root = Path(directory)
    index, _ = _document(root, "index")
    if not isinstance(index["manifests"], list) or any(
        not isinstance(v, str) or not re.fullmatch("[a-f0-9]{64}", v)
        for v in index["manifests"]
    ):
        raise ValueError("Invalid member digest")
    if index["format"] != "qulab.experiment.collection/1":
        raise ValueError("Unknown collection format")
    with archive.transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        return [
            load_bundle(db, root / str(i), signature)
            for i, signature in enumerate(index["manifests"])
        ]
