import asyncio

from mbot2 import protocol as P
from mbot2.device import Robot


class LossyClient:
    """Stands in for a Windows BLE stack that silently drops unacknowledged writes."""

    is_connected = True

    def __init__(self, robot: Robot):
        self.robot = robot
        self.buf = b""
        self.writes = []

    async def write_gatt_char(self, _char, data, response):
        self.writes.append(response)
        if not response:
            return  # dropped
        self.buf += data
        if self.buf.endswith(bytes([P.TAIL])):
            self.robot._on_notify(None, bytearray(self.buf))  # robot echoes the ping
            self.buf = b""


def test_falls_back_to_acknowledged_writes(monkeypatch):
    monkeypatch.delenv("MBOT2_WRITE_RESPONSE", raising=False)

    async def go():
        r = Robot(log=lambda s: None)
        r.write_response = False  # what Linux defaults to
        r.client = LossyClient(r)
        await r.transact(P.UPLOAD_MODE, P.Frame.is_mode_echo, "upload-mode", timeout=0.2, retries=1)
        return r

    r = asyncio.run(go())
    assert r.write_response is True
    assert r.client.writes[0] is False and r.client.writes[-1] is True


def test_write_mode_defaults(monkeypatch):
    import sys

    monkeypatch.delenv("MBOT2_WRITE_RESPONSE", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    assert Robot().write_response is True
    monkeypatch.setattr(sys, "platform", "linux")
    assert Robot().write_response is False
    monkeypatch.setenv("MBOT2_WRITE_RESPONSE", "0")
    monkeypatch.setattr(sys, "platform", "win32")
    assert Robot().write_response is False


class FakeBoard:
    """Answers every frame like the robot. Restarts ("PYB: fast reboot") on the first
    upload-mode switch, i.e. before the new file is written, and never afterwards."""

    is_connected = True

    def __init__(self, robot: Robot):
        self.robot = robot
        self.buf = b""
        self.mode_switches = 0

    async def write_gatt_char(self, _char, data, response):
        self.buf += data
        if not self.buf.endswith(bytes([P.TAIL])):
            return
        sent, self.buf = self.buf, b""
        if sent == P.UPLOAD_MODE:
            self.mode_switches += 1
            reply = sent
            if self.mode_switches == 1:
                reply = b"PYB: fast reboot\r\n" + sent
        elif sent[4] == P.TYPE_SCRIPT:
            reply = P.frame(bytes([P.TYPE_SCRIPT, 0x04, 0, 0, 0, 0]))
        else:
            reply = P.frame(b"\x01\x00\x5e\x00")  # file ack
        self.robot._on_notify(None, bytearray(reply))


def test_restart_before_file_is_written_does_not_count():
    async def go():
        r = Robot(log=lambda s: None)
        r.client = FakeBoard(r)
        await r.upload(b"from cyberpi import *\n" * 10)
        return r

    r = asyncio.run(go())
    assert r.client.mode_switches >= 3
    # The only restart happened before the file was staged, so the CLI must still restart the board.
    assert not r.rebooting.is_set()
