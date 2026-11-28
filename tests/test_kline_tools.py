"""K-line: поиск блоков по адресам, перебор блоков данных, запись поездки, пины разъёма."""
import pytest

from bridge import server as s
from bridge.session import Session


@pytest.fixture(autouse=True)
def isolated_session(home, monkeypatch):
    monkeypatch.setattr(s, "session", Session(home))
    yield
    s.session.detach()


@pytest.fixture()
def kline():
    s.connect(adapter="sim", port="lada-kline", protocol="kline")
    yield
    s.disconnect()


def test_find_modules_on_kline(kline):
    out = s.find_modules(start="0E", end="12")
    assert "10: отвечает" in out and "ответили: 1" in out


def test_read_scan_lists_data_blocks(kline):
    out = s.uds_read("lada", "10:F1", "21 2E-31")
    assert "21 2F: 8 байт" in out and "21 30: 2 байт: 02 F0" in out
    assert "отдают: 3, отказ: 1 (0x12: 1)" in out      # 21 31 блок не знает
    assert "только для запросов чтения" in s.uds_read("lada", "10:F1", "2E 01-05")


def test_read_rounds_table(kline):
    out = s.uds_read("lada", "10:F1", "21 30; 21 39 *3")
    assert out.count("21 30=02 F0") == 3 and "21 39=06 E5" in out


def test_live_record_names_known_ecu(kline, monkeypatch):
    from bridge.brands import BrandTable
    real = s.session.table

    def table(brand):
        t = real(brand)
        t.kline_live = {"10": {"lids": {"21 30": ["Обороты", 1, 0, "об/мин"],
                                        "21 2F.3": ["Подача топлива", 0.01, 0, "мм³"]}}}
        return t
    monkeypatch.setattr(s.session, "table", table)
    out = s.live_record(seconds=1, what="30,2F", brand="hyundai-kia", module="10:F1", period=0.1)
    assert "Обороты, об/мин [21 30]: 752" in out
    assert "Подача топлива, мм³ [21 2F.3]: 9" in out and "21 2F.1" not in out


def test_kline_pin_switch():
    out = s.connect(adapter="sim", port="lada-kline", protocol="kline:8")
    try:
        assert "пин 8" in out
        api = s.session.transport.base.api
        assert api.protocols[-1] == 0x8003 and api.config == [(0x8001, 0x0800)]
    finally:
        s.disconnect()
    assert "не включаю" in s.connect(adapter="sim", port="lada-kline", protocol="kline:1")


def test_full_check_returns_result_when_fast():
    s.connect(adapter="sim", port="kia")
    out = s.full_check()
    try:
        assert "проверка заняла" in out
    finally:
        s.disconnect()
