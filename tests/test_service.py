"""Сервисные функции по записи сканера (1.19): опрос результата, проверка, запись с откатом, коды форсунок."""
import json

import pytest

from bridge import procedures as pr
from bridge import server as srv
from bridge.capture import CaptureWriter
from bridge.session import Session
from bridge.transports.sim import DPF_POLLS


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    monkeypatch.setattr(srv.session.keepalive, "sleep", lambda seconds: None)
    yield srv
    srv.session.detach()


def _sf(can_id, payload):
    data = bytes([len(payload)]) + payload
    return can_id, data + b"\x55" * (8 - len(data))


def write(home, name, tx, rx, pairs, step=2.0):
    """Запись «сканера»: пары (запрос, ответ) в hex, по одному кадру."""
    w = CaptureWriter(home / "logs" / "captures" / f"{name}.log", {"started": "test", "note": name})
    t = 0.0
    for req, resp in pairs:
        w.on_frame(t, *_sf(tx, bytes.fromhex(req)))
        w.on_frame(t + 0.02, *_sf(rx, bytes.fromhex(resp)))
        t += step
    w.close()
    return name


DPF = [("1003", "5003"), ("31010F30", "71010F30"),
       ("31030F30", "71030F3001"), ("31030F30", "71030F3001"), ("31030F30", "71030F3001"),
       ("31030F30", "71030F3000"), ("1001", "5001")]


def test_draft_folds_polls_and_kind(s, home):
    write(home, "regen", 0x7E0, 0x7E8, DPF, step=10.0)
    out = s.procedure_draft("regen", "sim", "dpf_regen", "Регенерация сажевого фильтра")
    assert "Сажевый фильтр" in out and "повторять раз в 10 с до ответа 71 03 0F 30 00" in out, out
    raw = json.loads((home / "brands/sim/learned/dpf_regen.json").read_text("utf-8"))
    assert raw["kind"] == "dpf"
    assert [st["send"] for st in raw["steps"]] == ["10 03", "31 01 0F 30", "31 03 0F 30"]
    assert [st["send"] for st in raw["finally"]] == ["10 01"]
    poll = raw["steps"][2]
    assert poll["until"] == "71 03 0F 30 00" and poll["timeout"] >= 60
    assert any("прогрет" in c for c in raw["conditions"])
    assert "фоном" in s.procedure_check("sim", "dpf_regen") or poll["timeout"] <= pr.LONG_RUN


def test_poll_runs_until_done(s, home):
    s.connect("sim")
    write(home, "regen", 0x7E0, 0x7E8, DPF, step=0.2)          # короткая - без фона
    s.procedure_draft("regen", "sim", "dpf_regen", "регенерация сажевого")
    out = s.procedure_run("sim", "dpf_regen", "регенерация сажевого на стоящей машине")
    assert out.startswith("ГОТОВО"), out
    eng = s.session.transport.car.ecu("engine")
    assert eng.requests_seen.count(bytes.fromhex("31030F30")) == DPF_POLLS + 1
    assert "Ошибки блока" in out


def test_long_procedure_goes_background(s, home):
    s.connect("sim")
    write(home, "regen", 0x7E0, 0x7E8, DPF, step=60.0)
    s.procedure_draft("regen", "sim", "dpf_regen", "регенерация сажевого")
    out = s.procedure_run("sim", "dpf_regen", "регенерация")
    assert "пошла фоном" in out, out
    res = s.job_status(wait_seconds=20)
    for _ in range(10):
        if "ГОТОВО" in res or "НЕ ВЫШЛО" in res:
            break
        res = s.job_status(wait_seconds=20)
    assert "ГОТОВО" in res, res


def test_write_keeps_backup_and_undo(s, home):
    s.connect("sim")
    write(home, "cfg", 0x7C0, 0x7C8, [("1003", "5003"), ("220A10", "620A1003"),
                                      ("2E0A1005", "6E0A10"), ("220A10", "620A1005"), ("1001", "5001")])
    d = s.procedure_draft("cfg", "sim", "body_cfg", "Настройка кузова: вариант 5")
    assert "проверка: 0A 10" in d and "резерв" in d, d
    body = s.session.transport.car.ecu("body")
    out = s.procedure_run("sim", "body_cfg", "поменяет настройку кузова")
    assert out.startswith("ГОТОВО") and "было 03, стало 05" in out, out
    assert "результат как после сканера" in out
    assert body.dids[0x0A10] == b"\x05"
    name = out.split("procedure_undo('")[1].split("'")[0]
    assert name in s.procedure_undo("", "")
    back = s.procedure_undo(name, "вернёт прежнюю настройку кузова")
    assert back.startswith("ГОТОВО") and body.dids[0x0A10] == b"\x03", back


def test_write_needs_old_value(s, home):
    s.connect("sim")
    body = s.session.transport.car.ecu("body")
    body.writable.add(0x0A11)                     # пишется, но не читается - не пишем
    write(home, "cfg2", 0x7C0, 0x7C8, [("1003", "5003"), ("2E0A1101", "6E0A11")])
    s.procedure_draft("cfg2", "sim", "body_cfg2", "настройка")
    out = s.procedure_run("sim", "body_cfg2", "поменяет настройку")
    assert out.startswith("НЕ ВЫШЛО") and "без отката не пишу" in out, out
    assert 0x0A11 not in body.dids


def test_injector_codes_need_new_values(s, home):
    s.connect("sim")
    write(home, "inj", 0x7E0, 0x7E8, [("1003", "5003"), ("2E0300AABBCC", "6E0300")])
    d = s.procedure_draft("inj", "sim", "inj1", "Коды форсунок: 1-й цилиндр")
    assert "НОВОЕ значение" in d and "КОДЫ" not in d, d
    out = s.procedure_run("sim", "inj1", "запишет код форсунки")
    assert "нужны новые значения" in out and "0300" in out, out
    eng = s.session.transport.car.ecu("engine")
    assert eng.dids[0x0300] == b"\x11\x11\x11"
    out = s.procedure_run("sim", "inj1", "запишет код форсунки", values="0300=12 34 56")
    assert out.startswith("ГОТОВО") and eng.dids[0x0300] == bytes.fromhex("123456"), out
    assert "было 11 11 11" in out
    assert "таких записей" in s.procedure_run("sim", "inj1", "x", values="0301=01")


def test_epb_has_result_check(s):
    s.connect("sim")
    s.capture_start("open1", 5)
    s.capture_stop()
    d = s.procedure_draft("open1", "sim", "epb_open", "Ручник: развести поршни (замена колодок)")
    assert "противооткатами" in d and "проверка: 0F 10" in d, d
    out = s.procedure_run("sim", "epb_open", "разведёт задние поршни")
    assert out.startswith("ГОТОВО") and "результат как после сканера" in out, out


def test_values_parse():
    assert pr.parse_values("0300=AA BB; 0301 = 01") == {"0300": b"\xAA\xBB", "0301": b"\x01"}
    with pytest.raises(pr.ProcedureError):
        pr.parse_values("300=AA")
