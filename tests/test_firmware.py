"""Прошивка блока (1.32): версия, CALID/CVN, отметки прошивки, сравнение с базой мастерской."""
from datetime import date

import pytest

from bridge import firmware as fw
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_parse_obd09():
    assert fw.parse_calids([bytes.fromhex("490401") + b"SIMCAL0042".ljust(16, b"\0")]) == ["SIMCAL0042"]
    assert fw.parse_cvns([bytes.fromhex("490601176340D3")]) == ["176340D3"]
    assert fw.parse_cvns([bytes.fromhex("490602AABBCCDD11223344")]) == ["AABBCCDD", "11223344"]


def test_changan_dates_and_factory_mark():
    """Как на живом Changan 2024: изготовлен 16.02.2024 (BCD), отпечаток 18 02 17 = 23.02.2024 числами."""
    v = {0xF18B: bytes.fromhex("20240216"), 0xF184: bytes.fromhex("18021700000000")}
    assert fw.made_date(v) == date(2024, 2, 16)
    assert fw.programmed(v) == (date(2024, 2, 23), False)
    assert fw.show(0xF184, v[0xF184], fw.made_date(v)) == "23.02.2024, код сканера пустой"
    assert "заводская" in fw.programming_note(v)


def test_reflash_seen():
    v = {0xF18B: bytes.fromhex("20230105"), 0xF199: bytes.fromhex("20240610"), 0xF198: b"DLR4711\0"}
    note = fw.programming_note(v)
    assert note and "перешивали" in note and "10.06.2024" in note


def test_verdict_against_workshop_base(tmp_path):
    a, b, c = "LS5A2DKE0RA000001", "LS5A2DKE0RA000002", "LS5A2DKE0RA000003"
    before = fw.remember(tmp_path, "Changan", "engine", "CAL1", "AAAA0001", a)
    assert "впервые" in " ".join(fw.verdict(before, "AAAA0001", a))
    before = fw.remember(tmp_path, "Changan", "engine", "CAL1", "AAAA0001", b)
    assert "признаков правки нет" in " ".join(fw.verdict(before, "AAAA0001", b))
    before = fw.remember(tmp_path, "Changan", "engine", "CAL1", "BBBB0002", c)
    assert "ВНИМАНИЕ" in " ".join(fw.verdict(before, "BBBB0002", c))
    before = fw.remember(tmp_path, "Changan", "engine", "CAL1", "CCCC0003", a)      # та же машина, другая сумма
    assert "CVN был AAAA0001, сейчас CCCC0003" in " ".join(fw.verdict(before, "CCCC0003", a))
    assert a not in (tmp_path / "learned" / "firmware.json").read_text("utf-8")   # VIN в файл не пишем


def test_firmware_tool_on_sim(s):
    s.connect("sim")
    s.obd_scan()
    out = s.firmware()
    assert "SIMCAL0042" in out and "1A2B3C4D" in out, out
    assert "версия ПО (F189): 0042" in out and "09.11.2023, код сканера пустой" in out, out
    assert "впервые" in out and "заводская" in out, out
    car = s.session.transport.car
    car.ecu("engine").cvn = b"\x99\x99\x99\x99"
    s.session.vin = "XSIMCAR0000000002"
    out2 = s.firmware()
    assert "ВНИМАНИЕ" in out2 and "99999999" in out2, out2


def test_cleared_per_block_and_live_prefers_engine(s):
    """На общий запрос «пробег после сброса» отвечают и мотор, и коробка - показываем оба, мотор первым."""
    from bridge.transports.sim import SimEcu
    s.connect("sim")
    car = s.session.transport.car
    car.ecus.append(SimEcu("gearbox", 0x7E1, 0x7E9, obd=True,
                           obd_pids={0x31: b"\xAC\x8F", 0x30: b"\x85", 0x00: b"\x00\x00\x00\x00"}))
    car.ecu("engine").obd_pids[0x31] = b"\xBD\x18"
    car.ecu("engine").obd_physical = False          # как Changan: адресно 01 xx -> 7F 01 11
    out = s.obd_scan()
    assert "мотор - 48 408 км назад" in out and "коробка - 44 175 км назад" in out, out
    live = s.obd_live("31")
    assert "48408" in live and "коробка: 44175" in live, live


def test_engine_reads_higher_pids_after_addressed_obd_refusal(s):
    import json

    s.connect("sim")
    transport = s.session.transport
    engine = transport.car.ecu("engine")
    engine.obd_physical = False
    pressure = bytes.fromhex("0300000080000000000000")
    engine.obd_pids[0x6D] = pressure

    for _ in range(2):
        reader = s._EngineReader(transport)
        assert 0x6D in reader.supported
        assert reader.read([0x6D]) == {0x6D: pressure}

    rows = [json.loads(line) for line in s.session.journal_path.read_text("utf-8").splitlines()]
    addressed = [r["req"] for r in rows if r.get("tx") == "7E0" and r.get("req", "").startswith("01")]
    assert addressed == ["0120"]
    s.disconnect()
    assert not s.session.obd_functional_mode01


def test_no_calid_no_cross_car_verdict(s, home):
    """Без CALID две машины с разными CVN не сравниваются (раньше - ложное «правили»)."""
    import json
    s.connect("sim")
    s.obd_scan()
    car = s.session.transport.car
    car.ecu("engine").calid = None
    out1 = s.firmware()
    assert "сравнить" in out1 and "ВНИМАНИЕ" not in out1, out1
    car.ecu("engine").cvn = b"\x99\x99\x99\x99"
    s.session.vin = "XSIMCAR0000000002"
    out2 = s.firmware()
    assert "ВНИМАНИЕ" not in out2 and "правили" not in out2.split("Вывод:")[1].split("Помни")[0], out2
    base = home / "learned" / "firmware.json"
    assert not base.exists() or "без CALID" not in base.read_text("utf-8")
    # старые записи «без CALID» в базе не участвуют
    base.parent.mkdir(parents=True, exist_ok=True)
    base.write_text(json.dumps({"?|engine|без CALID": [{"cvn": "11111111", "car": "x", "t": "2026-11-28"}]}), "utf-8")
    assert "ВНИМАНИЕ" not in s.firmware()


def test_firmware_compares_with_last_reading_of_same_car(s):
    s.connect("sim")
    s.obd_scan()
    engine = s.session.transport.car.ecu("engine")
    initial = engine.cvn
    changed = bytes.fromhex("99999999")
    for cvn, expect_change in [(initial, False), (changed, True), (changed, False),
                               (initial, True), (initial, False)]:
        engine.cvn = cvn
        out = s.firmware()
        assert ("ВНИМАНИЕ: на этой же машине" in out) == expect_change, out
        if not expect_change and "впервые" not in out:
            assert "совпадает с последним чтением" in out, out


@pytest.mark.parametrize("did,raw", [(0xF199, "20231101"), (0xF184, "170B0100000000")])
def test_firmware_reports_programming_before_manufacture(s, did, raw):
    s.connect("sim")
    engine = s.session.transport.car.ecu("engine")
    engine.dids[did] = bytes.fromhex(raw)
    out = s.firmware()
    assert "01.11.2023 раньше даты изготовления блока 02.11.2023" in out, out
    assert "последняя отметка прошивки - заводская" not in out
    assert "Блок перешивали после изготовления" not in out


def test_brand_reference_on_sim(s, home):
    s.connect("sim")
    assert "совпадает с эталоном марки" in s.firmware()
    engine = s.session.transport.car.ecu("engine")
    engine.cvn = bytes.fromhex("99999999")
    out = s.firmware()
    assert "CVN 99999999 отличается от эталона марки (1A2B3C4D)" in out
    assert "добавить в словарь" not in out
    engine.calid = b"SIMCAL0043"
    path = home / "brands" / "sim" / "firmware.json"
    before = path.read_bytes()
    out = s.firmware()
    assert "добавить в словарь" in out and "SIMCAL0043" in out
    assert path.read_bytes() == before
    engine.dids[0xF199] = bytes.fromhex("20240610")
    assert "добавить в словарь" not in s.firmware()
    engine.calid = None
    assert "эталоном марки" not in s.firmware()


def test_reference_uses_module_and_calid(tmp_path):
    path = tmp_path / "firmware.json"
    path.write_text('{"engine":{"A":["01020304","99aabbcc"]},"gearbox":{"A":["12345678"]}}')
    notes = fw.reference_notes(path, "engine", ["A", "B"], ["99AABBCC", "12345678"], {})
    assert len(notes) == 1 and "A" in notes[0] and "совпадает" in notes[0]
    assert not fw.reference_notes(path, "engine", ["A"], ["01020304", "12345678"], {})
    assert "отличается" in fw.reference_notes(path, "gearbox", ["A"], ["01020304"], {})[0]
    path.write_text("{")
    assert "проверить словарь" in fw.reference_notes(path, "engine", ["A"], ["01020304"], {})[0]


def test_complete_mode09_pairs():
    ids = b"CAL-A".ljust(16, b"\0") + b"CAL-B".ljust(16, b"\0")
    assert fw.parse_calids([bytes.fromhex("490402") + ids]) == ["CAL-A", "CAL-B"]
    assert not fw.parse_calids([bytes.fromhex("490402") + ids[:16]])
    assert not fw.parse_calids([bytes.fromhex("490402") + bytes(16) + ids[16:]])
    assert not fw.parse_cvns([bytes.fromhex("49060201020304")])
    fragments = [bytes([0x49, 0x04, i + 1]) + ids[i*4:i*4 + 4] for i in range(8)]
    assert fw.parse_calids(fragments[::-1], is_can=False) == ["CAL-A", "CAL-B"]
    assert not fw.parse_calids(fragments[4:], is_can=False)
