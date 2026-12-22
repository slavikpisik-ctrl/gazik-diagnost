import re

import pytest

from bridge import diagnose as dg
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def top_cause(report: str) -> str:
    return report.split("ВЕРОЯТНЫЕ ПРИЧИНЫ:")[1].splitlines()[1]


@pytest.mark.parametrize("fault, expected", [
    ("leak", "Подсос воздуха"),
    ("lambda", "Датчик кислорода"),
    ("thermostat", "Термостат"),
    ("charging", "Зарядка"),
])
def test_typical_faults_top_cause(s, fault, expected):
    s.connect("sim", fault)
    out = s.diagnose()
    assert expected in top_cause(out), out
    assert "ПЛАН ПРОВЕРОК" in out and "Норма:" in out


def test_healthy_engine_no_false_alarm(s):
    s.connect("sim")
    car = s.session.transport.car
    car.ecu("engine").obd_stored, car.ecu("engine").obd_pending = [], []
    out = s.diagnose()
    assert "Явных причин" in out, out


def test_obd_scan_distinguishes_empty_codes_from_missing_or_incomplete_replies(s, monkeypatch):
    s.connect("sim", "leak", auto_check="no")
    obd = s._obd
    replies = {
        b"\x01\x00": [(0x7E8, bytes.fromhex("410000000000")), (0x7E9, bytes.fromhex("410000000000"))],
        b"\x03": [(0x7E8, b"\x43\x00"), (0x7E9, b"\x43\x01")],
        b"\x07": [(0x7E9, b"\x43\x01\x01\x71"), (0x7E8, b"\x7F\x07\x11")],
        b"\x0A": [],
    }

    def replay(transport, request, timeout=1.0):
        if request in replies:
            return replies[request]
        return obd(transport, request, timeout)

    monkeypatch.setattr(s, "_obd", replay)
    result = s.obd_scan()
    assert "Сохранённые коды: нет в полученных ответах\n  Без полного ответа: 7E9" in result
    assert "Ожидающие коды: блоки не дали полного положительного ответа" in result
    assert "Постоянные коды: ответов не было" in result and "P0171" not in result


def test_obd_scan_reuses_vin_until_reconnect(s):
    s.connect("sim", "leak", auto_check="no")
    first = s.obd_scan()
    assert s.session.vin and s.session.vin in first

    s.session.transport.car.ecu("engine").obd_stored = []
    second = s.obd_scan()
    assert s.session.vin in second
    assert "Сохранённые коды: нет" in second
    journal = s.session.journal_path.read_text(encoding="utf-8")
    assert journal.count('"req": "0902"') == 1

    s.session.detach()
    assert s.session.vin is None
    s.connect("sim", "misfire", auto_check="no")
    new_vin = "XSIMCAR0000000002"
    s.session.transport.car.ecu("engine").vin = new_vin
    assert new_vin in s.obd_scan()
    assert s.session.vin == new_vin


def test_obd_scan_checks_pid_pages_per_ecu(s, monkeypatch):
    s.connect("sim", "leak", auto_check="no")
    obd = s._obd
    requests = []
    replies = {
        b"\x01\x00": [(0x7E9, bytes.fromhex("410088180011")), (0x7E8, bytes.fromhex("4100BE3EA813"))],
        b"\x01\x20": [(0x7E8, bytes.fromhex("4120A007F011")), (0x7E9, bytes.fromhex("412080018001"))],
        b"\x01\x40": [(0x7E9, bytes.fromhex("414040800000")), (0x7E8, bytes.fromhex("4140FED00401"))],
        b"\x01\x60": [(0x7E8, bytes.fromhex("416000080000"))],
        b"\x01\x31": [(0x7E9, bytes.fromhex("4131AC8F")), (0x7E8, bytes.fromhex("4131BD18"))],
    }

    def replay(transport, request, timeout=1.0):
        requests.append(request)
        return replies[request] if request in replies else obd(transport, request, timeout)

    monkeypatch.setattr(s, "_obd", replay)
    result = s.obd_scan()
    assert b"\x01\x60" in requests and b"\x01\x4e" not in requests
    assert "мотор - 48 408 км" in result and "коробка - 44 175 км" in result
    assert "Поддерживаемых параметров живых данных: мотор" in result

    replies[b"\x01\x40"] = replies[b"\x01\x40"][:1]  # страница двигателя не пришла
    requests.clear()
    assert "(часть списка)" in s.obd_scan()
    assert b"\x01\x4e" in requests


def test_obd_scan_assesses_cleared_codes_per_ecu(s, monkeypatch):
    s.connect("sim", "leak", auto_check="no")
    obd = s._obd
    replies = {
        b"\x01\x00": [(0x7E8, bytes.fromhex("410000000001")), (0x7E9, bytes.fromhex("410000000001"))],
        b"\x01\x20": [(0x7E8, bytes.fromhex("412000018000")), (0x7E9, bytes.fromhex("412000018000"))],
        b"\x01\x01": [(0x7E8, bytes.fromhex("410100040000")), (0x7E9, bytes.fromhex("410100040000"))],
        b"\x01\x30": [(0x7E8, b"\x41\x30\x64"), (0x7E9, b"\x41\x30\x01")],
        b"\x01\x31": [(0x7E8, b"\x41\x31\x00\x05"), (0x7E9, b"\x41\x31\x01\x00")],
    }

    def replay(transport, request, timeout=1.0):
        return replies[request] if request in replies else obd(transport, request, timeout)

    monkeypatch.setattr(s, "_obd", replay)
    assert "недавно стёрты" not in s.obd_scan()
    replies[b"\x01\x31"][1] = (0x7E9, b"\x41\x31\x00\x07")
    assert "недавно стёрты (коробка: пробег после сброса 7 км" in s.obd_scan()


def test_symptoms_and_cylinder(s):
    s.connect("sim")
    out = s.diagnose(symptoms="троит на холостых")
    assert "P0301" in out and "цилиндре 1" in out


def test_after_repair_compare(s):
    s.connect("sim", "leak")
    first = s.diagnose()
    name = re.search(r"Снимок сохранён: (\S+)", first).group(1)
    eng = s.session.transport.car.ecu("engine")
    eng.obd_stored = []
    eng.obd_pids.update({0x06: b"\x81", 0x07: b"\x82"})       # подсос устранён
    import time; time.sleep(1.1)                              # другое имя снимка
    after = s.diagnose(compare_with=name)
    assert "ПОСЛЕ РЕМОНТА: ушли коды P0171" in after
    assert s.session.vin and s.session.journal_path.read_text(encoding="utf-8").count('"req": "0902"') == 1


def test_idle_vs_2500_distinguishes_leak_from_fuel():
    base = dict(stage="idle", stored=["P0171"], fuel_status=2,
                live={"0C": 800, "05": 90, "06": 8.0, "07": 9.0})
    idle = dg.Snapshot(ts=0, **base)
    leak_high = dg.Snapshot(ts=1, stage="2500", fuel_status=2,
                            live={"0C": 2500, "05": 90, "06": 1.0, "07": 2.0})
    fuel_high = dg.Snapshot(ts=1, stage="2500", fuel_status=2,
                            live={"0C": 2500, "05": 90, "06": 10.0, "07": 9.0})
    assert dg.analyze(leak_high, idle).causes[0][0] == "vacuum_leak"
    top = dg.analyze(fuel_high, idle).causes[0][0]
    assert top in ("fuel_delivery", "maf_under")


def test_kia_agent_and_emulator(s):
    s.connect("sim", "kia")
    o = s.obd_scan()
    assert "Hyundai/Kia" in o and "словарь марки: hyundai-kia" in o
    m = s.scan_modules("hyundai-kia", timeout=0.05)
    assert "ответили: 8" in m and "Электроусилитель руля" in m
    assert "не отдаёт" in m                      # климат как блок на KWP2000
    d = s.read_dtcs("hyundai-kia")
    assert "C0035 00" in d and "U1001 00" in d
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    text = (root / ".claude/agents/hyundai-kia.md").read_text("utf-8")
    assert "name: hyundai-kia" in text and "brands/hyundai-kia/" in text and "Audi" not in text


def test_vw_group_agent(s):
    s.connect("sim", "vw")
    o = s.obd_scan()
    assert "Volkswagen" in o and "словарь марки: vag" in o
    assert "ответили: 8" in s.scan_modules("vag", timeout=0.01)
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    assert not (root / ".claude/agents/audi.md").exists()
    text = (root / ".claude/agents/vw.md").read_text("utf-8")
    assert "name: vw" in text and "Skoda" in text


def test_misfire_counters_point_to_cylinder(home, monkeypatch):
    """Режим 06: счётчики пропусков показывают виноватый цилиндр (эмулятор, 3-й)."""
    from bridge import obd2
    from bridge import server as srv
    from bridge.session import Session
    rec = bytes([0xA4, 0x0B, 0x24, 0, 31, 0, 0, 0xFF, 0xFF, 0xA4, 0x0C, 0x24, 0, 47, 0, 0, 0xFF, 0xFF])
    assert obd2.decode_mode06(b"\x46" + rec) == [(0xA4, 0x0B, 0x24, 31, 0, 0xFFFF),
                                                 (0xA4, 0x0C, 0x24, 47, 0, 0xFFFF)]
    assert obd2.supported_mids(b"\x46\xA0\x70\x00\x00\x00", 0xA0) == [0xA2, 0xA3, 0xA4]
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "misfire")
    out = srv.diagnose("троит", "idle")
    assert "ц3: 47 (ср. 31)" in out and "ц1: 0 (ср. 0)" in out
    assert "почти все в цилиндре 3" in out
    assert "Поменять катушку и свечу цилиндра 3 с соседним" in out
    first_cause = out.split("Вероятные причины")[1].split("\n")[1] if "Вероятные причины" in out else out
    assert "одном цилиндре" in first_cause
    srv.session.detach()


def test_freeze_frame_separates_leak_from_pump(home, monkeypatch):
    """Один и тот же P0171: стоп-кадр на ХХ -> подсос, под нагрузкой -> недолив топлива."""
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "leak")
    leak = srv.diagnose("", "idle")
    assert "стоп-кадр P0171: 780 об/мин, нагрузка 22" in leak and "ОЖ 88 °C" in leak
    assert "код записан на холостом" in leak
    assert leak.split("ВЕРОЯТНЫЕ ПРИЧИНЫ:")[1].split("\n")[1].strip().startswith("1. Подсос")
    srv.session.detach()
    srv.connect("sim", "pump")
    pump = srv.diagnose("", "idle")
    assert "3400 об/мин" in pump and "95 км/ч" in pump and "код записан под нагрузкой" in pump
    assert pump.split("ВЕРОЯТНЫЕ ПРИЧИНЫ:")[1].split("\n")[1].strip().startswith("1. Недолив")
    srv.session.detach()


def test_freeze_frame_uses_only_selected_ecu_and_frame(s, home, monkeypatch):
    s.connect("sim", "leak", auto_check="no")
    obd = s._obd

    def replies(transport, request, timeout=1.0):
        answers = obd(transport, request, timeout)
        if request[:1] != b"\x02":
            return answers
        if request == b"\x02\x02\x00":
            return [(0x7E9, bytes.fromhex("4202000700")), *answers]
        if request == b"\x02\x0D\x00":
            return [(0x7E9, bytes.fromhex("420D0064"))]
        if request == b"\x02\x0C\x00":
            return [(0x7E9, bytes.fromhex("420C003E80")), (0x7E8, bytes.fromhex("420C013E80")), *answers]
        return answers

    monkeypatch.setattr(s, "_obd", replies)
    result = s.diagnose()
    name = s.session.last_snapshot
    snap = dg.Snapshot.load(home / "logs" / "diag" / f"{name}.json")
    assert snap.freeze_code == "P0171" and snap.freeze_ecu == 0x7E8
    assert snap.freeze["0C"] == 780 and "0D" not in snap.freeze
    assert "стоп-кадр P0171: 780 об/мин" in result and "блок 7E8" in result
    assert dg.freeze_text(snap) in s.snapshot_review(name)


def test_mode06_verdicts():
    """Пределы режима 06: вне пределов, у самой границы, со знаком, тест ещё не выполнен."""
    from bridge import obd2
    assert obd2.test_verdict(0x20, 0xC0, 0, 0x9A) == "fail"
    assert obd2.test_verdict(0x20, 0x95, 0, 0x9A) == "edge"
    assert obd2.test_verdict(0x20, 0x40, 0, 0x9A) == "ok"
    assert obd2.test_verdict(0x9C, 0xFF6A, 0xFE0C, 0x01F4) == "ok"        # -150 в -500..500
    assert obd2.test_verdict(0x9C, 0xFDA8, 0xFE0C, 0x01F4) == "fail"      # -600
    assert obd2.test_verdict(0x24, 0, 0, 0) == "not_run"
    assert obd2.scaled(0x9C, 0xFF6A) == "-1.5 °"
    assert obd2.limits_text(0x20, 0, 0x9A) == "не больше 0.602"
    assert obd2.physical_tx(0x7E8) == 0x7E0 and obd2.physical_tx(0x18DAF110) == 0x18DA10F1
    assert obd2.mid_name(0x02) == "датчик кислорода ряд 1, датчик 2"


def test_mode06_catalyst_selftest(home, monkeypatch):
    """P0420 + самопроверка катализатора не прошла -> катализатор первым, с цифрами ЭБУ."""
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "catalyst")
    out = srv.diagnose("", "idle")
    srv.session.detach()
    assert "прошли 5, не прошли 1, на грани 0, ещё не выполнялись 1" in out
    assert "НЕ ПРОШЛА: катализатор ряд 1 / тест производителя 80: 0.75 (предел не больше 0.602)" in out
    causes = out.split("ВЕРОЯТНЫЕ ПРИЧИНЫ:")[1].split("\n")[1]
    assert "Катализатор" in causes and "самопроверка ЭБУ не прошла" in causes


def test_mode06_over_elm327(home, monkeypatch):
    """Режим 06 через ELM327: общий запрос списка, потом адресно к блоку двигателя."""
    import sys, pathlib
    sys.path.insert(0, str(pathlib.Path(__file__).parent))
    from fakes import FakeElm
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import apply_fault, demo_car
    car = demo_car()
    apply_fault(car, "catalyst")
    monkeypatch.setattr(srv, "session", Session(home))
    t = Elm327Transport("COMX", serial_factory=lambda p, b: FakeElm(car))
    t.open()
    srv.session.attach(t, already_open=True)
    out = srv.diagnose("", "idle")
    srv.session.detach()
    assert "НЕ ПРОШЛА: катализатор ряд 1" in out
    assert "ц1: 0 (ср. 0)" in out


def test_overheat_and_coolant_codes(s):
    s.connect("sim", "overheat")
    out = s.diagnose(symptoms="перегревается, закипает")
    assert "Перегрев" in top_cause(out) and "warmup_test()" in out
    assert dg._code_causes("P0217")[0][0] == "overheat" and dg._code_causes("P0481")[0][0] == "overheat"
    assert dg._code_causes("P0597")[0][0] == "thermostat" and dg._code_causes("P0125")[0][0] == "thermostat"
    s.session.transport.car.ecu("engine").obd_pids[0x05] = b"\x98"          # 112 °C
    assert "перегрев: заглушить мотор" in s.diagnose()
