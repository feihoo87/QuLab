"""Self-checked LZ4 and Zstandard frames. No pickle, plugins or codec discovery."""

import json
import struct
import zlib

import lz4.frame
import zstandard as zstd

from .chunk import StorageIntegrityError

PAGE_BYTES = 1 << 20
CODECS = ("none", "lz4", "zstd")


def check(codec):
    """Reject unknown algorithms before staging any bytes."""
    if codec not in CODECS:
        raise ValueError(f"Expected one of {CODECS}, got {codec!r}")
    return codec


def compress(data, codec):
    """Compress one bounded frame."""
    if codec == "zstd":
        return zstd.ZstdCompressor(level=3, write_checksum=True).compress(data)
    if codec == "lz4":
        return lz4.frame.compress(data, content_checksum=True)
    check(codec)
    return data


def expand(data, codec, expected):
    """Bound decoded sizes and reject trailing frames or mismatched descriptors."""
    try:
        if codec == "zstd":
            if zstd.frame_content_size(data) != expected:
                raise ValueError("Zstandard length mismatch")
            out = zstd.ZstdDecompressor().decompress(
                data, max_output_size=expected, allow_extra_data=False
            )
        elif codec == "lz4":
            decoder = lz4.frame.LZ4FrameDecompressor()
            out = decoder.decompress(data, max_length=expected + 1)
            if not decoder.eof or decoder.unused_data:
                raise ValueError("Invalid LZ4 frame")
        else:
            check(codec)
            out = data
        if len(out) != expected:
            raise ValueError("Unexpected frame length")
        return out
    except (ValueError, RuntimeError, zstd.ZstdError, OverflowError) as exc:
        raise StorageIntegrityError("Invalid compressed payload") from exc


def _checksum(row):
    meta = [
        row[k]
        for k in (
            "array_id",
            "position",
            "first_idx",
            "stop",
            "length",
            "span",
            "layout",
            "codec",
            "raw_length",
        )
    ]
    return zlib.crc32(row["checks"], zlib.crc32(json.dumps(meta).encode()))


def write(stream, data, codec, info):
    """Store pages independently so fixed-array slices can skip unrelated frames."""
    source = (data[i : i + PAGE_BYTES] for i in range(0, len(data), PAGE_BYTES))
    return write_pages(stream, source, len(data), codec, info)


def write_pages(stream, source, size, codec, info):
    """Encode a stream of full pages and an optional short tail."""
    start = stream.tell()
    checks = bytearray()
    for raw in source:
        packed = compress(raw, codec)
        if size <= PAGE_BYTES and len(packed) >= len(raw):
            return None
        checks.extend(struct.pack("<II", len(packed), zlib.crc32(packed)))
        stream.write(packed)
    info.update(
        codec=codec,
        raw_length=size,
        length=stream.tell() - start,
        stop=stream.tell(),
        checks=bytes(checks),
    )
    info["checksum"] = _checksum(info)
    return info


def validate(row):
    """Validate physical ranges separately from the logical sample stride."""
    raw = row.raw_length
    info = getattr(row, "_mapping", None) or vars(row)
    if (
        row.codec not in ("lz4", "zstd")
        or not raw
        or raw < 0
        or raw % row.span
        or _checksum(info) != row.checksum
    ):
        raise StorageIntegrityError("Compressed index checksum mismatch")
    if len(row.checks) != 8 * ((raw + PAGE_BYTES - 1) // PAGE_BYTES):
        raise StorageIntegrityError("Invalid page table")
    sizes = [n for n, _ in struct.iter_unpack("<II", row.checks)]
    if sum(sizes) != row.length or not all(0 < n <= 2 * PAGE_BYTES for n in sizes):
        raise StorageIntegrityError("Invalid compressed range")
    return raw // row.span, 8


def pages(stream, row, start, end):
    """Yield only bytes intersecting the half-open logical range, verifying each page."""
    offset = row.stop - row.length
    for i, (size, checksum) in enumerate(struct.iter_unpack("<II", row.checks)):
        left = i * PAGE_BYTES
        if left >= end:
            break
        if left + PAGE_BYTES > start:
            stream.seek(offset)
            data = stream.read(size)
            if len(data) != size or zlib.crc32(data) != checksum:
                raise StorageIntegrityError(
                    f"Compressed page checksum mismatch at byte {offset}"
                )
            raw = expand(data, row.codec, min(PAGE_BYTES, row.raw_length - left))
            yield raw[max(0, start - left) : end - left]
        offset += size
