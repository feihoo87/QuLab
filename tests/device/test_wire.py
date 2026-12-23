"""Framing, resource bounds and NumPy storage layout."""

import socket
import struct
from time import monotonic

import msgpack
import numpy as np
import pytest

from qulab.device import DeviceManager, DeviceServer, RemoteDevices, _wire


@pytest.mark.parametrize(
    "source",
    [
        np.arange(8, dtype=">i4"),
        np.arange(20, dtype="f8")[::-3],
        np.asfortranarray(np.arange(60, dtype="c8").reshape(3, 4, 5)),
        np.empty((0, 12), dtype="f4"),
        np.array(1 + 3j),
        np.array([True, False]),
    ],
)
def test_layout(source):
    """The header stays small. Contiguous inputs and repeated references are borrowed."""
    packet = _wire.encode(
        "abc", "test", {"data": (source, source), "coef": [np.int32(4), 1 + 2j]}
    )
    assert len(packet.arrays) == 1 and len(packet.header) < 180
    if source.flags.c_contiguous or source.flags.f_contiguous:
        assert packet.arrays[0] is source
    left, right = socket.socketpair()
    with left, right:
        packet.send(left, monotonic() + 1)
        uid, op, reply, size = _wire.receive(right, monotonic() + 1)
    assert uid == "abc" and op == "test" and size == packet.size
    saved, other = reply["data"]
    assert reply["coef"] == [4, 1 + 2j] and other is saved
    assert saved.dtype == source.dtype and saved.shape == source.shape
    assert saved.tobytes() == source.tobytes()
    assert saved.flags.owndata and not saved.flags.writeable


def test_validation():
    """Arbitrary Python objects and unsafe array formats never enter a message."""
    for bad in [object(), np.array([None], dtype="O"), np.ma.array([1], mask=[True])]:
        with pytest.raises((ValueError, TypeError)):
            _wire.encode("x", "write", bad)
    with pytest.raises(ValueError):
        DeviceServer(DeviceManager(), "0.0.0.0")
    with pytest.raises(ValueError):
        RemoteDevices("192.0.2.1", 1)


@pytest.mark.parametrize(
    "desc", [["|O", [8], "C"], ["<i4", [-1], "F"], ["<c16", [1 << 26], "C"]]
)
def test_bounds(desc):
    """Reject the descriptor before attempting to read or allocate its array."""
    header = msgpack.packb(["x", "execute", [desc], [0, 0]])
    left, right = socket.socketpair()
    with left, right:
        left.sendall(struct.pack("!4sI", b"QLD1", len(header)) + header)
        with pytest.raises(ValueError):
            _wire.receive(right, monotonic() + 1)


def test_partial_frame():
    """A short numeric frame is never returned as a complete acquisition."""
    packet = _wire.encode("id", "ok", np.ones(1024))
    left, right = socket.socketpair()
    with left, right:
        left.sendall(packet.header + b"x")
        left.shutdown(socket.SHUT_WR)
        with pytest.raises(EOFError):
            _wire.receive(right, monotonic() + 1)


def test_many_channel_buffers():
    """Exercise partial scatter/gather transfers across several I/O vector windows."""
    from concurrent.futures import ThreadPoolExecutor  # pylint: disable=import-outside-toplevel

    arrays = [np.arange(8191 if i % 3 else 0, dtype=np.int32) + i for i in range(128)]
    packet = _wire.encode("large", "echo", arrays)
    left, right = socket.socketpair()
    with left, right, ThreadPoolExecutor(max_workers=1) as pool:
        left.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        deadline = monotonic() + 10
        sent = pool.submit(packet.send, left, deadline)
        _, _, values, size = _wire.receive(right, deadline)
        sent.result()
    assert size == packet.size and len(values) == len(arrays)
    for actual, expected in zip(values, arrays):
        np.testing.assert_array_equal(actual, expected)
        assert not actual.flags.writeable
