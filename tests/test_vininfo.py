"""Мотор по VIN без вопросов (1.26): год модели, мотор по началу VIN, болячки мотора, тест наполнения."""
import pytest

from bridge import experience, vininfo
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_model_year():
    assert vininfo.model_year("KMHSH81XD8U123456", 2026) == 2008
    assert vininfo.model_year("XTA21129XN1234567", 2026) == 2022
    assert vininfo.model_year("WVWZZZ6RZEY123456", 2026) == 2014
    assert vininfo.model_year("1G1ZT51896F123456", 2026) == 2006          # «6» - 2006
    assert vininfo.model_year("1HGCM56305A123456", 2026) == 2005
    assert vininfo.model_year("XTA21129XY1234567", 2026) == 2000            # Y: 2030 ещё не наступил
    assert vininfo.model_year("SHORT", 2026) is None


def test_remember_and_lookup(home):
    vin = "KMHSH81XD8U123456"
    vininfo.remember(home, "hyundai-kia", vin, "d4ea", 2.0, "diesel")
    vininfo.remember(home, "hyundai-kia", "KMHSH81XD8U999999", "D4EA", 2.0)
    rows = vininfo.lookup(home, "hyundai-kia", "KMHSH81XD9U000001")
    assert rows[0]["engine"] == "D4EA" and rows[0]["n"] == 2 and rows[0]["fuel"] == "diesel"
    raw = (home / "brands/hyundai-kia/learned/vin_engines.json").read_text("utf-8")
    assert "KMHSH81X" in raw and "123456" not in raw                     # полного VIN нет
    assert "мотор D4EA 2 л дизель" in vininfo.text(home, "hyundai-kia", vin)


def test_car_info_then_obd_scan_and_ve(s, home):
    s.connect("sim")
    s.obd_scan()
    out = s.car_info("SIM16", 1.6, "бензин")
    assert "Запомнил" in out and "SIM16 1.6 л petrol" in out, out
    experience.brand_note(home, "sim", "у SIM16 бывает трещина коллектора", "SIM16")
    s.session.detach()
    s.connect("sim")
    scan = s.obd_scan()
    assert "мотор SIM16 1.6 л бензин" in scan and "Известное про SIM16" in scan, scan
    s.session.transport.car.ve_fault = ""
    ve = s.ve_test(seconds=20)                                         # объём не спрашиваем
    assert "мотор 1.6 л" in ve, ve


def test_ve_without_volume_asks(s):
    s.connect("sim")
    s.obd_scan()
    try:
        out = s.ve_test(seconds=10)
    except Exception as exc:                                           # noqa: BLE001
        out = str(exc)
    assert "car_info" in out, out


def test_diesel_by_vin_feeds_brain(s):
    from bridge import brain
    s.connect("sim")
    s.obd_scan()
    s.car_info("SIMD", 2.0, "diesel")
    s.diagnose("плохо едет", "")
    st = brain.read_journal(s.session.journal_path)
    assert st.diesel
