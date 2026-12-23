"""Read-only importer for the pre-unification NPZ/QLF1 execution journal."""

import io
import json
import struct
import zlib

import numpy as np

from qulab.storage import decode_sample
from qulab.storage._blocks import Sample
from qulab.storage.chunk import StorageIntegrityError
from .archive import Archive
from .backend import AttemptKey, Field, StepResult
from .catalog import index_plan, set_labels, tags_for
from .codec import encode, publish
from .model import ExecutionPlan


def _field(payload):
    if payload.startswith(b"PK"):
        with np.load(io.BytesIO(payload), allow_pickle=False) as data:
            return Field(data["values"], data["valid"], data.get("counts"))
    if len(payload) < 10 or not payload.startswith(b"QLF1"):
        raise ValueError("Unsupported legacy field encoding")
    size, checksum = struct.unpack_from("<HI", payload, 4)
    body = payload[10:]
    if zlib.crc32(body) != checksum:
        raise StorageIntegrityError("Legacy field checksum mismatch")
    kind, shape, full, counts, scalar = json.loads(body[:size])
    layout = json.dumps([1, kind, shape, not full, counts, scalar])
    return Field(*decode_sample(Sample(layout, body[size:] or b"\x00")))


def _points(src, uid, experiment):
    scanned = 0
    for step, attempt in src.execute(
        "SELECT step,attempt FROM attempts WHERE run_id=? AND status='ok' ORDER BY rowid",
        (uid,),
    ):
        key = AttemptKey(uid, step, attempt)
        rows = src.execute(
            "SELECT name,payload FROM fields WHERE run_id=? AND step=? AND attempt=?", key
        )
        values = {name: _field(blob) for name, blob in rows}
        StepResult(key, values).validate(experiment)
        scanned += len(values)
        yield key, {name: encode(item) for name, item in values.items()}
    if (
        scanned
        != src.execute("SELECT count(*) FROM fields WHERE run_id=?", (uid,)).fetchone()[0]
    ):
        raise StorageIntegrityError("Unmapped result rows in legacy journal")


def import_journal(src, store):
    """Preserve IDs, attempts, evidence and tags. Never resolve or execute the programs."""
    archive = Archive(store)
    tables = {
        row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    with archive.transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        for row in src.execute(
            "SELECT id,plan_id,plan,workflow,request_key,execution,storage,"
            "started,ended,error FROM runs ORDER BY rowid"
        ):
            uid = row[0]
            descriptor = json.loads(row[2])
            plan = ExecutionPlan.restore(descriptor)
            if plan.plan_id != row[1]:
                raise StorageIntegrityError("Plan ID mismatch")
            db.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)", tuple(row))
            db.create_series(uid, plan.experiment.name)
            index_plan(db, uid, descriptor)
            if "facets" in tables:
                set_labels(db, uid, tags_for(src, uid))
            db.executemany(
                "INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?)",
                src.execute(
                    "SELECT run_id,step,attempt,status,started,ended,evidence,error "
                    "FROM attempts WHERE run_id=? ORDER BY rowid",
                    (uid,),
                ),
            )
            publish(db, uid, _points(src, uid, plan.experiment))
        if "receipts" in tables:
            db.executemany(
                "INSERT INTO receipts VALUES(?,?)",
                src.execute("SELECT run_id,signature FROM receipts"),
            )
