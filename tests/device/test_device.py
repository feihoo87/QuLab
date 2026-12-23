"""End-to-end device batches, transport buffers and experiment attempt semantics."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident

import numpy as np
import pytest
from qlispc.commands import PUSH, READ, SYNC, TRIG, WRITE

from qulab.experiment import (
    Archive,
    Axis,
    ConfigStore,
    DeviceBackend,
    Experiment,
    Lab,
    mean,
    record,
    total,
    Rejected,
)
from qulab.device import (
    Access,
    DeviceManager,
    DeviceServer,
    ExecutionUnknown,
    InvalidBatch,
    RemoteDevices,
)


class _Instrument:
    """A reusable ADC buffer and a trigger whose acknowledgement may get lost."""

    def __init__(self, events):
        self.events = events
        self.threads = set()
        self.buffer = np.zeros(8, dtype=np.complex64)
        self.entered = Event()
        self.proceed = Event()
        self.proceed.set()
        self.wave = None

    def _event(self, event):
        self.threads.add(get_ident())
        self.events.append(event)

    def open(self):
        """Record open order."""
        self._event("open")

    def close(self):
        """Record close order."""
        self._event("close")

    def write(self, key, value):
        """Remember the last supplied buffer."""
        self._event(key)
        self.wave = value

    def trigger(self, key):
        """Signal the trigger before waiting for a simulated acknowledgement."""
        self._event(key)
        self.entered.set()
        if not self.proceed.wait(3):
            raise TimeoutError
        if key == "fault":
            raise InvalidBatch("driver exception after trigger")

    def read(self, key):
        """Reuse a single mutable IQ array."""
        self._event(key)
        if key == "echo":
            return self.wave
        self.buffer[:] = 1j if key == "iq" else 2
        return self.buffer


def _setup():
    inst = _Instrument([])
    manager = DeviceManager("rig")
    access = Access(reads=("iq", "other", "echo"), writes=("wave",), triggers=("fire", "fault"))
    manager.register("adc", inst, access=access)
    return manager, inst


def test_rollback():
    """A failed open releases the failing driver and all prior devices in reverse order."""
    events = []

    class Broken(_Instrument):
        """Driver failing during initialization."""

        def open(self):
            self._event("broken")
            raise OSError("failed")

        def close(self):
            self._event("cleaned")

    manager = DeviceManager()
    manager.register("a", _Instrument(events), access=Access(reads=("iq",)))
    manager.register("b", Broken(events), access=Access(reads=("iq",)))
    with pytest.raises(OSError):
        manager.open()
    assert events == ["open", "broken", "cleaned", "close"]


@pytest.mark.parametrize("network", [False, True])
def test_order_and_replay(network):
    """Preflight the entire batch, protect borrowed results and suppress duplicate triggers."""
    manager, inst = _setup()
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        target = remote if network else manager
        assert target.devices == ("adc",)
        assert target.describe() == manager.describe()
        for bad in (READ("x"), SYNC(-1), SYNC(float("nan")), PUSH()):
            with pytest.raises(InvalidBatch):
                target.execute([TRIG("adc.fire"), bad])
        with pytest.raises(InvalidBatch):
            target.execute([TRIG("adc.fire"), READ("adc.iq"), READ("adc.iq")])
        assert inst.events == ["open"]
        batch = [
            WRITE("adc.wave", np.arange(20)),
            SYNC(),
            TRIG("adc.fire"),
            READ("adc.iq"),
            READ("adc.other"),
        ]
        reply = target.execute(batch, request_id="one")
        np.testing.assert_equal(reply.values["adc.iq"], np.full(8, 1j))
        np.testing.assert_equal(reply.values["adc.other"], np.full(8, 2))
        with pytest.raises(ExecutionUnknown, match="Duplicate"):
            target.execute(batch, request_id="one")
        with pytest.raises(ExecutionUnknown, match="command 0"):
            target.execute([TRIG("adc.fault"), READ("adc.iq")])
        assert inst.events == ["open", "wave", "fire", "iq", "other", "fault"]
    assert inst.events[-1] == "close" and len(inst.threads) == 1


def test_buffers():
    """Reuse handles across points, never across sessions. Sending values remains explicit."""
    manager, inst = _setup()
    with manager, DeviceServer(manager) as server:
        with pytest.raises(ValueError, match="Unexpected"):
            with RemoteDevices(*server.server_address, name="other"):
                pytest.fail("Wrong target")
        with RemoteDevices(*server.server_address, name="rig") as remote:
            wave = np.arange(65536, dtype=">f4")
            ref = remote.upload(wave)
            assert remote.last_transfer.sent > wave.nbytes
            wave[:] = 0
            batch = [WRITE("adc.wave", ref), READ("adc.echo")]
            for _ in range(3):
                response = remote.execute(batch)
                assert remote.last_transfer.sent < 512
                assert remote.last_transfer.received > wave.nbytes
                assert response.values["adc.echo"][-1] == 65535
            with RemoteDevices(*server.server_address) as another:
                with pytest.raises(InvalidBatch):
                    another.execute(batch)
            remote.release(ref)
            with pytest.raises(InvalidBatch):
                remote.execute(batch)
            assert inst.events.count("wave") == 3


def test_concurrent_remote_busy():
    """Never queue a second client's trigger behind an active acquisition."""
    manager, inst = _setup()
    inst.proceed.clear()
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as first,
    ):
        with RemoteDevices(*server.server_address) as second, ThreadPoolExecutor(1) as pool:
            active = pool.submit(first.execute, [TRIG("adc.fire")])
            try:
                assert inst.entered.wait(2)
                with pytest.raises(InvalidBatch, match="busy"):
                    second.execute([TRIG("adc.fire")])
            finally:
                inst.proceed.set()
            active.result(timeout=2)
            assert inst.events.count("fire") == 1


def _lab(tmp_path, target, trigger="fire"):
    def build(step):
        return [WRITE("adc.wave", step.point.step_id), TRIG("adc." + trigger), READ("adc.iq")]

    lab = Lab(
        ConfigStore({}),
        DeviceBackend(target, {"probe": build}, version="v1"),
        Archive(tmp_path),
    )
    exp = Experiment(
        name="iq",
        program="probe",
        shots=8,
        axes=(Axis("x", [1, 2]),),
        outputs={"raw": record("adc.iq"), "average": mean("adc.iq")},
    )
    return lab, exp


def test_archive(tmp_path):
    """One remote read serves two collectors and carries the original attempt ID."""
    manager, inst = _setup()
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as target,
    ):
        lab, exp = _lab(tmp_path, target)
        plan = lab.prepare(exp)
        assert inst.events == ["open"]
        run = lab.run(plan, machine="rig", sample="test")
        assert run.execution_status == "completed"
        assert inst.events.count("iq") == 2 and inst.events.count("fire") == 2
        evidence = run.evidence(1)["evidence"]
        assert evidence["request_id"] == run.id + ":1:0"
        assert evidence["commands"] == 3
    archived = Archive(tmp_path, read_only=True).open(run.id)
    assert archived.dataset.sample == "test"
    np.testing.assert_equal(archived.data["raw"].values, np.full((2, 8), 1j))
    np.testing.assert_equal(archived.data["average"].values, np.full(2, 1j))


@pytest.mark.parametrize("lost", [False, True])
def test_no_auto_replay(tmp_path, lost):
    """Neither a lost response nor a driver raising InvalidBatch is safe to repeat."""
    manager, inst = _setup()
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as target,
    ):
        if lost:
            inst.proceed.clear()
            target.timeout = 0.15
        lab, exp = _lab(tmp_path, target, "fire" if lost else "fault")
        try:
            run = lab.run(exp, retries=3)
            assert inst.entered.is_set()
            assert run.execution_status == "unknown" and len(run.attempts()) == 1
            assert run.attempts()[0]["status"] == "unknown"
            if lost:
                with pytest.raises(ExecutionUnknown, match="No active"):
                    target.execute([TRIG("adc.fire")])
        finally:
            inst.proceed.set()
        assert len(inst.events) == 3


@pytest.mark.parametrize("raw", [False, True])
def test_reduce_before_transfer(tmp_path, raw):
    """Mean and sum share one acquisition. A raw output keeps all shots on the wire."""
    manager, inst = _setup()
    source = (np.arange(32768).reshape(-1, 2) + 2j).astype("c8")

    def acquire(_):
        return [WRITE("adc.wave", source), TRIG("adc.fire"), READ("adc.echo")]

    outputs = {"mean": mean("adc.echo", "ch"), "sum": total("adc.echo", "ch")}
    if raw:
        outputs["shots"] = record("adc.echo", "ch")
    exp = Experiment(
        name="iq",
        program="collect",
        shots=len(source),
        coords=(Axis("ch", [0, 1]),),
        outputs=outputs,
    )
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as target,
    ):
        backend = DeviceBackend(target, {"collect": acquire}, version="2", reduce_shots=True)
        run = Lab(ConfigStore({}), backend, Archive(tmp_path)).run(exp)
        assert run.execution_status == "completed"
        np.testing.assert_equal(run.data["mean"].n_valid, [len(source)] * 2)
        np.testing.assert_equal(run.data["sum"].values, source.sum(axis=0))
        np.testing.assert_equal(
            run.data["mean"].values, source.sum(axis=0) / np.uint64(len(source))
        )
        assert inst.events.count("echo") == 1
        if raw:
            assert target.last_transfer.received > source.nbytes
            np.testing.assert_equal(run.data["shots"].values, source)
        else:
            assert target.last_transfer.received < 256
            assert run.evidence(0)["evidence"]["summed_at_device"] == ["adc.echo"]


def test_decoder_cannot_retry_trigger(tmp_path):
    """A decoder cannot classify a completed acquisition as a retryable rejection."""

    def decode(_step, _values):
        raise Rejected("too late")

    manager, inst = _setup()
    with manager:
        backend = DeviceBackend(
            manager,
            {"p": lambda _: [TRIG("adc.fire"), READ("adc.iq")]},
            version="v1",
            decode=decode,
        )
        exp = Experiment(name="iq", program="p", shots=8, outputs={"iq": record("iq")})
        run = Lab(ConfigStore({}), backend, Archive(tmp_path)).run(exp, retries=2)
        assert run.execution_status == "unknown" and inst.events.count("fire") == 1


def test_failed_preflight_and_late_encode():
    """Reject unserializable writes locally and never repeat a failed response."""
    manager, inst = _setup()
    with (
        manager,
        DeviceServer(manager) as server,
        RemoteDevices(*server.server_address) as remote,
    ):
        with pytest.raises(InvalidBatch):
            remote.execute([TRIG("adc.fire"), WRITE("adc.wave", object())])
        assert inst.events == ["open"]
        inst.wave = object()
        with pytest.raises(ExecutionUnknown):
            remote.execute([TRIG("adc.fire"), READ("adc.echo")], request_id="bad")
        with pytest.raises(ExecutionUnknown, match="Duplicate"):
            remote.execute([TRIG("adc.fire")], request_id="bad")
        assert inst.events == ["open", "fire", "echo"]
