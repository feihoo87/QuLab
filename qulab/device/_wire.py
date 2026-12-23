"""QLD1 framing. Small MessagePack control tree followed by exact numeric buffers."""

from __future__ import annotations

import math
import socket
import struct
from dataclasses import dataclass
from time import monotonic

import msgpack
import numpy as np

_PREFIX = struct.Struct("!4sI")
_MAX_HEADER = 1 << 20
_MAX_ARRAYS = 1024
MAX_BYTES = 256 << 20
_DTYPES = {
    np.dtype(prefix + kind).str
    for prefix in ("<", ">")
    for kind in (
        "b1",
        "i1",
        "i2",
        "i4",
        "i8",
        "u1",
        "u2",
        "u4",
        "u8",
        "f2",
        "f4",
        "f8",
        "c8",
        "c16",
    )
}


@dataclass(frozen=True)
class BufferRef:
    """Opaque session-local handle. Only the server owning the buffer can resolve it."""

    token: str


def _integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _check_shape(dtype, shape, order):
    if (
        not isinstance(dtype, str)
        or dtype not in _DTYPES
        or order not in ("C", "F")
        or not isinstance(shape, (tuple, list))
        or len(shape) > 32
    ):
        raise ValueError("Invalid array descriptor")
    if any(not _integer(n) or not 0 <= n <= MAX_BYTES for n in shape):
        raise ValueError("Invalid array shape")
    if math.prod(max(n, 1) for n in shape) > MAX_BYTES:
        raise ValueError("Excessive array dimensions")
    return math.prod(shape) * np.dtype(dtype).itemsize


class _Encoder:  # pylint: disable=too-few-public-methods
    def __init__(self):
        self.arrays = []
        self.descriptors = []
        self.seen = {}
        self.size = 0

    def _array(self, value):
        key = id(value)
        if key not in self.seen:
            if (
                len(self.arrays) >= _MAX_ARRAYS
                or value.dtype.metadata
                or np.ma.isMaskedArray(value)
            ):
                raise ValueError("Unsupported array or too many buffers")
            order = "F" if value.flags.f_contiguous and not value.flags.c_contiguous else "C"
            desc = (value.dtype.str, value.shape, order)
            self.size += _check_shape(*desc)
            if self.size > MAX_BYTES:
                raise ValueError("Payload too large")
            self.seen[key] = len(self.arrays)
            self.descriptors.append(desc)
            if not (value.flags.c_contiguous or value.flags.f_contiguous):
                value = np.ascontiguousarray(value)
            self.arrays.append(value)
        return [0, self.seen[key]]

    def visit(self, x):
        """Represent containers by value and arrays by a bounded frame index."""
        if isinstance(x, np.ndarray):
            return self._array(x)
        if isinstance(x, np.generic):
            x = x.item()
        if x is None or type(x) in (bool, int, float, str, bytes):
            if isinstance(x, (str, bytes)) and len(x) > _MAX_HEADER:
                raise ValueError("Use a numeric array for bulk data")
            return x
        if isinstance(x, complex):
            return [1, x.real, x.imag]
        if isinstance(x, BufferRef):
            return [2, x.token]
        if isinstance(x, (tuple, list)):
            return [3 if isinstance(x, tuple) else 4, [self.visit(item) for item in x]]
        if isinstance(x, dict) and all(isinstance(k, str) for k in x):
            return {k: self.visit(v) for k, v in x.items()}
        raise TypeError(f"Unsupported device wire type {type(x).__name__}")


def _decode(node, arrays):
    if node is None or type(node) in (str, bytes, int, float, bool):
        return node
    if isinstance(node, dict) and all(isinstance(k, str) for k in node):
        return {k: _decode(v, arrays) for k, v in node.items()}
    if not isinstance(node, list) or len(node) < 2 or not _integer(node[0]):
        raise ValueError("Invalid payload")
    tag, value, *tail = node
    if tag == 1 and len(tail) == 1 and isinstance(value, float) and isinstance(tail[0], float):
        return complex(value, tail[0])
    if not tail:
        if tag == 0 and _integer(value) and 0 <= value < len(arrays):
            return arrays[value]
        if tag == 2 and isinstance(value, str):
            return BufferRef(value)
        if tag in (3, 4) and isinstance(value, list):
            items = [_decode(x, arrays) for x in value]
            return tuple(items) if tag == 3 else items
    raise ValueError("Invalid control tag or buffer reference")


def _bytes(array):
    # K order exposes either contiguous layout without a transpose or materialized bytes.
    return memoryview(array.ravel(order="K")).cast("B")


def _raw_socket(sock):
    # A subclass (notably SSLSocket) may transform bytes or enforce framing.
    return type(sock) is socket.socket  # pylint: disable=unidiomatic-typecheck


def _vectors(sock, buffers, deadline, *, send):
    """Gather/scatter a bounded set of views. Never bypass a TLS socket wrapper."""
    cursor = 0
    while cursor < len(buffers):
        _timeout(sock, deadline)
        views = buffers[cursor : cursor + 16]
        count = sock.sendmsg(views) if send else sock.recvmsg_into(views)[0]
        if not count:
            raise EOFError("Device connection closed")
        while count:
            view = buffers[cursor]
            if count < len(view):
                buffers[cursor] = view[count:]
                break
            count -= len(view)
            cursor += 1


@dataclass(frozen=True)
class Packet:
    """Own all borrowed buffers until synchronous sendall has returned."""

    header: bytes
    arrays: list

    @property
    def size(self):
        """Application bytes, including prefix and descriptors."""
        return len(self.header) + sum(a.nbytes for a in self.arrays)

    def send(self, sock, deadline):
        """Send the header and disjoint payloads without building a joined object."""
        if _raw_socket(sock) and hasattr(sock, "sendmsg") and self.arrays:
            views = [memoryview(self.header)]
            views.extend(_bytes(a) for a in self.arrays if a.nbytes)
            _vectors(sock, views, deadline, send=True)
            return
        _timeout(sock, deadline)
        sock.sendall(self.header)
        for array in self.arrays:
            if array.nbytes:
                _timeout(sock, deadline)
                sock.sendall(_bytes(array))


def encode(uid, operation, data):
    """Encode only metadata. Repeated references to one ndarray share a frame."""
    encoder = _Encoder()
    tree = encoder.visit(data)
    header = msgpack.packb([uid, operation, encoder.descriptors, tree], use_bin_type=True)
    if len(header) > _MAX_HEADER:
        raise ValueError("Control message too large")
    return Packet(_PREFIX.pack(b"QLD1", len(header)) + header, encoder.arrays)


def _timeout(sock, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Device I/O deadline exceeded")
    sock.settimeout(remaining)


def _fill(sock, buffer, deadline):
    view = memoryview(buffer)
    while view:
        _timeout(sock, deadline)
        count = sock.recv_into(view)
        if not count:
            raise EOFError("Device connection closed")
        view = view[count:]


def _header(sock, deadline):
    prefix = bytearray(_PREFIX.size)
    _fill(sock, prefix, deadline)
    magic, size = _PREFIX.unpack(prefix)
    if magic != b"QLD1" or not 0 < size <= _MAX_HEADER:
        raise ValueError("Invalid device frame")
    header = bytearray(size)
    _fill(sock, header, deadline)
    uid, op, descriptors, tree = msgpack.unpackb(header, raw=False, max_ext_len=0)
    if not isinstance(uid, str) or not 0 < len(uid) <= 160 or not isinstance(op, str):
        raise ValueError("Invalid message identity")
    if not isinstance(descriptors, list) or len(descriptors) > _MAX_ARRAYS:
        raise ValueError("Invalid descriptor count")
    return uid, op, descriptors, tree, size + len(prefix)


def receive(sock, deadline):
    """Read directly into the final arrays. Validate the total length before allocating."""
    uid, op, descriptors, tree, control = _header(sock, deadline)
    size = sum(_check_shape(*desc) for desc in descriptors)
    if size > MAX_BYTES:
        raise ValueError("Payload too large")
    arrays = [np.empty(shape, dtype=dtype, order=order) for dtype, shape, order in descriptors]
    if _raw_socket(sock) and hasattr(sock, "recvmsg_into") and len(arrays) > 1:
        _vectors(sock, [_bytes(a) for a in arrays if a.nbytes], deadline, send=False)
    else:
        for array in arrays:
            _fill(sock, _bytes(array), deadline)
    for array in arrays:
        array.setflags(write=False)
    return uid, op, _decode(tree, arrays), control + size
