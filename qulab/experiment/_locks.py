"""Process-scoped locks for local archive initialization and individual workers."""

from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def exclusive(directory, resource):
    """A kernel lock survives transactions and is released on process exit."""
    root = Path(directory).resolve()
    root.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(resource.encode("utf-8")).hexdigest()
    path = root / f".qulab-{key}.lock"
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt  # pylint: disable=import-outside-toplevel,import-error

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl  # pylint: disable=import-outside-toplevel

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield
