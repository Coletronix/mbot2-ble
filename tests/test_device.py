import asyncio
import sys
from types import SimpleNamespace

from bleak.exc import BleakError

from mbot2 import protocol as P
from mbot2.device import SAFE_WRITE_SIZE, SERVICE, WRITE_SIZE, Robot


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


class FakeWinRTClient:
    """Simulates a BleakClient on Windows with negotiated MTU and WinRT connection params."""

    is_connected = True
    address = "54:43:B2:13:42:7A"

    def __init__(self, mtu_size: int = 247):
        self.mtu_size = mtu_size
        self.chunks: list[bytes] = []
        self.disconnected = False
        self.conn_req_closed = False
        self.conn_param_requests: list[object] = []

        client = self

        class FakeReq:
            status = SimpleNamespace(name="SUCCESS")

            def close(self):
                client.conn_req_closed = True

        class FakeRequester:
            def request_preferred_connection_parameters(self, params):
                client.conn_param_requests.append(params)
                return FakeReq()

            def get_connection_parameters(self):
                return SimpleNamespace(connection_interval=12, connection_latency=0)

        self._backend = SimpleNamespace(_requester=FakeRequester())
        self.services = SimpleNamespace(get_characteristic=lambda _u: None)

    async def connect(self):
        pass

    async def start_notify(self, _uuid, _cb):
        pass

    async def disconnect(self):
        self.disconnected = True

    async def write_gatt_char(self, _char, data, response):
        self.chunks.append(bytes(data))


def test_windows_uses_negotiated_mtu_and_requests_throughput_optimized(monkeypatch):
    monkeypatch.delenv("MBOT2_WRITE_SIZE", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")

    # Stub the Windows-only winrt module so this test also passes on Linux/macOS CI.
    fake_bt = SimpleNamespace(
        BluetoothLEPreferredConnectionParameters=SimpleNamespace(throughput_optimized="THROUGHPUT_OPTIMIZED")
    )
    monkeypatch.setitem(sys.modules, "winrt", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "winrt.windows", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "winrt.windows.devices", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "winrt.windows.devices.bluetooth", fake_bt)

    created_kwargs: dict = {}
    fake_client = FakeWinRTClient(mtu_size=247)

    def fake_bleak_client(dev, **kwargs):
        created_kwargs.update(kwargs)
        return fake_client

    monkeypatch.setattr("mbot2.device.BleakClient", fake_bleak_client)
    monkeypatch.setattr("mbot2.device.find", lambda target: asyncio.sleep(0, result=target))

    async def go():
        r = Robot("54:43:B2:13:42:7A", log=lambda s: None)
        await r.connect()
        assert r.write_size == WRITE_SIZE
        await r.write(b"x" * 96)
        assert [len(c) for c in fake_client.chunks] == [64, 32]
        assert fake_client.conn_param_requests == ["THROUGHPUT_OPTIMIZED"]
        assert not fake_client.conn_req_closed
        await r.close()
        assert fake_client.conn_req_closed
        assert fake_client.disconnected

    asyncio.run(go())
    assert created_kwargs["services"] == [SERVICE]


def test_write_size_updates_when_mtu_grows_after_connect(monkeypatch):
    monkeypatch.delenv("MBOT2_WRITE_SIZE", raising=False)

    async def go():
        r = Robot(log=lambda s: None)
        client = FakeWinRTClient(mtu_size=23)
        r.client = client
        r.write_size = SAFE_WRITE_SIZE

        await r.write(b"a" * 40)
        assert [len(c) for c in client.chunks] == [20, 20]

        client.chunks.clear()
        client.mtu_size = 247  # e.g. Windows GattSession max_pdu_size_changed fired
        await r.write(b"b" * 96)
        assert r.write_size == WRITE_SIZE
        assert [len(c) for c in client.chunks] == [64, 32]

    asyncio.run(go())


class SmallMtuOnlyClient:
    """Drops or rejects any write larger than 20 bytes even though mtu_size reports 247."""

    is_connected = True
    mtu_size = 247

    def __init__(self, robot: Robot, raise_on_large: bool = False):
        self.robot = robot
        self.raise_on_large = raise_on_large
        self.buf = b""
        self.chunk_sizes: list[int] = []

    async def write_gatt_char(self, _char, data, response):
        self.chunk_sizes.append(len(data))
        if len(data) > SAFE_WRITE_SIZE:
            if self.raise_on_large:
                raise BleakError("Invalid Attribute Value Length")
            return  # silently dropped
        self.buf += data
        if self.buf.endswith(bytes([P.TAIL])):
            self.robot._on_notify(None, bytearray(P.frame(b"\x01\x00\x5e\x00")))
            self.buf = b""


def test_falls_back_to_20_byte_writes_on_timeout():
    async def go():
        r = Robot(log=lambda s: None)
        r.write_response = True
        r.write_size = WRITE_SIZE
        client = SmallMtuOnlyClient(r, raise_on_large=False)
        r.client = client
        frame = P.file_block(0, b"z" * 80)  # 96 bytes
        await r.transact(frame, P.Frame.is_file_ack, "block @0", timeout=0.1, retries=1)
        return r, client

    r, client = asyncio.run(go())
    assert r.write_size == SAFE_WRITE_SIZE
    assert client.chunk_sizes[:2] == [64, 32]
    assert client.chunk_sizes[2:] == [20, 20, 20, 20, 16]


def test_falls_back_to_20_byte_writes_on_bleak_error():
    async def go():
        r = Robot(log=lambda s: None)
        r.write_response = True
        r.write_size = WRITE_SIZE
        client = SmallMtuOnlyClient(r, raise_on_large=True)
        r.client = client
        frame = P.file_block(0, b"z" * 80)  # 96 bytes
        await r.transact(frame, P.Frame.is_file_ack, "block @0", timeout=0.1, retries=1)
        return r, client

    r, client = asyncio.run(go())
    assert r.write_size == SAFE_WRITE_SIZE
    assert client.chunk_sizes[0] == 64
    assert client.chunk_sizes[1:] == [20, 20, 20, 20, 16]


def test_forced_write_size_is_respected(monkeypatch):
    monkeypatch.setenv("MBOT2_WRITE_SIZE", "40")
    monkeypatch.setattr(sys, "platform", "win32")

    fake_client = FakeWinRTClient(mtu_size=247)
    monkeypatch.setattr("mbot2.device.BleakClient", lambda dev, **kw: fake_client)
    monkeypatch.setattr("mbot2.device.find", lambda target: asyncio.sleep(0, result=target))

    async def go():
        r = Robot("54:43:B2:13:42:7A", log=lambda s: None)
        await r.connect()
        assert r.write_size == 40
        await r.write(b"x" * 96)
        assert [len(c) for c in fake_client.chunks] == [40, 40, 16]

    asyncio.run(go())


class SmallMtuResetClient:
    """Only reboots when EXEC_RESET arrives in <=20-byte chunks."""

    is_connected = True
    mtu_size = 247

    def __init__(self, robot: Robot, raise_on_large: bool = False):
        self.robot = robot
        self.raise_on_large = raise_on_large
        self.buf = b""
        self.chunk_sizes: list[int] = []

    async def write_gatt_char(self, _char, data, response):
        self.chunk_sizes.append(len(data))
        if len(data) > SAFE_WRITE_SIZE:
            if self.raise_on_large:
                raise BleakError("Invalid Attribute Value Length")
            return  # silently dropped
        self.buf += data
        if self.buf == P.EXEC_RESET:
            self.robot.rebooting.set()
            self.buf = b""


def test_reboot_falls_back_to_20_byte_writes_on_bleak_error():
    async def go():
        r = Robot(log=lambda s: None)
        r.write_size = WRITE_SIZE
        client = SmallMtuResetClient(r, raise_on_large=True)
        r.client = client
        ok = await r.reboot(wait=0.2)
        return ok, r, client

    ok, r, client = asyncio.run(go())
    assert ok is True
    assert r.write_size == SAFE_WRITE_SIZE
    assert client.chunk_sizes[0] == len(P.EXEC_RESET)
    assert client.chunk_sizes[1:] == [20, 20, len(P.EXEC_RESET) - 40]


def test_reboot_falls_back_to_20_byte_writes_on_timeout():
    async def go():
        r = Robot(log=lambda s: None)
        r.write_size = WRITE_SIZE
        client = SmallMtuResetClient(r, raise_on_large=False)
        r.client = client
        ok = await r.reboot(wait=0.2)
        return ok, r, client

    ok, r, client = asyncio.run(go())
    assert ok is True
    assert r.write_size == SAFE_WRITE_SIZE
    assert client.chunk_sizes[0] == len(P.EXEC_RESET)
    assert client.chunk_sizes[1:] == [20, 20, len(P.EXEC_RESET) - 40]
