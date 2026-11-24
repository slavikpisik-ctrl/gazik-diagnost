"""ELM327 по Bluetooth LE: подбор характеристик, поиск адаптера, обмен через подставной bleak."""
from types import SimpleNamespace

import pytest

from bridge.transports import ble
from bridge.transports.base import TransportError
from bridge.transports.sim import demo_car
from tests.fakes import FakeElm


def full(short: str) -> str:
    return f"0000{short}-0000-1000-8000-00805f9b34fb"


def svc(uuid, *chars):
    return SimpleNamespace(uuid=uuid, characteristics=[SimpleNamespace(uuid=u, properties=p) for u, p in chars])


ELM_SERVICES = [svc(full("1800"), (full("2a00"), ["read"])),
                svc(full("fff0"), (full("fff1"), ["notify"]), (full("fff2"), ["write", "write-without-response"]))]


class FakeBleClient:
    """Как bleak.BleakClient, внутри - FakeElm: строку копит до CR, ответ шлёт уведомлениями по 20 байт."""

    def __init__(self, elm, services, address, disconnected_callback=None, timeout=10.0):
        self.elm, self.services, self.address = elm, services, address
        self.lost_cb = disconnected_callback
        self.writes, self.pending, self.cb = [], bytearray(), None
        self.connected = False

    async def connect(self):
        self.connected = True

    async def start_notify(self, uuid, cb):
        self.notify_uuid, self.cb = uuid, cb

    async def write_gatt_char(self, uuid, data, response=False):
        assert len(data) <= ble.CHUNK
        self.writes.append((uuid, bytes(data), response))
        self.pending.extend(data)
        while b"\r" in self.pending:
            line, _, rest = bytes(self.pending).partition(b"\r")
            self.pending = bytearray(rest)
            self.elm.write(line + b"\r")
            out = self.elm.read(100000)
            for i in range(0, len(out), 20):
                self.cb(None, bytearray(out[i:i + 20]))

    async def disconnect(self):
        self.connected = False

    def drop(self):
        self.connected = False
        self.lost_cb(self)


def scanner(devices, calls=None):
    async def discover(timeout=5.0, return_adv=False):
        if calls is not None:
            calls.append(timeout)
        found = {}
        for addr, name, uuids in devices:
            found[addr] = (SimpleNamespace(address=addr, name=name),
                           SimpleNamespace(local_name=name, rssi=-60, service_uuids=[full(u) for u in uuids]))
        return found if return_adv else [d for d, _ in found.values()]
    return discover


NEAR = [("AA:BB:CC:DD:EE:01", "Rokodil ScanX", ["fff0"]), ("11:22:33:44:55:66", "Mi Band 7", [])]


@pytest.fixture
def fake_ble(monkeypatch):
    made = []

    def client(address, **kw):
        c = FakeBleClient(FakeElm(demo_car()), ELM_SERVICES, address, **kw)
        made.append(c)
        return c
    monkeypatch.setattr(ble, "CLIENT", client)
    monkeypatch.setattr(ble, "SCANNER", scanner(NEAR))
    return made


def test_pick_characteristics():
    assert ble.pick(ELM_SERVICES) == (full("fff1"), full("fff2"), True)
    hm10 = [svc(full("ffe0"), (full("ffe1"), ["read", "write-without-response", "notify"]))]
    assert ble.pick(hm10) == (full("ffe1"), full("ffe1"), False)
    custom = [svc(full("180a"), (full("2a29"), ["read"])),
              svc("e7810a71-73ae-499d-8c15-faa9aef0c3f2",
                  ("bef8d6c9-9c21-4c9e-b632-bd58c1009f9f", ["read", "write", "notify"]))]
    assert ble.pick(custom)[0] == "bef8d6c9-9c21-4c9e-b632-bd58c1009f9f"
    with pytest.raises(TransportError, match="не ELM327"):
        ble.pick([svc(full("180f"), (full("2a19"), ["read", "notify"]))])


def test_elm_over_ble_end_to_end(fake_ble, home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    out = srv.connect("ble")
    assert "ble:AA:BB:CC:DD:EE:01 (Rokodil ScanX)" in out, out
    scan = srv.obd_scan()
    assert "P0171" in scan and "VIN" in scan, scan
    client = fake_ble[0]
    assert client.notify_uuid == full("fff1") and all(u == full("fff2") for u, _, _ in client.writes)
    srv.disconnect()
    assert not client.connected


def test_long_command_goes_in_chunks(fake_ble):
    ser = ble.BleSerial("ble:Rokodil")
    ser.write(b"AT        SP          6\r")
    got = b""
    for _ in range(20):
        got += ser.read(256)
        if b">" in got:
            break
    assert b"OK" in got
    sent = [d for _, d, _ in fake_ble[0].writes]
    assert len(sent) == 2 and b"".join(sent) == b"AT        SP          6\r"
    ser.close()


def test_resolve_by_name_address_and_errors(monkeypatch, fake_ble):
    calls = []
    monkeypatch.setattr(ble, "SCANNER", scanner(NEAR, calls))
    ser = ble.BleSerial("ble:11:22:33:44:55:77")         # адрес - без поиска
    assert not calls and ser.address == "11:22:33:44:55:77"
    ser.close()
    with pytest.raises(TransportError, match="с именем «vgate»") as err:
        ble.BleSerial("ble:vgate")
    assert "Mi Band 7 (11:22:33:44:55:66)" in str(err.value)
    two = NEAR + [("AA:BB:CC:DD:EE:02", "OBDII", [])]
    monkeypatch.setattr(ble, "SCANNER", scanner(two))
    with pytest.raises(TransportError, match="несколько") as err:
        ble.BleSerial("ble")
    assert "ble:AA:BB:CC:DD:EE:02" in str(err.value) and "ble:AA:BB:CC:DD:EE:01" in str(err.value)
    monkeypatch.setattr(ble, "SCANNER", scanner([("11:22:33:44:55:66", "Mi Band 7", [])]))
    with pytest.raises(TransportError, match="похожего на ELM327"):
        ble.BleSerial("ble")


def test_lost_connection(fake_ble):
    ser = ble.BleSerial("ble")
    fake_ble[0].drop()
    assert not ser.is_open and ser.read(10) == b""
    with pytest.raises(TransportError, match="отключился"):
        ser.write(b"ATI\r")
    ser.close()


def test_adapters_and_auto(fake_ble, home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports import elm327, j2534
    monkeypatch.setattr(srv, "session", Session(home))
    monkeypatch.setattr(j2534, "list_devices", lambda: [])
    monkeypatch.setattr(elm327, "list_serial_ports", lambda: [])
    text = srv.adapters()
    assert "Rokodil ScanX - port='ble:AA:BB:CC:DD:EE:01'" in text and "Mi Band" not in text
    out = srv.connect()
    assert "Rokodil ScanX" in out, out
    srv.disconnect()
    monkeypatch.setattr(ble, "CLIENT", None)
    monkeypatch.setattr(ble, "SCANNER", None)
    if not ble.available():                               # здесь bleak не стоит - подскажет SETUP
        assert "нет пакета bleak" in srv.adapters()
        assert "bleak" in srv.connect("ble")
