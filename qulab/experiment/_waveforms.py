"""Translate sparse waveform programs to complete output states inside a scan."""

from contextlib import contextmanager
from uuid import uuid4

import numpy as np
from qlispc.commands import READ, SYNC, TRIG, WRITE

from qulab.device import DeviceGroup, ExecutionUnknown, InvalidBatch, Phase, RemoteDevices

# The Waveform contract accepts a short trace and clears the rest of the bank.
# Keep one immutable sample, irrespective of the previous trace's type or length.
_ZERO = np.frombuffer(bytes(4), dtype=np.float32)
_COMMITS = (".CH1.CommitWaveforms", ".CH1.BeginWaveformBatch")


def _actions(devices):
    if isinstance(devices, DeviceGroup):
        return {
            (op, f"{alias}.{address}")
            for alias, info in devices.info.items()
            for op, address in info["actions"]
        }
    info = devices.initial_info if isinstance(devices, RemoteDevices) else devices.describe()
    return {tuple(action) for action in info["actions"]}


def _commit(actions, device):
    for suffix in _COMMITS:
        address = device + suffix
        if ("trigger", address) in actions:
            return TRIG(address)
        if ("write", address) in actions:
            return WRITE(address, 0)
    return None


def _clear_group(group, writes, commits, uid):
    # A normal cluster acquisition requires a master trigger. Cleanup must never
    # arm or fire. Use the existing parallel lanes and one global commit barrier.
    phases = []
    for name, batch in (("zero", writes), ("commit", commits)):
        if batch:
            phase = Phase(name)
            for cmd in batch:
                alias, address = cmd.address.split(".", 1)
                if isinstance(cmd, WRITE):
                    phase.add(alias, "write", address, cmd.value)
                else:
                    phase.add(alias, "trigger", address)
            phases.append(phase)
    return group.run_phases(phases, request_id=uid)


class ScanOutputs:
    """Track confirmed waveform presence for one exclusive device reservation."""

    def __init__(self, devices):
        self.devices = devices
        actions = _actions(devices)
        self.ports = {
            address: address.rsplit(".", 2)[0]
            for op, address in actions
            if op == "write" and address.endswith(".Waveform")
        }
        self.commits = {
            device: cmd
            for device in sorted(set(self.ports.values()))
            if (cmd := _commit(actions, device)) is not None
        }
        # A previous controller may have left any accessible port active.
        self.active = set(self.ports)
        self.started = False

    def _fill(self, commands, current, missing):
        if not missing:
            return commands
        zeros = tuple(WRITE(address, _ZERO) for address in missing)
        # Only synthesize commits for devices with no explicit waveform. Keep
        # validation of the program's own writes and commit order intact.
        pending = {self.ports[address] for address in missing}
        pending.difference_update(self.ports[address] for address in current)
        boundary = len(commands)
        for index, cmd in enumerate(commands):
            if isinstance(cmd, (WRITE, TRIG)) and cmd.address.endswith(_COMMITS):
                pending.discard(cmd.address.rsplit(".", 2)[0])
                boundary = min(boundary, index)
            elif isinstance(cmd, (READ, SYNC, TRIG)) or (
                isinstance(cmd, WRITE)
                and cmd.address.endswith((".StartCapture", ".TRIG", ".GenerateTrig"))
            ):
                boundary = min(boundary, index)
        extra = tuple(cmd for dev, cmd in self.commits.items() if dev in pending)
        if not extra:
            return zeros + commands
        return zeros + commands[:boundary] + extra + commands[boundary:]

    @contextmanager
    def point(self, commands):
        """Only confirmed attempts advance the set of active ports."""
        current = {
            cmd.address
            for cmd in commands
            if isinstance(cmd, WRITE) and cmd.address in self.ports
        }
        missing = sorted(self.active - current)
        batch = self._fill(commands, current, missing)
        try:
            yield batch, missing
        except InvalidBatch:
            # No physical calls. A retry must still perform this transition.
            raise
        except BaseException:
            self.started = True
            raise
        self.started = True
        self.active = current

    def clear(self):
        """Clear every writable waveform, still holding the original reservation."""
        if not self.started or not self.ports:
            return
        writes = tuple(WRITE(address, _ZERO) for address in sorted(self.ports))
        commits = tuple(self.commits.values())
        uid = uuid4().hex
        if isinstance(self.devices, DeviceGroup):
            reply = _clear_group(self.devices, writes, commits, uid)
        else:
            reply = self.devices.execute(writes + commits, request_id=uid)
        if reply.request_id != uid:
            raise ExecutionUnknown("Unconfirmed waveform cleanup identity")
