"""Offline benchmark. Run uv run python -m tests.device.benchmark from the project root."""

import argparse
import json
import statistics
import time

import msgpack
import numpy as np
from qlispc.commands import READ, WRITE
from qurpc import _wire

from qulab.device import (
    Access,
    DeviceManager,
    DeviceServer,
    FrozenWaveform,
    RemoteDevices,
)


class _Memory:
    """Replay byte views. One memory copy represents filling a fresh receive buffer."""

    def __init__(self, packet):
        self.parts = iter(
            [memoryview(packet.header)] + [memoryview(a).cast("B") for a in packet.arrays]
        )
        self.current = next(self.parts)

    def settimeout(self, _):
        """Only the transport loop observes deadlines."""

    def recv_into(self, dest):
        """Fill one decoder destination from memory."""
        if not self.current:
            self.current = next(self.parts)
        n = len(dest)
        dest[:] = self.current[:n]
        self.current = self.current[n:]
        return n


def _inline_codec(array):
    """Reproduce the previous two nested MessagePack frames for the complex64 baseline."""
    if array.dtype != np.complex64 or array.ndim != 1:
        raise ValueError("Expected the one-dimensional complex64 benchmark input")
    # Array extension 2, complex64 type 12, shape and Fortran-order flag.
    payload = msgpack.packb((12, array.shape, True, array.T.data), use_bin_type=True)
    frame = msgpack.packb(msgpack.ExtType(2, payload), use_bin_type=True)
    ext = msgpack.unpackb(frame, raw=False)
    kind, shape, transpose, data = msgpack.unpackb(ext.data, raw=False)
    if ext.code != 2 or kind != 12:
        raise ValueError("Unexpected MessagePack array type")
    result = np.ndarray(shape, dtype=np.complex64, buffer=data)
    return result.T if transpose else result


def _codec(array):
    packet = _wire.encode("bench", "echo", array)
    return _wire.receive(_Memory(packet), time.monotonic() + 30)[2]


class _Echo:
    """Return received arrays unmodified, no hardware, analysis or disk I/O."""

    def __init__(self):
        self.wave = None

    def open(self):
        """No external resources."""

    def close(self):
        """Release the array."""
        self.wave = None

    def write(self, _, data):
        """Store the incoming buffer."""
        self.wave = data

    def read(self, _):
        """Return the stored buffer."""
        return self.wave


def _measure(call, repeats):
    for _ in range(4):
        call()
    durations = []
    start = time.process_time_ns()
    for _ in range(repeats):
        before = time.perf_counter_ns()
        call()
        durations.append((time.perf_counter_ns() - before) / 1e6)
    cpu = (time.process_time_ns() - start) / repeats / 1e6
    return {
        "p50_ms": round(statistics.median(durations), 4),
        "p95_ms": round(float(np.percentile(durations, 95)), 4),
        "cpu_ms": round(cpu, 4),
    }


def _writes(remote, array, repeats):
    result = {}
    batch = [WRITE("echo.wave", array)]
    frozen = [WRITE("echo.wave", FrozenWaveform(array))]
    for name, commands, force in (
        ("full_write", batch, True),
        ("array_write", batch, False),
        ("frozen_write", frozen, False),
    ):
        result[name] = _measure(lambda c=commands, f=force: remote.execute(c, force=f), repeats)
        reply = remote.execute(commands, force=force)
        result[name].update(
            sent=remote.last_transfer.sent,
            hits=reply.waveform_hits,
            skipped=len(reply.skipped_writes),
        )
    return result


def _run(remote, array, repeats):
    batch = [WRITE("echo.wave", array), READ("echo.wave")]

    def inline():
        return _inline_codec(array)

    def framed():
        return _codec(array)

    def exchange():
        return remote.execute(batch, force=True).values["echo.wave"]

    result = {"nbytes": array.nbytes, "repeats": repeats}
    for name, call in (
        ("legacy_codec", inline),
        ("framed_codec", framed),
        ("tcp_echo", exchange),
    ):
        np.testing.assert_array_equal(call(), array)
        result[name] = _measure(call, repeats)
    transfer = remote.last_transfer
    result["echo_sent"] = transfer.sent
    result["echo_received"] = transfer.received
    result["echo_MiB_per_sec"] = round(
        2 * array.nbytes * 1000 / (2**20 * result["tcp_echo"]["p50_ms"]), 1
    )
    result.update(_writes(remote, array, repeats))
    ref = remote.upload(array)
    cached = [WRITE("echo.wave", ref)]
    result["cached_write"] = _measure(lambda: remote.execute(cached), repeats)
    result["cached_sent"] = remote.last_transfer.sent
    result["sum_read"] = _measure(
        lambda: remote.execute([READ("echo.wave")], sum_shots={"echo.wave": len(array)}),
        repeats,
    )
    result["sum_received"] = remote.last_transfer.received
    remote.release(ref)
    return result


def main():
    """Compare in-memory codecs and measure independent end-to-end localhost paths."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=50)
    options = parser.parse_args()
    manager = DeviceManager("benchmark")
    manager.register(
        "echo",
        _Echo(),
        access=Access(
            reads=("wave",), writes=("wave",), owned_reads=True, incremental=("wave",)
        ),
    )
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        group = [WRITE("echo.wave", n) for n in range(16)]
        print(
            json.dumps(
                {
                    "separate_16_writes": _measure(
                        lambda: [remote.execute([cmd]) for cmd in group], options.repeats
                    ),
                    "batched_16_writes": _measure(
                        lambda: remote.execute(group), options.repeats
                    ),
                }
            )
        )
        for size in (256, 65536, 1 << 20, 8 << 20):
            array = np.arange(size // 8, dtype=np.float32).astype(np.complex64)
            print(json.dumps(_run(remote, array, options.repeats)), flush=True)


if __name__ == "__main__":
    main()
