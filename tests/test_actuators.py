"""Тесты исполнительных механизмов по записи сканера: управление всегда возвращается блоку."""
import json

import pytest

from bridge import procedures as pr
from bridge import server as srv
from bridge.capture import CaptureWriter
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def _sf(can_id, payload):
    data = bytes([len(payload)]) + payload
    return can_id, data + b"\x55" * (8 - len(data))


def write(home, pairs, name="fan_test"):
    w = CaptureWriter(home / "logs" / "captures" / f"{name}.log", {"started": "test", "note": "тест вентилятора"})
    t = 0.0
    for req, resp in pairs:
        w.on_frame(t, *_sf(0x7E0, req))
        w.on_frame(t + 0.02, *_sf(0x7E8, resp))
        t += 2.0
    w.close()
    return name


def test_draft_adds_return_control_and_conditions(s, home):
    name = write(home, [(bytes.fromhex("1003"), bytes.fromhex("5003")),
                        (bytes.fromhex("2F01230364"), bytes.fromhex("6F01230364"))])
    out = s.procedure_draft(name, "hyundai-kia", "fan_on", "")
    assert "learned/fan_on.json" in out, out
    raw = json.loads((home / "brands/hyundai-kia/learned/fan_on.json").read_text("utf-8"))
    assert [st["send"] for st in raw["finally"]] == ["2F 01 23 00", "10 01"]
    assert raw["title"] == "Тест исполнительного механизма"
    assert any("никого нет" in c for c in raw["conditions"])


def test_scanner_returned_control_itself(s, home):
    name = write(home, [(bytes.fromhex("2F01230364"), bytes.fromhex("6F01230364")),
                        (bytes.fromhex("2F012300"), bytes.fromhex("6F012300"))], "fan2")
    s.procedure_draft(name, "hyundai-kia", "fan2", "вентилятор")
    raw = json.loads((home / "brands/hyundai-kia/learned/fan2.json").read_text("utf-8"))
    assert raw["finally"] == []                     # сканер сам вернул - лишнего не добавляем


def test_finally_runs_even_on_crash(home):
    from bridge.brands import load_brand
    table = load_brand("hyundai-kia", home)
    proc = pr.Procedure("x", "x", "engine", steps=[pr.Step(bytes.fromhex("2F01230364"))],
                        final=[pr.Step(bytes.fromhex("2F012300"), None, "вернуть управление блоку")])
    sent = []

    class T:
        def request(self, tx, rx, data, timeout, pending_timeout=0):
            sent.append(data.hex())
            if data[3] == 0x03:
                raise RuntimeError("адаптер выдернули")
            return bytes.fromhex("6F012300")

    table.apply = lambda t: None
    with pytest.raises(RuntimeError):
        pr.run(proc, table, T())
    assert sent == ["2f01230364", "2f012300"]
