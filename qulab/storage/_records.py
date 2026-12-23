"""Durable dataset append and indexed reads for trusted local array streams.

The SQLite commit publishes file ranges, not the physical end of a file.
An abandoned tail after a failed write is never interpreted as a record.
"""

from __future__ import annotations

import os
import pickle
from collections import defaultdict
from dataclasses import dataclass
from numbers import Integral
from types import SimpleNamespace

import dill
import numpy as np
from sqlalchemy import bindparam, select

from . import _assets, _blocks
from .chunk import StorageIntegrityError
from .models.base import reserve_writer, utcnow
from .models.config import decrement_config_ref
from .models.script import decrement_script_ref
from .models.dataset import Array as ArrayModel
from .models.dataset import Dataset as DatasetModel
from .models.dataset import records


def _position(pos):
    result = tuple(pos)
    if any(not isinstance(p, Integral) or isinstance(p, bool) for p in result):
        raise TypeError("Scan positions must contain integers")
    return tuple(map(int, result))


@dataclass
class _Bounds:
    lower: tuple
    upper: tuple
    inner: tuple
    size: int

    def include(self, pos, inner):
        """Determine outer rank from the actual scan, never from the sample shape."""
        if not self.size:
            self.lower = pos
            self.upper = tuple(i + 1 for i in pos)
            self.inner = inner
            return
        if len(self.lower) != len(pos) or self.inner != inner:
            raise ValueError(
                f"Expected position rank {len(self.lower)} and sample shape {self.inner}"
            )
        self.lower = tuple(map(min, self.lower, pos))
        self.upper = tuple(max(r, p + 1) for r, p in zip(self.upper, pos))


def freeze(pos, value):
    """Snapshot producer-owned buffers before advancing to the next point."""
    if isinstance(value, _blocks.Sample):
        return _blocks.describe(value.layout)[1], value
    if type(value) in (int, float, complex, bool, np.ndarray) or isinstance(value, np.generic):
        array = np.asarray(value)
        if array.dtype.kind in "biufc" and not array.dtype.metadata:
            return array.shape, _blocks.numeric(array)
    return tuple(np.shape(value)), _blocks.Sample("dill", dill.dumps((pos, value), protocol=5))


def batches(rows, batch_size, max_bytes):
    """Freeze incoming points before yielding bounded columns."""
    batch = defaultdict(list)
    count = total = 0
    for pos, values in rows:
        pos = _position(pos)
        for name, value in values.items():
            if not isinstance(name, str) or not name:
                raise ValueError("Array name must be a nonempty string")
            shape, sample = freeze(pos, value)
            batch[name].append((pos, shape, sample))
            total += len(sample.data)
        count += 1
        if count >= batch_size or total >= max_bytes:
            yield batch, count
            batch = defaultdict(list)
            count = total = 0
    if count:
        yield batch, count


def lock_dataset(session, dataset_id, created=None):
    """Acquire the writer lock before inspecting offsets or checking array names."""
    reserve_writer(session)
    row = session.scalar(
        select(DatasetModel).where(DatasetModel.id == dataset_id).with_for_update()
    )
    if row is None or (created is not None and row.ctime != created):
        raise KeyError(f"Dataset {dataset_id} not found")
    if row.owner_run:
        raise PermissionError("Experiment datasets are managed by their archive")
    return row


def file_path(storage, model):
    """Resolve a private array stream below the owning dataset."""
    root = storage.datasets_path / str(model.dataset_id)
    path = root / model.file_path
    if (
        path.is_symlink()
        or root.is_symlink()
        or not path.resolve().is_relative_to(root.resolve())
    ):
        raise StorageIntegrityError("Unexpected array path")
    return path


def _save_bounds(model, bounds):
    model.storage_type = "indexed"
    model.lu = list(bounds.lower)
    model.rd = list(bounds.upper)
    model.inner_shape = list(bounds.inner)


def _index_legacy(session, model, path):
    """Index a legacy append stream without changing a single byte of the file."""
    bounds = _Bounds((), (), (), 0)
    pending = []
    with path.open("rb") as stream:
        end = os.fstat(stream.fileno()).st_size
        if not end:
            raise StorageIntegrityError(f"Empty legacy array {model.name}")
        while stream.tell() < end:
            start = stream.tell()
            try:
                pos, value = dill.load(stream)
            except (EOFError, pickle.UnpicklingError) as exc:
                raise StorageIntegrityError(f"Invalid legacy array at byte {start}") from exc
            bounds.include(_position(pos), tuple(np.shape(value)))
            bounds.size = stream.tell()
            stream.seek(start)
            pending.append(
                _blocks.entry(
                    model.id, pos, bounds.size, "dill", [stream.read(bounds.size - start)]
                )
            )
            if len(pending) >= 1024:
                session.execute(records.insert(), pending)
                pending.clear()
    if pending:
        session.execute(records.insert(), pending)
    _save_bounds(model, bounds)


# Keep the hot path on cached Core statements. Reading and modifying parent
# metadata in the same transaction serializes independent writers of a dataset.
_ARRAYS = select(
    ArrayModel.dataset_id,
    ArrayModel.id,
    ArrayModel.name,
    ArrayModel.file_path,
    ArrayModel.inner_shape,
    ArrayModel.lu,
    ArrayModel.rd,
    ArrayModel.storage_type,
    ArrayModel.committed_end.label("committed_end"),
).where(
    ArrayModel.dataset_id == bindparam("uid"),
    ArrayModel.name.in_(bindparam("names", expanding=True)),
)
_UPDATE = (
    ArrayModel.__table__.update()
    .where(ArrayModel.id == bindparam("uid"))
    .values(
        lu=bindparam("lower_bound"),
        rd=bindparam("upper_bound"),
        inner_shape=bindparam("inner"),
        storage_type="indexed",
    )
)
_TOUCH = (
    DatasetModel.__table__.update()
    .where(
        DatasetModel.id == bindparam("uid"),
        DatasetModel.ctime == bindparam("created"),
        DatasetModel.owner_run.is_(None),
    )
    .values(mtime=bindparam("now"))
)


def _models(session, dataset, columns):
    rows = session.connection().execute(_ARRAYS, {"uid": dataset.id, "names": columns}).all()
    arrays = {row.name: row for row in rows}
    if len(arrays) != len(rows):
        raise StorageIntegrityError("Duplicate array names")
    legacy = False
    for row in rows:
        if row.storage_type == "indexed":
            if row.lu and row.committed_end is None:
                raise StorageIntegrityError(f"Missing record index for {row.name}")
            continue
        path = file_path(dataset.storage, row)
        if row.lu and row.storage_type == "data":
            _index_legacy(session, session.get(ArrayModel, row.id), path)
            legacy = True
        elif row.storage_type != "data" or path.exists():
            raise ValueError(f"{row.name} is an independent array")
    if legacy:
        # Publish the old prefix before touching it, even if the new batch fails.
        return None
    return arrays


def _create(session, dataset, name):
    values = {
        "dataset_id": dataset.id,
        "name": name,
        "file_path": str(dataset.new_array_path()),
        "storage_type": "indexed",
        "lu": [],
        "rd": [],
        "inner_shape": [],
    }
    result = session.connection().execute(ArrayModel.__table__.insert(), values)
    return SimpleNamespace(**values, id=result.inserted_primary_key[0], committed_end=0)


def _validate(model, items):
    """Check the entire batch before writing any payloads, including new fields."""
    bounds = _Bounds(
        tuple(model.lu), tuple(model.rd), tuple(model.inner_shape), model.committed_end or 0
    )
    for pos, inner, raw in items:
        # Earlier callers predeclare a scalar as (1,). The first actual value
        # determines whether it is a scalar or a length-one vector.
        if not bounds.size and bounds.inner and bounds.inner != inner:
            if bounds.inner != (1,) or inner:
                raise ValueError(f"Expected sample shape {bounds.inner} for {model.name}")
        bounds.include(pos, inner)
        bounds.size += len(raw.data)
    return bounds


def _write(storage, model, items, bounds):
    path = file_path(storage, model)
    entries = []
    with path.open("r+b" if model.committed_end else "a+b") as stream:
        end = stream.seek(0, os.SEEK_END)
        if end < (model.committed_end or 0):
            raise StorageIntegrityError(f"Truncated array {model.name}")
        for group in _blocks.groups(items):
            entries.append(_blocks.write(stream, model.id, group, storage.compression))
            bounds.size = stream.tell()
        stream.flush()
        os.fsync(stream.fileno())
    return entries


def store_fixed(session, dataset, name, data):
    """Store an immutable numeric array with independently checksummed pages."""
    model = _create(session, dataset, name)
    path = file_path(dataset.storage, model)
    sample = _blocks.fixed(data)
    with path.open("xb") as stream:
        index = _blocks.write(
            stream, model.id, ((), sample.layout, [sample.data]), dataset.storage.compression
        )
        stream.flush()
        os.fsync(stream.fileno())
    session.execute(records.insert(), [index])
    session.execute(
        ArrayModel.__table__.update()
        .where(ArrayModel.id == model.id)
        .values(storage_type="numeric", inner_shape=data.shape)
    )


def fixed(array, index=None):
    """Read a contiguous cut of an independent array, checking only intersecting pages."""
    uid, limit = array.record_index
    with array.storage.engine.connect() as conn:
        row = conn.execute(_select(uid, limit)).one_or_none()
    if row is None:
        raise StorageIntegrityError("Missing numeric array index")
    with array.file.open("rb") as stream:
        return _blocks.slice_fixed(stream, row, array.shape, index)


def _commit(dataset, columns):
    dataset.storage.require_write()
    with dataset.storage.Session() as session, session.begin():
        db = session.connection()
        now = utcnow()
        if not db.execute(
            _TOUCH, {"uid": dataset.id, "now": now, "created": dataset.ctime}
        ).rowcount:
            if session.scalar(
                select(DatasetModel.owner_run).where(DatasetModel.id == dataset.id)
            ):
                raise PermissionError("Experiment datasets are managed by their archive")
            raise KeyError(f"Dataset {dataset.id} not found")
        result = stage(session, dataset, columns)
        return None if result is None else (result[0], now)


def stage(session, dataset, columns):
    """Stage all columns in the caller's transaction. Never publish cached handles here."""
    arrays = _models(session, dataset, list(columns))
    if arrays is None:
        return None
    entries = []
    updates = {}
    for name, items in columns.items():
        model = arrays.get(name) or _create(session, dataset, name)
        arrays[name] = model
        updates[name] = (model.id, model.file_path, _validate(model, items))
    for name, items in columns.items():
        entries.extend(_write(dataset.storage, arrays[name], items, updates[name][2]))
    db = session.connection()
    db.execute(records.insert(), entries)
    db.execute(
        _UPDATE,
        [
            {"uid": uid, "lower_bound": b.lower, "upper_bound": b.upper, "inner": b.inner}
            for uid, _, b in updates.values()
        ],
    )
    return updates, entries


def append_many(dataset, rows, batch_size, max_bytes):
    """Publish one transaction per bounded batch. Return the number of input points."""
    if not all(
        isinstance(n, int) and not isinstance(n, bool) and n > 0
        for n in (batch_size, max_bytes)
    ):
        raise ValueError("Expected positive batch limits")
    total = 0
    for columns, count in batches(rows, batch_size, max_bytes):
        if columns:
            with dataset.write_lock:
                update = _commit(dataset, columns)
                if update is None:
                    update = _commit(dataset, columns)
                dataset.publish_arrays(*update)
        total += count
    return total


def _object(sample, pos):
    actual, value = dill.loads(sample.data)
    if tuple(actual) != pos:
        raise StorageIntegrityError("Array position mismatch")
    return value


def _select(uid, limit):
    return select(records).where(
        records.c.array_id == uid, records.c.stop - records.c.length < limit
    )


_FIND = (
    _select(bindparam("uid"), bindparam("cut"))
    .where(
        records.c.position.is_not_distinct_from(bindparam("prefix")),
        records.c.first_idx <= bindparam("idx"),
        records.c.first_idx >= bindparam("lower"),
        records.c.first_idx + records.c.span > bindparam("idx"),
    )
    .order_by(records.c.stop.desc())
    .limit(1)
)


def at(array, pos):
    """Fetch the last published value at an absolute logical position."""
    uid, limit = array.record_index
    if not limit and array.lu:
        raise StorageIntegrityError("Missing record index")
    pos = _position(pos)
    prefix, index = _blocks.coordinates(pos)
    args = {
        "uid": uid,
        "cut": limit,
        "prefix": prefix,
        "idx": index,
        "lower": max(-(1 << 63), index - _blocks.MAX_ROWS + 1),
    }
    with array.storage.engine.connect() as conn:
        row = conn.execute(_FIND, args).first()
    if row is None:
        raise KeyError(pos)
    row = _blocks.visible(row, limit)
    if index >= row.first_idx + row.span:
        raise KeyError(pos)
    with array.file.open("rb") as stream:
        sample = _blocks.read(stream, row, index - row.first_idx)
        if sample.layout == "dill":
            return _object(sample, pos)
        return _blocks.value(sample)


def iter_blocks(array):
    """Read only committed records in arrival order, including duplicate positions."""
    uid, limit = array.record_index
    if not limit:
        if array.lu:
            raise StorageIntegrityError("Missing record index")
        return
    query = _select(uid, limit).order_by(records.c.stop)
    with array.storage.engine.connect() as conn, array.file.open("rb") as stream:
        end = 0
        for row in conn.execute(query):
            row = _blocks.visible(row, limit)
            pos = _blocks.position(row)
            data = _blocks.read(stream, row)
            if data.layout == "dill":
                yield pos, [_object(data, pos)]
            else:
                yield pos, _blocks.batch_values(data, row.span)
            end = row.stop
        if end != limit:
            raise StorageIntegrityError("Incomplete array index")


def iter_records(array):
    """Expand the block axis lazily, preserving repeats and write order."""
    for start, block in iter_blocks(array):
        for i, value in enumerate(block):
            yield ((*start[:-1], start[-1] + i) if start else ()), value


def delete_dataset(storage, uid, created=None):
    """Drop all references in one transaction. Only private arrays can be unlinked."""
    storage.require_write()
    with storage.Session() as session, session.begin():
        try:
            model = lock_dataset(session, uid, created)
        except KeyError:
            return False
        files = [file_path(storage, arr) for arr in model.arrays]
        if model.config_id:
            decrement_config_ref(session, model.config_id)
        if model.script_id:
            decrement_script_ref(session, model.script_id)
        ids = select(ArrayModel.id).where(ArrayModel.dataset_id == uid)
        session.execute(records.delete().where(records.c.array_id.in_(ids)))
        session.delete(model)
    _assets.collect(storage)
    for path in files:
        path.unlink(missing_ok=True)
    return True
