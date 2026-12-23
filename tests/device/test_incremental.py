"""Synthetic device traces for independent transport and physical write policies."""

import numpy as np
import pytest
from qlispc.commands import READ, SYNC, TRIG, WRITE
from qurpc import _cache

from qulab.experiment import Archive, Axis, ConfigStore, DeviceBackend, Experiment, Lab, record
from qulab.device import (
    Access,
    DeviceManager,
    DeviceServer,
    ExecutionUnknown,
    FrozenWaveform,
    InvalidBatch,
    RemoteDevices,
)


class _Trace:
    """Remember every driver call, including actions expressed as ordinary writes."""

    def __init__(self):
        self.events = []
        self.wave = None

    def open(self):
        """No external resources."""

    def close(self):
        """No external resources."""

    def write(self, key, value):
        """Record scalar and waveform writes in physical order."""
        self.events.append(key)
        if key == "wave":
            self.wave = value.copy()

    def trigger(self, key):
        """Simulate a fault after a trigger has taken effect."""
        self.events.append(key)
        if key == "fault":
            raise RuntimeError("lost acknowledgement")

    def read(self, key):
        """Expose the number of successful arm writes for this acquisition."""
        self.events.append(key)
        return np.array([self.events.count("CH1.StartCapture")])


def _setup():
    driver = _Trace()
    manager = DeviceManager()
    keys = ("gain", "wave", "CH1.StartCapture", "Trigger", "Pulse", "Reset", "Mode", "fire")
    manager.register(
        "d",
        driver,
        access=Access(
            reads=("iq",),
            writes=keys + ("unlisted",),
            triggers=("fire", "fault"),
            incremental=keys,
            always=("Pulse",),
            invalidates=("Mode",),
        ),
    )
    return manager, driver


@pytest.fixture(name="rig", params=[False, True], ids=["local", "tcp"])
def fixture_rig(request):
    """Apply identical checks to the local worker and a persistent loopback session."""
    manager, driver = _setup()
    with manager:
        if request.param:
            with (
                DeviceServer(manager) as server,
                RemoteDevices(*server.server_address) as remote,
            ):
                yield remote, driver
        else:
            yield manager, driver


def test_actions_and_order(rig):
    """Even an overly broad allowlist must not suppress arming or firing."""
    target, driver = rig
    assert target.describe()["incremental"] == ("d.gain", "d.wave")
    actions = ["CH1.StartCapture", "Trigger", "Pulse", "fire", "unlisted", "CH1.StartCapture"]
    batch = [
        WRITE("d.gain", 0),
        *(WRITE("d." + key, 1) for key in actions),
        SYNC(),
        TRIG("d.fire"),
        READ("d.iq"),
    ]
    first = target.execute(batch)
    second = target.execute(batch)
    assert not first.skipped_writes and second.skipped_writes == ("d.gain",)
    assert second.commands == len(batch)
    assert first.values["d.iq"][0] == 2 and second.values["d.iq"][0] == 4
    assert driver.events == ["gain"] + (actions + ["fire", "iq"]) * 2
    assert second.reused_writes == int(isinstance(target, RemoteDevices))


def test_transition_and_invalidation(rig):
    """Compare against the most recent successful value at that exact position."""
    target, driver = rig
    gain = WRITE("d.gain", 1)
    batch = [gain, WRITE("d.gain", 2), gain, gain]
    assert target.execute(batch).skipped_writes == ("d.gain",)
    assert target.execute(batch).skipped_writes == ("d.gain",) * 2
    assert driver.events == ["gain"] * 5
    for key in ("Reset", "Mode"):
        assert target.execute([gain, WRITE("d." + key, 1), gain]).skipped_writes == ("d.gain",)
        assert driver.events[-2:] == [key, "gain"]
    assert not target.execute([gain, gain], force=True).skipped_writes
    assert driver.events[-2:] == ["gain", "gain"]
    target.invalidate()
    assert not target.execute([gain]).skipped_writes
    assert target.execute([gain]).skipped_writes


def test_failure_and_validation(rig):
    """No partial execution on preflight failure, no cached hardware state after a fault."""
    target, driver = rig
    gain = WRITE("d.gain", 12)
    target.execute([gain])
    with pytest.raises(InvalidBatch):
        target.execute([gain, TRIG("d.fire"), WRITE("d.unknown", 2)])
    assert driver.events == ["gain"]
    with pytest.raises(ExecutionUnknown, match="command 1"):
        target.execute([WRITE("d.gain", 3), TRIG("d.fault"), TRIG("d.fire")])
    assert not target.execute([WRITE("d.gain", 3)]).skipped_writes
    assert driver.events == ["gain", "gain", "fault", "gain"]


def test_exact_values(rig):
    """Signed zero, scalar types and opaque values cannot collapse into one write."""
    target, driver = rig
    for value in (False, 0, 0.0, -0.0, -0.0, [0], [0], -0.0):
        target.execute([WRITE("d.gain", value)])
    assert driver.events == ["gain"] * 7


def test_mutation_and_layout(rig):
    """Use content snapshots even for a mutable source, a slice and a different layout."""
    target, driver = rig

    def write(array):
        return target.execute([WRITE("d.wave", array)])

    array = np.arange(4096, dtype=">f4").reshape(64, 64).T[::2, :]
    frozen = FrozenWaveform(array)
    assert not frozen.array().flags.writeable
    assert not write(array).skipped_writes
    assert write(array.copy()).skipped_writes
    array[0, 0] = -0.0
    assert not write(array).skipped_writes
    assert np.signbit(driver.wave[0, 0])
    restored = write(frozen)
    assert not restored.skipped_writes and not np.signbit(driver.wave[0, 0])
    if isinstance(target, RemoteDevices):
        assert restored.waveform_hits == 1 and target.last_transfer.sent < 256
    assert write(frozen).skipped_writes
    for other in (
        frozen.array().copy(order="F"),
        frozen.array(),
        frozen.array().reshape(-1),
        frozen.array().view(">i4").reshape(-1),
    ):
        assert not write(other).skipped_writes
        np.testing.assert_array_equal(driver.wave, other)


def test_default_always_writes():
    """Automatic data reuse does not imply that a driver register is idempotent."""
    driver = _Trace()
    manager = DeviceManager()
    manager.register("d", driver, access=Access(writes=("wave",)))
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        array = np.arange(8192)
        batch = [WRITE("d.wave", array)]
        assert not remote.execute(batch).waveform_hits
        assert remote.last_transfer.sent > array.nbytes
        assert remote.execute(batch).waveform_hits == 1
        assert remote.last_transfer.sent < 256
        assert not remote.execute(batch, force=True).waveform_hits
        assert remote.last_transfer.sent > array.nbytes
        assert driver.events == ["wave"] * 3


def test_switch_session_and_reopen():
    """Per-connection dictionary hits cannot authorize skipping physical writes."""
    manager, driver = _setup()
    array = np.arange(8192)
    batch = [WRITE("d.gain", 1), WRITE("d.wave", array)]
    with manager, DeviceServer(manager) as server:
        client = RemoteDevices(*server.server_address)
        with client, RemoteDevices(*server.server_address) as other:
            client.execute(batch)
            assert len(client.execute(batch).skipped_writes) == 2
            assert not other.execute([WRITE("d.gain", 2)]).skipped_writes
            reply = client.execute(batch)
            assert reply.reused_writes == reply.waveform_hits == 1
            assert not reply.skipped_writes and driver.events[-2:] == ["gain", "wave"]
            assert not manager.execute(batch).skipped_writes
            assert not client.execute(batch).skipped_writes
        with client:
            reply = client.execute(batch)
            assert not reply.waveform_hits and not reply.skipped_writes
        manager.execute(batch)
    with manager:
        assert not manager.execute(batch).skipped_writes


def test_eviction_and_collision(monkeypatch):
    """Even equal fingerprints cannot hide sample changes or perturb eviction order."""
    manager, driver = _setup()
    monkeypatch.setattr(_cache, "MAX_ENTRIES", 2)
    monkeypatch.setattr(_cache.zlib, "crc32", lambda _: 0)
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        first, second, third = (np.arange(n) for n in (1024, 1025, 1026))
        for array, hits in (
            (first, 0),
            (second, 0),
            (first + 1, 0),
            (third, 0),
            (second, 1),
            (first, 0),
        ):
            reply = remote.execute([WRITE("d.wave", array)])
            np.testing.assert_array_equal(driver.wave, array)
            assert reply.waveform_hits == hits


def test_byte_limit(monkeypatch):
    """Oversize arrays bypass both caches without leaving a stale register value."""
    monkeypatch.setattr(_cache, "CACHE_BYTES", 8192)
    manager, driver = _setup()
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        first = np.arange(4096, dtype="u1")
        second = np.arange(4097, dtype="u1")
        large = np.arange(8193, dtype="u1")
        for array in (first, second, first, large, large, first):
            result = remote.execute([WRITE("d.wave", array)])
            assert not result.skipped_writes
            assert result.waveform_hits == int(array is first and len(driver.events) == 6)
        assert driver.events == ["wave"] * 6


def test_unconfirmed_and_missing_references():
    """A malformed delta must never execute a preceding trigger."""
    manager, driver = _setup()
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        batch = [WRITE("d.wave", np.arange(8192)), TRIG("d.fire")]
        remote.execute(batch)
        for last in (None, ["wave", "d.wave", (77, None)]):
            with pytest.raises(InvalidBatch):
                remote._exchange(  # pylint: disable=protected-access
                    "delta", [False, False, [["trigger", "d.fire", None], last]], "bad"
                )
        assert driver.events == ["wave", "fire"]
        with pytest.raises(InvalidBatch):
            remote.execute(batch)
        assert driver.events == ["wave", "fire"]
        assert not remote.execute(batch).waveform_hits


def test_fixed_wave_hot_path(monkeypatch):
    """After warmup a frozen waveform must not read the sample bytes again."""
    manager, _ = _setup()
    array = np.arange(8192)
    frozen = FrozenWaveform(array)
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        remote.execute([WRITE("d.wave", array)], force=True)
        remote.execute([WRITE("d.wave", array)])
        batch = [WRITE("d.wave", frozen)]
        remote.execute(batch)
        monkeypatch.setattr(_cache.zlib, "crc32", lambda _: pytest.fail("rehash"))
        monkeypatch.setattr(np, "array_equal", lambda *_: pytest.fail("rescan"))
        reply = remote.execute(batch)
        assert reply.waveform_hits == 1 and reply.skipped_writes == ("d.wave",)


def test_policy_validation():
    """Invalid declarations cannot turn a registration into a partial policy."""
    manager = DeviceManager()
    for bad in ("wave", ("unknown",)):
        with pytest.raises(ValueError):
            manager.register("d", _Trace(), access=Access(writes=("wave",), incremental=bad))
    assert not manager.devices and not manager.incremental
    with pytest.raises(TypeError):
        FrozenWaveform(np.array([object()]))


def test_archive_evidence(tmp_path):
    """Record logical counts and actual savings separately for each synthetic point."""
    manager, driver = _setup()
    frozen = FrozenWaveform(np.arange(4096))

    def build(_):
        return [
            WRITE("d.wave", frozen),
            WRITE("d.gain", 1),
            WRITE("d.CH1.StartCapture", 1),
            TRIG("d.fire"),
            READ("d.iq"),
        ]

    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        backend = DeviceBackend(remote, {"probe": build}, version="1")
        lab = Lab(ConfigStore({}), backend, Archive(tmp_path))
        exp = Experiment(
            name="test",
            program="probe",
            shots=1,
            axes=(Axis("x", [0, 1]),),
            outputs={"iq": record("d.iq")},
        )
        run = lab.run(exp)
        assert run.execution_status == "completed"
        evidence = run.evidence(1)["evidence"]
        assert evidence["commands"] == 5
        assert list(evidence["skipped_writes"]) == ["d.wave", "d.gain"]
        assert evidence["waveform_hits"] == evidence["reused_writes"] == 1
        assert driver.events.count("CH1.StartCapture") == driver.events.count("fire") == 2
        np.testing.assert_array_equal(run.data["iq"].values.ravel(), [1, 2])
