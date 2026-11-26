"""J1850 VPW / PWM через J2534 (1.23): заголовки, CRC, таблица PWM, общий OBD и запрос блоку."""
import pytest

from bridge import server as srv
from bridge.session import Session
from bridge.transports.j2534 import J2534J1850, J2534Transport
from bridge.transports.sim import SIM_J1850_VIN, SimJ1850Api


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


@pytest.mark.parametrize("mode,head", [("vpw", b"\x68\x6A\xF1"), ("pwm", b"\x61\x6A\xF1")])
def test_functional_obd(mode, head):
    api = SimJ1850Api(mode)
    t = J2534J1850(J2534Transport(api=api, label="test"), mode)
    t.open()
    try:
        answers = t.request_functional(0x33, b"\x01\x00", 0.3)
        assert api.sent[-1].startswith(head)
        assert answers and answers[0][0] == 0x10 and answers[0][1][:2] == b"\x41\x00"
        assert not answers[0][1].endswith(b"\xAA")              # CRC адаптера срезан
        if mode == "pwm":
            assert api.funct == [0x6B] and api.node == 0xF1
    finally:
        t.close()


def test_physical_request():
    api = SimJ1850Api("vpw")
    t = J2534J1850(J2534Transport(api=api, label="test"), "vpw")
    t.open()
    try:
        resp = t.request(0x10, 0x10, b"\x3E\x00")
        assert api.sent[-1][:3] == b"\x6C\x10\xF1" and resp[:1] == b"\x7E"
    finally:
        t.close()


def test_bridge_over_j1850(s):
    out = s.connect("sim", protocol="j1850vpw")
    assert "J1850 VPW" in out, out
    scan = s.obd_scan()
    assert SIM_J1850_VIN[:10] in scan or "VIN" in scan, scan
    live = s.obd_live("0C,05")
    assert "0C" in live or "обороты" in live.lower(), live


def test_bad_mode():
    with pytest.raises(Exception):
        J2534J1850(J2534Transport(api=SimJ1850Api("vpw"), label="t"), "can")
