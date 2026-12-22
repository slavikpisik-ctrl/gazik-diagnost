"""DoIP (ISO 13400-2): поиск, активация маршрута, UDS поверх TCP - на эмуляторе шлюза."""
import time

import pytest

from bridge import server as srv
from bridge.session import Session
from bridge.transports import doip
from bridge.transports.base import NoResponse, TransportError
from bridge.transports.sim_doip import SIM_VIN, SimDoipGateway


@pytest.fixture
def gw():
    g = SimDoipGateway()
    yield g
    g.close()


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_header_roundtrip():
    msg = doip.header(doip.T_DIAG, b"\x0E\x80\x07\xE0\x3E\x00")
    assert msg[:4] == b"\x02\xFD\x80\x01" and doip.parse_header(msg) == (2, 0x8001, 6)
    with pytest.raises(TransportError):
        doip.parse_header(b"\x02\x02\x80\x01\x00\x00\x00\x00")


def test_discover(gw):
    cars = doip.discover(0.5, ("127.0.0.1",), gw.port)
    assert cars and cars[0]["vin"] == SIM_VIN and cars[0]["addr"] == 0x1010 and cars[0]["ip"] == "127.0.0.1"


def test_routing_and_uds(gw):
    t = doip.DoipTransport("127.0.0.1", gw.port)
    t.open()
    try:
        assert t.entity == 0x1010
        resp = t.request(0x7E0, 0x7E8, b"\x22\xF1\x90")
        assert resp[:3] == b"\x62\xF1\x90" and len(resp) == 20          # VIN - длинный ответ, без ISO-TP
        for _ in range(50):                                  # шлюз в своём потоке - дать ему прочитать
            if gw.alive_replies:
                break
            time.sleep(0.02)
        assert t.alive_answered == 1 and gw.alive_replies == 1
        with pytest.raises(NoResponse) as e:
            t.request(0x0777, 0x0777, b"\x3E\x00")
        assert "нет блока" in str(e.value)
        answers = t.request_functional(0x7DF, b"\x01\x00", 0.5)
        assert answers and answers[0][0] == 0x7E8 and answers[0][1][:2] == b"\x41\x00"
        found = t.probe(list(range(0x07D0, 0x07F0)), 0.1)
        assert 0x7E0 in found
    finally:
        t.close()


def test_routing_refused():
    g = SimDoipGateway(routing_code=0x04)
    try:
        t = doip.DoipTransport("127.0.0.1", g.port)
        with pytest.raises(TransportError) as e:
            t.open()
        assert "авторизация" in str(e.value)
    finally:
        g.close()


def test_bridge_over_doip(s):
    out = s.connect("doip", "sim")
    assert "DoIP 127.0.0.1" in out and "TA:SA" in out, out
    scan = s.obd_scan()
    assert "VIN" in scan, scan
    codes = s.read_dtcs("sim", "engine")
    assert "P0" in codes or "ошиб" in codes.lower(), codes
    modules = s.find_modules("", "07D0", "07EF")
    assert "07E0:07E8" in modules, modules


def test_discover_when_no_host(gw):
    t = doip.DoipTransport("", gw.port, discover_fn=lambda: doip.discover(0.5, ("127.0.0.1",), gw.port))
    t.open()
    try:
        assert t.vin == SIM_VIN and t.host == "127.0.0.1"
    finally:
        t.close()


def test_doip_auto_does_not_connect_when_multiple_hosts_reply():
    cars = [{"ip": "192.0.2.1", "addr": 0x1010}, {"ip": "192.0.2.2", "addr": 0x1010}]

    def connect(*_):
        pytest.fail("TCP connection started without a selected vehicle")

    t = doip.DoipTransport(discover_fn=lambda: cars, connect_fn=connect)
    with pytest.raises(TransportError, match=r"192\.0\.2\.1, 192\.0\.2\.2"):
        t.open()
