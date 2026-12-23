from __future__ import annotations

import asyncio
import struct
from abc import ABC, abstractmethod


class BinaryPacket:

    HEADER = struct.Struct("<4sIII")

    @staticmethod
    def pack(channel: int, data: bytes):
        header = BinaryPacket.HEADER.pack(b"DATA", channel, len(data), 0)
        return header + data

    @staticmethod
    def unpack(packet):
        magic, ch, size, _ = (BinaryPacket.HEADER.unpack(packet[:16]))
        return (ch, packet[16:16 + size])


class BinaryChannel:

    def __init__(self, device):
        self.device = device
        self.clients = []

    async def send(self, channel, data):
        packet = BinaryPacket.pack(channel, data)

        for writer in self.clients:
            writer.write(packet)
            await writer.drain()

    async def receive(self, channel, data):
        await self.device.on_binary_data(channel, data)


class SCPIInstrument(ABC):

    def __init__(
        self,
        vendor="MyCompany",
        model="Device",
        serial="0001",
        firmware="1.0",
    ):
        self.vendor = vendor
        self.model = model
        self.serial = serial
        self.firmware = firmware

        # SCPI state
        self.error_queue = []

        self.running = False

        # binary data
        self.binary = BinaryChannel(self)

        self.commands = {}

        self.register_builtin()

    # -------------------------
    # command register
    # -------------------------
    def register(self, name, handler):
        self.commands[name.upper()] = handler

    # -------------------------
    # SCPI execute
    # -------------------------
    async def execute(self, command, binary=None):
        command = command.strip()
        key = command.split()[0]
        key = key.upper()
        handler = None

        for k, v in self.commands.items():
            if key.startswith(k):
                handler = v
                break

        if handler is None:
            self.error(-113, "Undefined header")
            return None

        try:
            return await handler(self, command, binary)
        except Exception as e:
            self.error(-200, str(e))

    # -------------------------
    # builtin SCPI
    # -------------------------

    def register_builtin(self):
        self.register("*IDN?", SCPIInstrument.idn)
        self.register("*RST", SCPIInstrument.reset_cmd)
        self.register("*OPC?", SCPIInstrument.opc)
        self.register(":SYST:ERR?", SCPIInstrument.error_query)

    async def idn(self, cmd, binary):
        return (f"{self.vendor},"
                f"{self.model},"
                f"{self.serial},"
                f"{self.firmware}")

    async def reset_cmd(self, cmd, binary):
        await self.reset()

    async def opc(self, cmd, binary):

        return "1"

    async def error_query(self, cmd, binary):
        if self.error_queue:
            return self.error_queue.pop(0)
        return ('0,"No error"')

    def error(self, code, msg):
        self.error_queue.append(f'{code},"{msg}"')

    @abstractmethod
    async def reset(self):
        pass


class DeviceServer:

    def __init__(self, device):
        self.device = device

    async def scpi_client(self, reader, writer):
        while True:
            line = await reader.readline()
            if not line:
                break
            result = await self.device.execute(line.decode())
            if result is not None:
                writer.write((str(result) + "\n").encode())
                await writer.drain()

    async def binary_client(self, reader, writer):
        self.device.binary.clients.append(writer)
        while True:
            header = await reader.readexactly(16)
            size = int.from_bytes(header[8:12], "little")
            data = await reader.readexactly(size)
            channel = int.from_bytes(header[4:8], "little")
            await self.device.binary.receive(channel, data)

    async def start(self):
        await asyncio.gather(
            asyncio.start_server(self.scpi_client, "0.0.0.0", 5025),
            asyncio.start_server(self.binary_client, "0.0.0.0", 6000))


if __name__ == "__main__":

    class AWG(SCPIInstrument):

        def __init__(self):
            super().__init__(
                vendor="ABC",
                model="AWG8",
            )
            self.channels = {1: {}, 2: {}, 3: {}, 4: {}}
            self.register(":CHAN", self.channel)
            self.register(":WAVE:UPLOAD", self.wave_upload)

        async def reset(self):
            self.channels.clear()

        async def channel(self, cmd, binary):
            print(cmd)

        async def wave_upload(self, cmd, binary):
            print("receive waveform", len(binary))
