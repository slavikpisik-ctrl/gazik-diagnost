"""Скорость опроса (1.20): несколько DID одним запросом 22, OBD по 6 PID, время круга."""
import pytest

from bridge import fastpoll
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_parse_multi_did():
    lens = {0x0300: 3, 0xF40C: 2}
    resp = bytes.fromhex("62 0300 111111 F40C 0AF0".replace(" ", ""))
    assert fastpoll.parse_multi_did(resp, [0x0300, 0xF40C], lens) == {0x0300: b"\x11" * 3, 0xF40C: b"\x0A\xF0"}
    assert fastpoll.parse_multi_did(resp[:-1], [0x0300, 0xF40C], lens) is None       # обрыв
    assert fastpoll.parse_multi_did(resp, [0x0300], lens) is None                   # чужой DID
    assert fastpoll.parse_multi_did(b"\x7F\x22\x13", [0x0300], lens) is None


def test_uds_record_batches_after_first_round(s):
    s.connect("sim")
    eng = s.session.transport.car.ecu("engine")
    eng.requests_seen.clear()
    out = s.live_record(seconds=1, what="0300,0301,0302,0303", brand="sim", module="engine", period=0.05)
    reads = [r for r in eng.requests_seen if r[:1] == b"\x22"]
    singles = [r for r in reads if len(r) == 3]
    multi = [r for r in reads if len(r) == 9]
    assert len(singles) == 4 and len(multi) >= 3, (len(singles), len(multi))
    assert "DID 0301: 22 22 22" in out and "пачкой" in out and "Круг опроса" in out, out


def test_uds_falls_back_to_singles(s):
    s.connect("sim")
    eng = s.session.transport.car.ecu("engine")
    eng.multi_did = 1                          # блок понимает только по одному
    eng.requests_seen.clear()
    out = s.live_record(seconds=1, what="0300,0301,F1FF", brand="sim", module="engine", period=0.05)
    multi = [r for r in eng.requests_seen if r[:1] == b"\x22" and len(r) > 3]
    assert len(multi) == 1, multi                    # попробовал пачкой один раз - и бросил
    assert "DID 0300: 11 11 11" in out and "пачкой" not in out, out
    assert "DID F1FF: нет ответа" in out
    asked_ff = [r for r in eng.requests_seen if r == bytes.fromhex("22F1FF")]
    assert len(asked_ff) == 1                        # «такого нет» - больше не спрашивает


def test_obd_record_physical_and_multi_pid(s):
    s.connect("sim")
    eng = s.session.transport.car.ecu("engine")
    eng.requests_seen.clear()
    out = s.live_record(seconds=1, what="0C,05,0D,11", period=0.05)
    multi = [r for r in eng.requests_seen if r[:1] == b"\x01" and len(r) > 2]
    assert multi, eng.requests_seen[:10]
    assert "Обороты" in out or "обороты" in out.lower()
    assert "Круг опроса" in out


def test_round_text():
    assert fastpoll.round_text([]) == ""
    assert "медленно" in fastpoll.round_text([0.9, 1.1])
    assert "медленно" not in fastpoll.round_text([0.2, 0.3], 4)
