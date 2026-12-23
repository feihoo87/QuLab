"""Exact, bounded snapshots for device writes and connection-local waveform reuse."""

from __future__ import annotations

import struct
import zlib
from collections import OrderedDict
from dataclasses import dataclass, field

import numpy as np


CACHE_BYTES = 64 << 20
MAX_ENTRIES = 128
MIN_WAVE_BYTES = 4096
_RESET = {
    "reset",
    "reinit",
    "initialize",
    "reinitialize",
    "resettrig",
    "preset",
    "resetboard",
    "systemsync",
    "invalidatecache",
}
_EVENTS = _RESET | {
    "generatetrig",
    "beginwaveformbatch",
    "commitwaveforms",
    "terminateupload",
    "trig",
    "trigger",
    "fire",
    "start",
    "stop",
    "arm",
    "disarm",
    "abort",
    "startcapture",
    "stopcapture",
    "startacquisition",
    "stopacquisition",
    "startacquire",
    "acquire",
    "softtrigger",
    "softwaretrigger",
    "sendtrigger",
    "trigout",
    "triggerout",
    "sendtrig",
    "softtrig",
    "run",
    "clear",
    "restart",
}


def _parts(key):
    return {"".join(c for c in part.casefold() if c.isalnum()) for part in key.split(".")}


def _layout(array):
    order = "F" if array.flags.f_contiguous and not array.flags.c_contiguous else "C"
    return array.dtype.str, array.shape, order


def _numeric(value):
    return (
        type(value) is np.ndarray  # pylint: disable=unidiomatic-typecheck  # exclude subclasses
        and value.dtype.kind in "biufc"
        and not value.dtype.metadata
        and not value.dtype.fields
    )


@dataclass(frozen=True, eq=False, init=False)
class FrozenWaveform:  # pylint: disable=too-few-public-methods
    """Immutable snapshot of a sampled waveform. Compute its lookup key only once."""

    data: bytes = field(repr=False)
    key: tuple

    def __init__(self, array):
        if not _numeric(array):
            raise TypeError("Expected a plain numeric ndarray")
        data = array.tobytes(order="A")
        object.__setattr__(self, "data", data)
        object.__setattr__(self, "key", (*_layout(array), zlib.crc32(data)))

    def array(self):
        """Expose a fresh, read-only view without copying sample bytes."""
        dtype, shape, order, _ = self.key
        return np.frombuffer(self.data, dtype=dtype).reshape(shape, order=order)


def _same_array(left, right):
    if left is right:
        return True
    if _layout(left) != _layout(right):
        return False
    # Use integer views, including for NaN payloads, non-native endianness and signed zero.
    kind = "u8" if left.nbytes % 8 == 0 else "u1"
    return np.array_equal(left.ravel(order="A").view(kind), right.ravel(order="A").view(kind))


def _scalar(value):
    if (
        isinstance(value, np.generic)
        and value.dtype.kind in "biufc"
        and not value.dtype.metadata
    ):
        return (value.dtype.str, value.tobytes())
    if type(value) in (str, bytes) and len(value) <= 4096:
        return (type(value), value)
    if type(value) in (bool, int):
        return (type(value), value)
    if type(value) in (float, complex):
        return (type(value), struct.pack("!dd", value.real, value.imag))
    return None


class _LRU:
    """Bound both the number of objects and retained payload bytes."""

    def __init__(self):
        self.entries = OrderedDict()
        self.size = 0

    def peek(self, key):
        """Look up a candidate without affecting eviction order."""
        entry = self.entries.get(key)
        return entry[0] if entry is not None else None

    def get(self, key):
        """Touch a confirmed cache hit."""
        if key not in self.entries:
            return None
        self.entries.move_to_end(key)
        return self.entries[key][0]

    def put(self, key, value, size):
        """Replace an entry or forget it if its value cannot be cached."""
        if key in self.entries:
            self.size -= self.entries.pop(key)[1]
        if value is None or size > CACHE_BYTES:
            return
        self.entries[key] = (value, size)
        self.size += size
        while len(self.entries) > MAX_ENTRIES or self.size > CACHE_BYTES:
            _, (_, evicted_size) = self.entries.popitem(last=False)
            self.size -= evicted_size


class WriteState:
    """Only the device owner can decide whether to skip a physical write."""

    def __init__(self):
        self.callbacks = []
        self.keys = {}
        self.incremental = frozenset()
        self.invalidates = set()
        self.owner = None
        self.values = _LRU()
        self.dirty = True

    def configure(self, name, access, bindings):
        """Protect action registers even in an over-broad incremental declaration."""
        keys = {address.split(".", 1)[1] for op, address in bindings if op == "write"}
        all_keys = {address.split(".", 1)[1] for _, address in bindings}
        for group in (access.incremental, access.always, access.invalidates):
            if isinstance(group, str):
                raise ValueError("Use an explicit sequence of keys")
        candidates = set(access.incremental)
        always = set(access.always) | set(access.triggers)
        barriers = set(access.invalidates)
        if candidates - keys or set(access.always) - keys or barriers - all_keys:
            raise ValueError("Unknown write policy key")
        incremental = set()
        for key in all_keys:
            parts = _parts(key)
            if key in barriers or parts & _RESET:
                self.invalidates.add(f"{name}.{key}")
            elif key in candidates and key not in always and not parts & _EVENTS:
                incremental.add(f"{name}.{key}")
        self.incremental = self.incremental.union(incremental)

    def clear(self, owner=None):
        """Invalidate all known device values, including state shared across aliases."""
        self.owner = owner
        self.dirty = True
        self.values = _LRU()

    def _array_state(self, address, original, old, force):
        """Return a reusable snapshot or None for an unchanged array."""
        if not force and old is original:
            return None
        frozen = isinstance(original, FrozenWaveform)
        value = original.array() if frozen else original
        if isinstance(old, FrozenWaveform):
            old = old.array()
        # Adopt an equal immutable buffer once so subsequent hits are O(1).
        immutable = frozen or (self.owner is not None and not value.flags.writeable)
        if not force and _numeric(old) and _same_array(old, value):
            if immutable:
                self.values.put(address, original, value.nbytes)
            return None
        if immutable or value.nbytes > CACHE_BYTES:
            return original, value.nbytes
        return value.copy(order="A"), value.nbytes

    def prepare(self, row, force):
        """Decide whether to skip, returning an unpublished cache entry on change."""
        op, address, value = row
        if address in self.invalidates:
            self.clear(self.owner)
        if self.dirty:
            # Cache maintenance belongs on the same thread as driver I/O.
            for invalidate in self.callbacks:
                invalidate()
            self.dirty = False
        if op != "write" or address not in self.incremental:
            return False, None
        old = self.values.get(address)
        if isinstance(value, FrozenWaveform) or _numeric(value):
            update = self._array_state(address, value, old, force)
            if update is None:
                return True, None
            saved, size = update
        else:
            size = 0
            key = self.keys.get(address)
            saved = _scalar(key(value) if key else value)
            if not force and saved is not None and isinstance(old, tuple) and old == saved:
                return True, None
        return False, (address, saved, size)

    def perform(self, row, call, force):
        """Commit the cache entry only after a successful driver call."""
        skip, entry = self.prepare(row, force)
        if skip:
            return True, None
        result = call()
        if entry is not None:
            self.values.put(*entry)
        return False, result


def _remember(rows, allowed):
    """Only ordinary state-setting scalar writes may use a positional shorthand."""
    return {
        i: row
        for i, row in enumerate(rows)
        if isinstance(row, list)
        and len(row) == 3
        and isinstance(row[0], str)
        and row[0] == "write"
        and isinstance(row[1], str)
        and row[1] in allowed
        and _scalar(row[2]) is not None
    }


class Sender:
    """Client-side cache for a single ordered stream of acknowledged messages."""

    def __init__(self, allowed):
        self.allowed = frozenset(allowed)
        self.waves = _LRU()
        self.previous = {}
        self.cold = True
        self.serial = 0

    def reset(self):
        """Require a fresh dictionary at both endpoints on the next transfer."""
        self.waves = _LRU()
        self.previous.clear()
        self.cold = True
        self.serial = 0

    def _wave(self, value):
        if isinstance(value, FrozenWaveform):
            key = value.key
            array = None
        else:
            array = value
            if not (array.flags.c_contiguous or array.flags.f_contiguous):
                array = np.ascontiguousarray(array)
            key = (*_layout(array), zlib.crc32(array.ravel(order="A")))
        candidate = self.waves.peek(key)
        if candidate is not None:
            token, snapshot = candidate
            if value is snapshot:
                self.waves.get(key)
                return "wave", (token, None)
            if array is None:
                array = value.array()
            # A collision must not change the eviction order at just one endpoint.
            saved = snapshot.array() if isinstance(snapshot, FrozenWaveform) else snapshot
            if not _same_array(saved, array):
                return "write", array
            if isinstance(value, FrozenWaveform):
                self.waves.put(key, (token, value), array.nbytes)
            else:
                self.waves.get(key)
            return "wave", (token, None)
        self.serial += 1
        if array is None:
            snapshot = value
            array = value.array()
        else:
            # Conversion of a strided source already produced an independent buffer.
            if array is value:
                array = array.copy(order="A")
            snapshot = array
        self.waves.put(key, (self.serial, snapshot), array.nbytes)
        return "wave", (self.serial, array)

    def prepare(self, rows, force):
        """Make one frame including misses. Reset on any failure before the next batch."""
        if force:
            self.reset()
        result = []
        current = _remember(rows, self.allowed)
        for i, row in enumerate(rows):
            op, address, value = row
            prior = self.previous.get(i)
            if (
                not force
                and i in current
                and prior is not None
                and prior[1] == address
                and _scalar(prior[2]) == _scalar(value)
            ):
                result.append(None)
            elif not force and op == "write" and _cacheable(value):
                tag, payload = self._wave(value)
                result.append([tag, address, payload])
            elif isinstance(value, FrozenWaveform):
                result.append([op, address, value.array()])
            else:
                result.append(row)
        message = [self.cold, force, result]
        self.cold = False
        self.previous = current
        return message


def _cacheable(value):
    if isinstance(value, FrozenWaveform):
        return len(value.data) <= CACHE_BYTES
    return _numeric(value) and MIN_WAVE_BYTES <= value.nbytes <= CACHE_BYTES


class Receiver:  # pylint: disable=too-few-public-methods
    """Resolve the complete logical command list before validation and execution."""

    def __init__(self):
        self.waves = _LRU()
        self.previous = {}

    def _wave(self, payload):
        token, array = payload
        if not isinstance(token, int) or isinstance(token, bool) or token < 1:
            raise ValueError("Invalid waveform handle")
        stored = self.waves.get(token)
        if array is None:
            if stored is None:
                raise ValueError("Missing cached waveform")
            return stored, True
        if stored is not None or not _numeric(array) or array.nbytes > CACHE_BYTES:
            raise ValueError("Invalid new waveform")
        self.waves.put(token, array, array.nbytes)
        return array, False

    def restore(self, message, allowed):
        """Expand omissions only from the last batch on this exact connection."""
        cold, force, rows = message
        if (
            not isinstance(cold, bool)
            or not isinstance(force, bool)
            or not isinstance(rows, list)
        ):
            raise ValueError("Invalid batch options")
        if force and not cold:
            raise ValueError("Forced writes require fresh state")
        if cold:
            self.waves = _LRU()
            self.previous = {}
        hits = reused = 0
        for i, row in enumerate(rows):
            if row is None:
                prior = self.previous.get(i)
                if force or prior is None or prior[1] not in allowed:
                    raise ValueError("Unconfirmed write reference")
                rows[i] = prior
                reused += 1
            elif isinstance(row, list) and len(row) == 3 and row[0] == "wave":
                array, hit = self._wave(row[2])
                hits += hit
                rows[i] = ["write", row[1], array]
        self.previous = _remember(rows, allowed)
        return rows, force, hits, reused
