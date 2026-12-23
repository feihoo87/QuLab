"""Typed, bounded blocks for append streams. All metadata lives in the SQLite index."""

from __future__ import annotations

import json
import struct
import zlib
from functools import lru_cache
from math import prod
from types import SimpleNamespace
from typing import NamedTuple

import numpy as np

from . import _compression
from .chunk import StorageIntegrityError

MAX_ROWS = 1024
PAGE_BYTES = _compression.PAGE_BYTES


class Sample(NamedTuple):
    """Frozen sample with a shared layout descriptor and C-order bytes."""

    layout: str
    data: bytes | memoryview


@lru_cache(maxsize=512)
def _layout(dtype, shape, mask, counts, scalar):
    return json.dumps([1, dtype, shape, mask, counts, scalar], separators=(",", ":"))


def numeric(values, valid=None, counts=None):
    """Freeze a numeric point. Preserve byte order, signed zero, masks and counts."""
    array = np.asarray(values)
    if array.dtype.kind not in "biufc" or array.dtype.metadata:
        raise TypeError("Expected a plain numeric dtype")
    parts = [array.tobytes()]
    if valid is not None:
        valid = np.broadcast_to(valid, array.shape)
        if valid.dtype.kind != "b":
            raise TypeError("Expected boolean validity")
    mask = valid is not None and not np.all(valid)
    if mask:
        parts.append(np.packbits(valid).tobytes())
    constant = False
    if counts is not None:
        counts = np.broadcast_to(counts, array.shape)
        if counts.dtype.kind not in "iu":
            raise TypeError("Expected integer contribution counts")
        constant = bool(counts.size and np.all(counts == counts.flat[0]))
        parts.append((counts.ravel()[:1] if constant else counts).tobytes())
    layout = _layout(
        array.dtype.str,
        array.shape,
        bool(mask),
        None if counts is None else counts.dtype.str,
        constant,
    )
    # Even zero-sized samples advance the committed file offset.
    return Sample(layout, b"".join(parts) or b"\x00")


@lru_cache(maxsize=512)
def describe(layout):
    """Validate and parse the non-executable block schema."""
    try:
        version, dtype, shape, mask, counts, scalar = json.loads(layout)
        if version != 1 or not isinstance(shape, list):
            raise ValueError
        if not all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in shape):
            raise ValueError
        if not isinstance(mask, bool) or not isinstance(scalar, bool):
            raise ValueError
        if np.dtype(dtype).kind not in "biufc" or np.dtype(dtype).str != dtype:
            raise ValueError
        if counts is not None and (
            np.dtype(counts).kind not in "iu" or np.dtype(counts).str != counts
        ):
            raise ValueError
        return np.dtype(dtype), tuple(shape), mask, np.dtype(counts) if counts else None, scalar
    except (ValueError, TypeError, OverflowError) as exc:
        raise StorageIntegrityError("Invalid numeric block layout") from exc


def unpack(sample):
    """Return typed views, validity and optional counts. No object decoding."""
    dtype, shape, mask, counts, scalar = describe(sample.layout)
    n = prod(shape)
    size = n * dtype.itemsize
    bits = (n + 7) // 8 if mask else 0
    total = size + bits + ((1 if scalar else n) * counts.itemsize if counts else 0)
    if len(sample.data) != max(total, 1):
        raise StorageIntegrityError("Invalid numeric sample size")
    data = np.frombuffer(sample.data, dtype=dtype, count=n).reshape(shape)
    valid = True
    if mask:
        packed = np.frombuffer(sample.data, dtype="u1", count=bits, offset=size)
        valid = np.unpackbits(packed, count=n).astype(bool).reshape(shape)
    if counts is not None:
        counts = np.frombuffer(
            sample.data, dtype=counts, count=1 if scalar else n, offset=size + bits
        ).reshape(() if scalar else shape)
    return data, valid, counts


def value(sample):
    """Read a sample for the general array interface, retaining invalid elements."""
    array, valid, _ = unpack(sample)
    if valid is not True:
        return np.ma.array(array, mask=~valid)
    return array if array.ndim else array[()]


def coordinates(pos):
    """Consecutive points on the last axis share one index entry."""
    return ",".join(map(str, pos[:-1])) if pos else None, pos[-1] if pos else 0


def position(row):
    """Reconstruct the first absolute position, including scalar scans."""
    if row.position is None:
        return ()
    prefix = tuple(map(int, row.position.split(","))) if row.position else ()
    return (*prefix, row.first_idx)


def groups(items):
    """Break at changes of dtype, shape, scan row, gap, duplicate or byte budget."""
    start = 0
    while start < len(items):
        pos, _, sample = items[start]
        stop = start + 1
        if pos and sample.layout != "dill":
            end = min(len(items), start + min(MAX_ROWS, PAGE_BYTES // len(sample.data)))
            while stop < end:
                other, _, current = items[stop]
                if (
                    other[:-1] != pos[:-1]
                    or other[-1] != pos[-1] + stop - start
                    or sample.layout != current.layout
                ):
                    break
                stop += 1
        yield pos, sample.layout, [v.data for _, _, v in items[start:stop]]
        start = stop


def _checks(data):
    if len(data) <= PAGE_BYTES:
        return struct.pack("<I", zlib.crc32(data))
    view = memoryview(data)
    return b"".join(
        struct.pack("<I", zlib.crc32(view[i : i + PAGE_BYTES]))
        for i in range(0, len(view), PAGE_BYTES)
    )


def _checksum(meta, checks):
    return zlib.crc32(checks, zlib.crc32(json.dumps(meta, separators=(",", ":")).encode()))


def entry(uid, pos, stop, layout, parts):
    """Create the range index, covering the descriptor and individual sample checks."""
    prefix, first = coordinates(pos)
    checks = b"".join(map(_checks, parts))
    size = sum(map(len, parts))
    span = len(parts)
    check = _checksum((uid, prefix, first, stop, size, span, layout), checks)
    return {
        "array_id": uid,
        "position": prefix,
        "first_idx": first,
        "stop": stop,
        "length": size,
        "span": span,
        "layout": layout,
        "checks": checks,
        "checksum": check,
        "codec": "none",
        "raw_length": None,
    }


def write(stream, uid, group, codec):
    """Write one run of adjacent samples and return the matching index row."""
    pos, layout, parts = group
    data = b"".join(parts) if len(parts) > 1 else parts[0]
    if codec != "none" and layout != "dill" and len(data) >= 64:
        prefix, first = coordinates(pos)
        info = {
            "array_id": uid,
            "position": prefix,
            "first_idx": first,
            "span": len(parts),
            "layout": layout,
        }
        packed = _compression.write(stream, memoryview(data), codec, info)
        if packed is not None:
            return packed
    stream.write(data)
    return entry(uid, pos, stream.tell(), layout, parts)


def compressed(row):
    """Old uncompressed range descriptors have no codec field."""
    return getattr(row, "codec", "none") != "none"


def validate(row):
    """Verify index integrity before using offsets, even for partial reads."""
    meta = (
        row.array_id,
        row.position,
        row.first_idx,
        row.stop,
        row.length,
        row.span,
        row.layout,
    )
    if not 0 < row.span <= MAX_ROWS or row.length <= 0 or row.stop < row.length:
        raise StorageIntegrityError("Invalid array range")
    if compressed(row):
        return _compression.validate(row)
    if row.length % row.span or _checksum(meta, row.checks) != row.checksum:
        raise StorageIntegrityError("Array index checksum mismatch")
    stride = row.length // row.span
    width = 4 * ((stride + PAGE_BYTES - 1) // PAGE_BYTES)
    if len(row.checks) != width * row.span:
        raise StorageIntegrityError("Invalid block checksum length")
    return stride, width


def read(stream, row, index=None):
    """Read a whole block or just the requested sample, validating the selected bytes."""
    stride, width = validate(row)
    if index is not None and not 0 <= index < row.span:
        raise StorageIntegrityError("Sample outside block")
    offset = (index or 0) * stride
    size = stride * row.span if index is None else stride
    if compressed(row):
        return Sample(
            row.layout, b"".join(_compression.pages(stream, row, offset, offset + size))
        )
    start = row.stop - row.length + offset
    checks = row.checks if index is None else row.checks[index * width : (index + 1) * width]
    stream.seek(start)
    data = stream.read(size)
    if len(data) != size:
        raise StorageIntegrityError(f"Short block at byte {start}")
    if index is None and row.span > 1:
        view = memoryview(data)
        actual = b"".join(_checks(view[i : i + stride]) for i in range(0, size, stride))
    else:
        actual = _checks(data)
    if actual != checks:
        raise StorageIntegrityError(f"Array checksum mismatch at byte {start}")
    return Sample(row.layout, data)


def batch_values(raw, span):
    """Decode one block with a vectorized fast path for dense numeric arrays."""
    dtype, shape, mask, counts, _ = describe(raw.layout)
    if not mask and counts is None and prod(shape):
        if len(raw.data) != span * prod(shape) * dtype.itemsize:
            raise StorageIntegrityError("Wrong numeric block length")
        return np.frombuffer(raw.data, dtype).reshape((span, *shape))
    stride = len(raw.data) // span
    items = [
        value(Sample(raw.layout, memoryview(raw.data)[i : i + stride]))
        for i in range(0, len(raw.data), stride)
    ]
    batch = np.ma.stack(items) if mask else np.stack(items)
    return batch.astype(dtype, copy=False)


def fixed(array):
    """C-order buffer for a fixed array, avoiding a whole-array copy when contiguous."""
    view = memoryview(np.ascontiguousarray(array)).cast("B") if array.size else b"\x00"
    return Sample(_layout(array.dtype.str, array.shape, False, None, False), view)


def _page(stream, start, size, checksum):
    stream.seek(start)
    data = stream.read(size)
    if len(data) != size or _checks(data) != checksum:
        raise StorageIntegrityError(f"Array checksum mismatch at byte {start}")
    return data


def _raw_pages(stream, row):
    """Yield verified bytes of a record without materializing a large fixed array."""
    stride, width = validate(row)
    if compressed(row):
        yield from _compression.pages(stream, row, 0, row.raw_length)
        return
    if row.length <= PAGE_BYTES:
        yield read(stream, row).data
        return
    for i in range(row.span):
        for page, offset in enumerate(range(0, stride, PAGE_BYTES)):
            check = i * width + page * 4
            yield _page(
                stream,
                row.stop - row.length + i * stride + offset,
                min(PAGE_BYTES, stride - offset),
                row.checks[check : check + 4],
            )


def verify(stream, row):
    """Audit large records using bounded memory and without constructing arrays."""
    for _ in _raw_pages(stream, row):
        pass


def repack(src, out, row, codec):
    """Re-encode a verified record, retaining exact position, layout and sample boundaries."""
    stride, _ = validate(row)
    if row.span != 1 or stride <= PAGE_BYTES:
        raw = memoryview(read(src, row).data)
        parts = [raw[i : i + stride] for i in range(0, len(raw), stride)]
        return write(out, row.array_id, (position(row), row.layout, parts), codec)

    pages = _raw_pages(src, row)
    info = {k: getattr(row, k) for k in ("array_id", "position", "first_idx", "span", "layout")}
    if codec != "none" and row.layout != "dill":
        return _compression.write_pages(out, pages, stride, codec, info)
    checks = bytearray()
    for data in pages:
        out.write(data)
        checks.extend(_checks(data))
    meta = (row.array_id, row.position, row.first_idx, out.tell(), stride, 1, row.layout)
    return dict(
        info,
        stop=out.tell(),
        length=stride,
        checks=bytes(checks),
        checksum=_checksum(meta, checks),
        codec="none",
        raw_length=None,
    )


def slice_fixed(stream, row, expected, index):
    """Materialize an entire fixed array or only pages covering a first-axis cut."""
    size, _ = validate(row)
    dtype, shape, mask, counts, _ = describe(row.layout)
    if (
        shape != expected
        or row.span != 1
        or mask
        or counts is not None
        or size != max(1, prod(shape) * dtype.itemsize)
    ):
        raise StorageIntegrityError("Fixed array metadata mismatch")
    if index is None:
        return unpack(read(stream, row))[0]
    if isinstance(index, int):
        if index < -shape[0] or index >= shape[0]:
            raise IndexError(index)
        first = index % shape[0]
        last = first + 1
    else:
        first, last, _ = index.indices(shape[0])
    width = prod(shape[1:]) * dtype.itemsize
    result = np.empty((max(0, last - first), *shape[1:]), dtype=dtype)
    if result.size:
        _fill(stream, row, result, first * width, last * width)
    return result[0] if isinstance(index, int) else result


def _fill(stream, row, result, start, end):
    target = memoryview(result).cast("B")
    if compressed(row):
        target[:] = b"".join(_compression.pages(stream, row, start, end))
        return
    for i in range(start // PAGE_BYTES, (end - 1) // PAGE_BYTES + 1):
        offset = i * PAGE_BYTES
        data = _page(
            stream,
            row.stop - row.length + offset,
            min(row.length - offset, PAGE_BYTES),
            row.checks[4 * i : 4 * i + 4],
        )
        left, right = max(start, offset), min(end, offset + len(data))
        target[left - start : right - start] = data[left - offset : right - offset]


def _range(first, span, stop, length, checks):
    meta = (first.array_id, first.position, first.first_idx, stop, length, span, first.layout)
    return SimpleNamespace(
        array_id=first.array_id,
        position=first.position,
        first_idx=first.first_idx,
        layout=first.layout,
        stop=stop,
        length=length,
        span=span,
        checks=checks,
        checksum=_checksum(meta, checks),
    )


def visible(row, limit):
    """Clip a compacted block for handles opened before the run was sealed."""
    if row.stop <= limit:
        return row
    if compressed(row):
        raise StorageIntegrityError("Snapshot splits a compressed block")
    stride, width = validate(row)
    length = limit - (row.stop - row.length)
    if length <= 0 or length % stride:
        raise StorageIntegrityError("Snapshot does not end at a sample boundary")
    span = length // stride
    return _range(row, span, limit, length, row.checks[: span * width])


def merges(rows):
    """Combine contiguous journal rows by metadata only, leaving payloads untouched."""
    start = 0
    while start < len(rows):
        first = rows[start]
        validate(first)
        last = first
        end = start + 1
        while end < len(rows) and not compressed(first):
            other = rows[end]
            if compressed(other):
                break
            if (
                other.layout != first.layout
                or other.position != first.position
                or other.first_idx != last.first_idx + last.span
                or other.stop - other.length != last.stop
            ):
                break
            if (
                other.stop - first.stop + first.length > PAGE_BYTES
                or other.first_idx + other.span - first.first_idx > MAX_ROWS
            ):
                break
            validate(other)
            last = other
            end += 1
        if end > start + 1:
            span = last.first_idx + last.span - first.first_idx
            checks = b"".join(row.checks for row in rows[start:end])
            yield _range(first, span, last.stop, last.stop - first.stop + first.length, checks)
        start = end
