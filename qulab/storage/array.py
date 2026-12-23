"""Array class - multidimensional array storage for scan data."""

import os
import uuid
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any, Iterator, List, Optional, Tuple, Union

import dill
import numpy as np

from . import _records
from .chunk import StorageIntegrityError

if TYPE_CHECKING:
    from .local import LocalStorage


class Array:
    """Multidimensional array storage - based on BufferList from scan.record.

    Stores sparse multidimensional data with file backing. Supports
    numpy-style slicing and efficient appends.

    Also supports pattern-based storage for independent arrays (set_array)
    where arrays can be represented by simple generation functions
    (linspace, logspace, arange, full) rather than storing full data.
    """

    BUFFER_SIZE = 1000  # Memory buffer size before flush

    def __init__(
        self,
        name: str,
        storage: "LocalStorage",
        dataset_id: int,
        file: Optional[Union[Path, str]] = None,
    ):
        self.name = name
        self.storage = storage
        self.dataset_id = dataset_id

        self._list: List[Tuple[Tuple, Any]] = []
        self._lock = Lock()
        self._legacy_limit = None
        self._owner = None
        self.record_index = None
        self._has_samples = False

        # Bounds
        self.lu: tuple = ()
        self.rd: tuple = ()
        self.inner_shape: tuple = ()

        self._file: Optional[Path] = None
        if file is not None:
            self.file = Path(file) if isinstance(file, str) else file

        # Pattern-based storage for independent arrays (set_array)
        self._pattern: Optional[dict] = None  # Generation pattern
        self._storage_type: str = "data"  # 'pattern' or 'data'
        self._cached_array: Optional[np.ndarray] = None  # Lazy loaded array

    def __repr__(self) -> str:
        return f"Array(name={self.name!r}, shape={self.shape}, lu={self.lu}, rd={self.rd})"

    def __getstate__(self) -> dict:
        """Serialize for pickle."""
        if self.record_index is not None:
            raise TypeError("Indexed arrays require a live store. Serialize values or dataset ID.")
        self.flush()
        return {
            "file": str(self.file) if self.file else None,
            "lu": self.lu,
            "rd": self.rd,
            "inner_shape": self.inner_shape,
            "pattern": self._pattern,
            "legacy_limit": self._legacy_limit,
            "storage_type": self._storage_type,
        }

    def __setstate__(self, state: dict):
        """Deserialize from pickle."""
        file_path = state.get("file")
        self.file = Path(file_path) if file_path else None
        self.lu = state["lu"]
        self.rd = state["rd"]
        self.inner_shape = state["inner_shape"]
        self._list = []
        self._legacy_limit = state.get("legacy_limit")
        self._owner = None
        self.record_index = None
        self._has_samples = bool(self.lu)
        self._lock = Lock()
        self.storage = None  # Will be set by parent Dataset
        self.dataset_id = None
        self.name = None
        self._pattern = state.get("pattern")
        self._storage_type = state.get("storage_type", "data")
        self._cached_array = None

    @property
    def file(self) -> Optional[Path]:
        return self._file

    @file.setter
    def file(self, path: Optional[Path]):
        self._file = path

    @property
    def shape(self) -> tuple:
        """Logical shape of the array."""
        # Handle pattern-based storage
        if self._storage_type == "pattern" and self._pattern is not None:
            from .array_utils import compute_shape
            return compute_shape(self._pattern)

        # Handle regular sparse storage
        if not self.lu or not self.rd:
            return self.inner_shape
        outer = tuple(r - l for l, r in zip(self.lu, self.rd))
        return outer + self.inner_shape

    @classmethod
    def create(
        cls,
        storage: "LocalStorage",
        dataset_id: int,
        name: str,
        inner_shape: tuple = (),
    ) -> "Array":
        """Create a new array in storage.

        Args:
            storage: LocalStorage instance
            dataset_id: Parent dataset ID
            name: Array name
            inner_shape: Inner shape for nested arrays

        Returns:
            New Array instance
        """
        storage.require_write()
        # Generate storage path using UUID sharding
        s = uuid.uuid4().hex
        path = Path(s[:2]) / s[2:4] / s[4:6] / s[6:]
        full_path = storage.datasets_path / str(dataset_id) / path
        full_path.parent.mkdir(parents=True, exist_ok=True)

        instance = cls(name, storage, dataset_id, file=full_path)
        instance.inner_shape = inner_shape
        instance.lu = tuple([0] * len(inner_shape)) if inner_shape else ()
        instance.rd = tuple([1] * len(inner_shape)) if inner_shape else ()

        return instance

    @classmethod
    def load(
        cls,
        storage: "LocalStorage",
        dataset_id: int,
        name: str,
        file_path: Union[str, Path],
        lu: tuple,
        rd: tuple,
        inner_shape: tuple,
        pattern: Optional[dict] = None,
        storage_type: str = "data",
    ) -> "Array":
        """Load an existing array from storage.

        Args:
            storage: LocalStorage instance
            dataset_id: Parent dataset ID
            name: Array name
            file_path: Path to the data file
            lu: Lower bounds
            rd: Upper bounds
            inner_shape: Inner shape
            pattern: Optional generation pattern for pattern-based storage
            storage_type: 'pattern' or 'data'

        Returns:
            Array instance
        """
        instance = cls(name, storage, dataset_id)
        instance._file = storage.datasets_path / str(dataset_id) / file_path
        instance.lu = tuple(lu) if lu else ()
        instance.rd = tuple(rd) if rd else ()
        instance.inner_shape = tuple(inner_shape) if inner_shape else ()
        instance._has_samples = bool(instance.lu)
        instance._pattern = pattern
        instance._storage_type = storage_type
        return instance

    def bind(self, owner, uid, end):
        """Route dataset-owned writes through the transaction managing all fields."""
        self._owner = owner
        if self._storage_type in ("indexed", "numeric"):
            self.record_index = (uid, end or 0)
        elif self._storage_type == "data" and self.lu:
            # A later writer can upgrade this stream and leave an unpublished tail.
            self._legacy_limit = self.file.stat().st_size
            if not self._legacy_limit:
                raise StorageIntegrityError(f"Empty legacy array {self.name}")

    def publish(self, uid, bounds):
        """Refresh a handle only after the database transaction committed."""
        self.lu = bounds.lower
        self.rd = bounds.upper
        self.inner_shape = bounds.inner
        self._storage_type = "indexed"
        self.record_index = (uid, bounds.size)

    def flush(self):
        """Flush a standalone buffer, retaining it if serialization or I/O fails."""
        with self._lock:
            if not self._list or not self._file:
                return
            with self._file.open("ab") as stream:
                start = stream.tell()
                try:
                    for item in self._list:
                        dill.dump(item, stream)
                    stream.flush()
                except BaseException:
                    stream.truncate(start)
                    raise
            self._list.clear()

    def delete(self):
        """Delete a standalone array file. Bound arrays share a metadata transaction."""
        if self._owner is not None:
            raise ValueError("Cannot unlink a dataset-owned array")
        self.flush()
        if self._file and self._file.exists():
            self._file.unlink()
            self._file = None

    def append(self, pos: Tuple, value: Any, dims: Optional[Tuple] = None):
        """Append a value at a position.

        Args:
            pos: Position tuple
            value: Value to store
            dims: Optional dimension filtering (only store if pos matches in dims)
        """
        if dims is not None:
            if any(p != 0 for i, p in enumerate(pos) if i not in dims):
                return
            pos = tuple(pos[i] for i in dims)

        if self._owner is not None:
            self._owner.append(pos, {self.name: value})
            return
        with self._lock:
            if not self._has_samples:
                self.lu = tuple(pos)
                self.rd = tuple(p + 1 for p in pos)
                self._has_samples = True
            else:
                if len(pos) != len(self.lu):
                    raise ValueError("Position rank changed")
                self.lu = tuple(map(min, pos, self.lu))
                self.rd = tuple(max(i + 1, j) for i, j in zip(pos, self.rd))
            if hasattr(value, "shape"):
                self.inner_shape = value.shape if self.inner_shape in ((), value.shape) else ()
            self._list.append((pos, value))
            full = len(self._list) >= self.BUFFER_SIZE
        if full:
            self.flush()

    def at(self, position: tuple):
        """Read an absolute scan position. Repeats select the latest committed sample."""
        if self.record_index is not None and self._storage_type != "numeric":
            return _records.at(self, position)
        found = False
        result = None
        for pos, value in self.iter():
            if pos == tuple(position):
                result = value
                found = True
        if not found:
            raise KeyError(position)
        return result

    def iter_blocks(self):
        """Yield (absolute start, samples) for contiguous last-axis runs in arrival order."""
        if self.record_index is None or self._storage_type == "numeric":
            for pos, value in self.iter():
                yield pos, [value]
            return
        yield from _records.iter_blocks(self)

    def iter(self) -> Iterator[Tuple[Tuple, Any]]:
        """Iterate a stable prefix without holding a lock across a yield."""
        if self._storage_type == "numeric":
            yield (), _records.fixed(self)
            return
        if self.record_index is not None:
            yield from _records.iter_records(self)
            return
        with self._lock:
            path = self._file
            end = self._legacy_limit
            if end is None:
                end = path.stat().st_size if path and path.exists() else 0
            pending = tuple(self._list)
        if end:
            with path.open("rb") as stream:
                while stream.tell() < end:
                    try:
                        yield dill.load(stream)
                    except EOFError as exc:
                        raise StorageIntegrityError("Truncated array stream") from exc
        yield from pending

    def value(self) -> List:
        """Return all values as a list."""
        return [v for _, v in self.iter()]

    def positions(self) -> List:
        """Return all positions as a list."""
        return [p for p, _ in self.iter()]

    def items(self) -> Tuple[List, List]:
        """Return (positions, values) as separate lists."""
        p, d = [], []
        for pos, value in self.iter():
            p.append(pos)
            d.append(value)
        return p, d

    def set_array(self, data: np.ndarray, pattern: Optional[dict] = None):
        """Set an independent array with optional pattern-based storage.

        This is used for position-independent arrays (set_array on Dataset)
        where the array can be represented by generation parameters
        (linspace, logspace, etc.) rather than storing full data.

        Args:
            data: NumPy array to store
            pattern: Optional generation pattern. If provided, only pattern
                    is stored and data is generated on demand.
        """
        if self._owner is not None:
            raise ValueError("Cannot overwrite a dataset-owned array")
        data = np.asarray(data)
        self.inner_shape = data.shape
        self._storage_type = "pattern" if pattern else ("data" if data.ndim else "fixed")
        self._pattern = pattern
        self._cached_array = None

        if pattern:
            # Pattern-based storage: don't store data in file
            # Just cache it for now
            self._cached_array = data.copy()
            self.lu = ()
            self.rd = ()
        else:
            # Full data storage: write to file as single element at empty position
            # Don't set lu/rd - they're for position-based sparse arrays
            self.lu = ()
            self.rd = ()
            with self._lock:
                with open(self.file, "wb") as f:
                    dill.dump(((), data), f)
                    f.flush()
                    os.fsync(f.fileno())

    def toarray(self, *, masked: bool = False) -> np.ndarray:
        """Build a dense grid, optionally masking holes independently of the dtype."""
        if self._storage_type == "numeric":
            data = _records.fixed(self)
            return np.ma.array(data, mask=False) if masked else data
        if self._storage_type in ("pattern", "fixed") or (
                self._storage_type == "data" and not self.lu and self.inner_shape):
            data = self._independent()
            return np.ma.array(data, mask=False) if masked else data
        if self.record_index is not None:
            return self._dense(masked)
        positions, values = self.items()
        wrap = np.ma.asarray if masked else np.asarray
        if not positions:
            return wrap([])
        if not positions[0]:
            return wrap(values[-1])
        pos = np.asarray(positions)
        if self.record_index is None and pos.shape[1] != len(self.lu):
            # Old writers sometimes inferred the number of scan axes from the sample.
            self.lu = tuple(map(int, pos.min(axis=0)))
            self.rd = tuple(map(int, pos.max(axis=0) + 1))
        shape = tuple(r - l for l, r in zip(self.lu, self.rd))
        offsets = tuple((pos - np.asarray(self.lu)).T)
        data = np.asarray(values)
        fill = np.nan if np.issubdtype(data.dtype, np.floating) else 0
        result = np.full(shape + data.shape[1:], fill, dtype=data.dtype)
        if masked:
            result = np.ma.array(result, mask=True)
        result[offsets] = data
        return result

    def _dense(self, masked):
        """Place contiguous runs directly, avoiding a position tuple per sample."""
        result = None
        for start, batch in self.iter_blocks():
            data = np.asanyarray(batch)
            if result is None:
                fill = np.nan if data.dtype.kind == "f" else 0
                result = np.full(self.shape, fill, dtype=data.dtype)
                if masked:
                    result = np.ma.array(result, mask=True)
            elif result.dtype != data.dtype:
                result = result.astype(np.result_type(result.dtype, data.dtype))
            if np.ma.isMaskedArray(data) and not np.ma.isMaskedArray(result):
                result = np.ma.array(result, mask=False)
            if start:
                offset = tuple(i - base for i, base in zip(start, self.lu))
                target = (*offset[:-1], slice(offset[-1], offset[-1] + len(data)))
                result[target] = data
            else:
                result[...] = data[-1]
        if result is None:
            return np.ma.asarray([]) if masked else np.asarray([])
        return result

    def _independent(self):
        # Handle pattern-based storage (independent arrays from set_array)
        if self._storage_type == "pattern" and self._pattern is not None:
            from .array_utils import generate_from_pattern

            if self._cached_array is not None:
                return self._cached_array

            arr = generate_from_pattern(self._pattern)
            self._cached_array = arr
            return arr

        # Handle data-based storage for independent arrays (from set_array without pattern)
        # When lu and rd are empty, this is an independent array stored as single element
        if self._storage_type in ("data", "fixed") and not self.lu and not self.rd and (
                self.inner_shape or self._storage_type == "fixed"):
            # Read directly from file or cache
            if self._cached_array is not None:
                return self._cached_array

            # Read from file - stored as single element at empty position
            if self._file and self._file.exists():
                with self._lock:
                    with open(self._file, "rb") as f:
                        _, data = dill.load(f)
                self._cached_array = data
                return data
            raise FileNotFoundError(self._file)

        raise StorageIntegrityError("Invalid independent array metadata")

    def __getitem__(self, index):
        """Follow NumPy indexing of the dense grid. Use at() for scan coordinates."""
        if self._storage_type == "numeric" and self.shape:
            if isinstance(index, slice) and index.step in (1, None):
                return _records.fixed(self, index)
            if isinstance(index, (int, np.integer)) and not isinstance(index, bool):
                return _records.fixed(self, int(index))
        return self.toarray()[index]
