"""Content-addressed files shared by documents, configuration and attachments."""

import hashlib
import os
from pathlib import Path
import re
import tempfile
import zlib

DATAPATH = Path.home() / "data"
CHUNKSIZE = 1024 * 1024 * 4  # 4 MB
_HASH = re.compile(r"[a-f0-9]{40}")


class StorageIntegrityError(OSError):
    """Stored bytes disagree with a published length, checksum or identifier."""


def set_data_path(base_path: str) -> None:
    """Set the legacy default storage location."""
    global DATAPATH  # pylint: disable=global-statement
    DATAPATH = Path(base_path)


def get_data_path() -> Path:
    """Return the legacy default storage location."""
    return DATAPATH


def _path(root, key):
    return root / "chunks" / key[:2] / key[2:4] / key


def verify_chunk(path, key):
    """Check a stored content key with bounded memory."""
    sha = hashlib.sha1()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(CHUNKSIZE), b""):
            sha.update(block)
    if sha.hexdigest() != key:
        raise StorageIntegrityError(f"Chunk checksum mismatch: {key}")


def _publish(path, data, verify=verify_chunk):
    # Write a private inode. A racing publisher can only win with identical bytes.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, path)
        except FileExistsError:
            verify(path, path.name)
        except OSError:
            # Some network and removable filesystems lack hard links.
            if path.exists():
                verify(path, path.name)
            else:
                os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def save_chunk(
    data: bytes, compressed: bool = False, base_path: Path | None = None
) -> tuple[Path, int]:
    """Publish a complete chunk once. Preserve an existing corrupt object for diagnosis."""
    if compressed:
        data = zlib.compress(data)
    key = hashlib.sha1(data).hexdigest()
    base = Path(base_path) if base_path is not None else get_data_path()
    path = _path(base, key)
    if path.exists():
        verify_chunk(path, key)
    else:
        _publish(path, data)
    return path.relative_to(base), len(data)


def _read_pack(base, name):
    *parts, start, length = name.split("/")
    offset, size = int(start), int(length)
    if offset < 0 or size < 0:
        raise ValueError("Negative pack range")
    with base.joinpath(*parts).open("rb") as stream:
        stream.seek(offset)
        data = stream.read(size)
    if len(data) != size:
        raise StorageIntegrityError("Short pack read")
    return data


def load_chunk(
    file: str | Path, compressed: bool = False, base_path: Path | None = None
) -> bytes:
    """Read a chunk by hash or path, checking its stored bytes before decompression."""
    base = Path(base_path) if base_path is not None else get_data_path()
    if not isinstance(file, (str, Path)):
        raise ValueError(f"Invalid chunk reference: {file}")
    name = str(file).replace("\\", "/")
    if name.startswith("packs/"):
        data = _read_pack(base, name)
    else:
        path = _path(base, name) if _HASH.fullmatch(name) else base / name
        data = path.read_bytes()
        if _HASH.fullmatch(path.name) and hashlib.sha1(data).hexdigest() != path.name:
            raise StorageIntegrityError(f"Chunk checksum mismatch: {path.name}")
    return zlib.decompress(data) if compressed else data


def pack_chunk(pack: str, chunkfile: str) -> str:
    """Append a chunk to a legacy pack and return its byte range."""
    path = get_data_path() / "packs" / pack
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("ab") as stream:
        buf = load_chunk(chunkfile)
        start = stream.tell()
        stream.write(buf)
    return "/".join(path.parts[-2:]) + f"/{start}/{len(buf)}"


def delete_chunk(file: str):
    """Remove a chunk by relative path."""
    (get_data_path() / file).unlink()
