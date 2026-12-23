"""Transaction boundaries and physical ownership across staged remote services."""

from contextlib import ExitStack, contextmanager
from threading import Barrier
from unittest.mock import Mock

import pytest

from qulab.device import (
    Access,
    DeviceGroup,
    DeviceManager,
    DeviceServer,
    ExecutionUnknown,
    InvalidBatch,
    Phase,
    RemoteDevices,
)


@contextmanager
def _services(*names):
    with ExitStack() as stack:
        peers = {}
        drivers = {}
        for name in names:
            manager = DeviceManager(name)
            driver = Mock()
            driver.read.return_value = name
            manager.register("d", driver, access=Access(reads=("value",), triggers=("fire",)))
            stack.enter_context(manager)
            server = stack.enter_context(DeviceServer(manager))
            peers[name] = RemoteDevices(*server.server_address, name=name)
            drivers[name] = driver
        yield peers, drivers


def test_ordering_replay_and_expiration():
    """No side effects during prepare, no replay and no cross-reservation progress."""
    with _services("x") as (peers, drivers):
        with peers["x"] as peer:
            stages = [[["trigger", "d.fire", None]], [["read", "d.value", None]]]
            with peer.reserve("first"):
                peer.prepare("first", "p1", stages)
                drivers["x"].trigger.assert_not_called()
                with pytest.raises(InvalidBatch, match="order"):
                    peer.advance("p1", 1)
                peer.prepare("first", "p2", stages)
                peer.advance("p2", 0)
                with pytest.raises(InvalidBatch, match="order"):
                    peer.advance("p2", 0)
                drivers["x"].trigger.assert_called_once()
                peer.prepare("first", "p3", stages)
            with peer.reserve("second"):
                with pytest.raises(InvalidBatch, match="prepared"):
                    peer.advance("p3", 0)
                with pytest.raises(InvalidBatch, match="reservation"):
                    peer.prepare("first", "p4", stages)
                with pytest.raises(ExecutionUnknown, match="Duplicate"):
                    peer.prepare("second", "p2", stages)
            drivers["x"].read.assert_not_called()


def test_parallel_preparation_and_result_assembly(monkeypatch):
    """All peer uploads are concurrent, including within an explicit lease."""
    with _services("a", "b", "c") as (peers, drivers):
        with DeviceGroup("set", peers) as group:
            gate = Barrier(3)
            original = RemoteDevices.prepare

            def prepare(*args, **kwargs):
                gate.wait(4)
                return original(*args, **kwargs)

            monkeypatch.setattr(RemoteDevices, "prepare", prepare)
            fire, read = Phase("fire", fence=True), Phase("read")
            for name in peers:
                fire.add(name, "trigger", "d.fire")
                read.add(name, "read", "d.value")
            with group.reserve("run"):
                reply = group.run_phases([fire, read], request_id="p1")
                assert reply.values == {f"{k}.d.value": k for k in peers}
                assert reply.commands == 6
                with pytest.raises(InvalidBatch, match="busy"):
                    with group.reserve("again"):
                        pytest.fail("nested reservation")
                for driver in drivers.values():
                    driver.trigger.assert_called_once_with("fire")


def test_reject_same_manager_twice():
    """Two TCP addresses for one manager cannot count as two resources."""
    with _services("a") as (peers, _):
        peers["b"] = RemoteDevices(*peers["a"].address)
        with pytest.raises(ValueError, match="same device manager"):
            with DeviceGroup("set", peers):
                pytest.fail("duplicate connection")
        with peers["a"] as peer:
            assert peer.describe()["run_id"] is None
