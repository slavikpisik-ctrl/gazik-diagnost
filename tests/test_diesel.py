"""Дизельный тест (1.25): задание/факт рампы, наддува, VGT, EGR под нагрузкой."""
import pytest

from bridge import diesel
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def _run(s, fault=""):
    s.connect("sim")
    s.session.transport.car.diesel_fault = fault
    return s.diesel_test(seconds=20)


def test_decode():
    d = b"\x03" + (13000).to_bytes(2, "big") + (12870).to_bytes(2, "big") + b"\x00" * 6
    assert diesel.decode(0x6D, d) == {"rail_cmd": 1300.0, "rail": 1287.0}
    b = b"\x03" + int(230 / 0.03125).to_bytes(2, "big") + int(190 / 0.03125).to_bytes(2, "big") + b"\x00" * 5
    assert diesel.decode(0x70, b) == {"boost_cmd": 230.0, "boost": 190.0}
    assert diesel.decode(0x6D, b"\x00" * 11) == {}                    # не поддержано - пусто
    assert diesel.decode(0x6D, b"\x03\x01") == {}                     # коротко - пусто


def test_healthy(s):
    out = _run(s)
    assert "ФАКТ СЛЕДУЕТ ЗА ЗАДАНИЕМ" in out and "Рампа под нагрузкой: задание 1300" in out, out


def test_rail_low(s):
    out = _run(s, "rail")
    assert "ЕСТЬ ОТСТАВАНИЕ" in out and "фильтр" in out and "обратки" in out, out


def test_boost_low(s):
    out = _run(s, "boost")
    assert "утечка после турбины" in out, out
    assert "фильтр" not in out


def test_egr_open(s):
    out = _run(s, "egr")
    assert "EGR открыт" in out, out


def test_no_load_and_record(s, home):
    res = diesel.analyse([{"rpm": 800, "pedal": 0, "rail": 300, "rail_cmd": 300}] * 10)
    assert "Нагрузки не было" in diesel.report(res)
    _run(s, "rail")
    name = sorted((home / "logs" / "live").glob("*_diesel.csv"))[-1].name
    again = s.diesel_test(record=name)
    assert "ЕСТЬ ОТСТАВАНИЕ" in again and name in again, again


def test_brain(s):
    s.connect("sim")
    s.diagnose("дизель плохо едет, нет тяги", "")
    s.session.transport.car.diesel_fault = "rail"
    s.diesel_test(seconds=20)
    from bridge import brain
    st = brain.read_journal(s.session.journal_path)
    assert ("diesel_test", ["rail_low"]) in st.done


def test_brain_offers_diesel_test_only_to_diesel():
    from bridge import brain
    st = brain.State(causes={"fuel_delivery": 6, "boost": 5}, diagnosed=True)
    assert brain.pick(st)[0] != "diesel_test"
    st.diesel = True
    assert brain.pick(st)[0] == "diesel_test"
