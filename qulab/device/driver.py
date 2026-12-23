"""Channel-aware driver declarations and a single-thread I/O lifecycle."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from threading import get_ident
from types import MappingProxyType


@dataclass(frozen=True)
class Quantity:  # pylint: disable=too-many-instance-attributes
    """A named operation. Channels are positive numbers or explicit names.

    Empty channels select a device-wide key. Integer 1 maps to CH1, while a
    named channel such as M1 is used literally.

    Actions may accept both TRIG and WRITE. A validator is a pure check
    that raises ValueError or TypeError before any device I/O.
    """

    name: str
    channels: tuple[int | str, ...] = ()
    unit: str = ""
    readable: bool = False
    writable: bool = False
    action: bool = False
    incremental: bool = False
    invalidates: bool = False
    validate: Callable | None = None
    # For structured state, return the exact immutable scalar/bytes representation.
    cache_key: Callable | None = None

    def __post_init__(self):
        if not self.name.isidentifier() or not (self.readable or self.writable or self.action):
            raise ValueError("Expected a named operation")
        if self.incremental and (self.action or self.invalidates or not self.writable):
            raise ValueError("Only ordinary state writes can be incremental")
        if self.cache_key is not None and (
            not self.incremental or not callable(self.cache_key)
        ):
            raise ValueError("A cache key requires an incremental state quantity")
        if self.validate is not None and (not self.writable or not callable(self.validate)):
            raise ValueError("Expected a write validator")
        if isinstance(self.channels, (str, bytes)):
            raise ValueError("Pass a sequence of channel names or numbers")
        channels = tuple(self.channels)
        for channel in channels:
            if isinstance(channel, str) and channel.isidentifier():
                continue
            if isinstance(channel, bool) or not isinstance(channel, int) or channel < 1:
                raise ValueError("Expected a positive integer or a single channel name")
        object.__setattr__(self, "channels", channels)


class Driver(ABC):
    """One thread owns the entire connection, including cleanup after a failed open."""

    owned_reads = False

    def __init__(self, quantities):
        mapping = {}
        for item in quantities:
            for channel in item.channels or (None,):
                key = item.name
                if channel is not None:
                    label = channel if isinstance(channel, str) else f"CH{channel}"
                    key = f"{label}.{key}"
                if key in mapping:
                    raise ValueError(f"Duplicate quantity {key}")
                mapping[key] = (item, channel)
        self.quantities = MappingProxyType(mapping)
        self._owner = None

    @abstractmethod
    def connect(self):
        """Acquire resources. Constructors must not open hardware."""

    @abstractmethod
    def disconnect(self):
        """Release resources, including any left by a partial connect."""

    def batch_executor(self, operation, key):
        """Opt in to a shared execute_batch backend for independent validated keys.

        The owner dispatches one contiguous read or write window and waits for it.
        Backends must serialize shared resources and drain all work before returning.
        Ordinary drivers retain single-threaded read/write calls.
        """
        del operation, key

    def invalidate(self):
        """Forget optional device-side caches. Never issue actions or retry writes."""

    def open(self):
        """Connect on the owning thread."""
        if self._owner is not None:
            raise RuntimeError("Driver already open")
        self._owner = get_ident()
        try:
            self.connect()
        except BaseException:
            self.close()
            raise
        return self

    def _check(self):
        if self._owner != get_ident():
            raise RuntimeError("Driver closed or accessed outside its owner thread")

    def close(self):
        """Close once on the owner thread."""
        if self._owner is not None:
            self._check()
            self.disconnect()
            self._owner = None

    __enter__ = open

    def __exit__(self, *exc):
        self.close()

    def read(self, key):
        """Read a declared quantity by its concrete key."""
        self._check()
        quantity, channel = self.quantities[key]
        if not quantity.readable:
            raise ValueError(f"Not readable: {key}")
        return self.read_value(quantity.name, channel)

    def write(self, key, value):
        """Check and write a declared quantity."""
        self._check()
        quantity, channel = self.quantities[key]
        if not quantity.writable:
            raise ValueError(f"Not writable: {key}")
        if quantity.validate:
            quantity.validate(value)
        return self.write_value(quantity.name, channel, value)

    def trigger(self, key):
        """Execute a declared action without a payload."""
        self._check()
        quantity, channel = self.quantities[key]
        if not quantity.action:
            raise ValueError(f"Not an action: {key}")
        return self.write_value(quantity.name, channel, None)

    def read_value(self, name, channel):
        """Implement a hardware read. Preserve the shot axis for acquisition data."""
        raise NotImplementedError(name)

    def write_value(self, name, channel, value):
        """Implement one complete physical transaction for a write or action."""
        raise NotImplementedError(name)
