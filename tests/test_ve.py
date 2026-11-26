"""Тест наполнения (1.24): VE по ДМРВ на полном газу, вывод по неисправностям."""
import pytest

from bridge import server as srv
from bridge import ve
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_theoretical_matches_practice():
    # 3,5 л на 5000 об/мин на уровне моря при 100 % - около 173 г/с (таблица MOTOR, 2003)
    assert ve.theoretical_gs(3.5, 5000, 101.3, 20) == pytest.approx(175, abs=5)
    assert ve.norm_at(1000) == 0.70 and ve.norm_at(3500) == 0.85 and ve.norm_at(4500) == pytest.approx(0.80)


def _run(s, fault=""):
    s.connect("sim")
    s.session.transport.car.ve_fault = fault
    return s.ve_test(1.6, seconds=20)


def test_healthy(s):
    out = _run(s)
    assert "НАПОЛНЕНИЕ В НОРМЕ" in out and "Пик 8" in out, out
    assert "Запись: logs/live/" in out


def test_clogged_cat(s):
    out = _run(s, "cat")
    assert "НАПОЛНЕНИЕ НИЗКОЕ" in out and "катализатор" in out and "<- мало" in out, out
    assert "ДМРВ занижает" not in out


def test_dirty_maf(s):
    out = _run(s, "maf")
    assert "НАПОЛНЕНИЕ НИЗКОЕ" in out and "ДМРВ занижает" in out and "+2" in out, out


def test_no_wot(s):
    s.connect("sim")
    out = s.ve_test(1.6, seconds=10, record="") if False else None
    res = ve.analyse([{"rpm": 2000, "maf": 10, "tps": 20, "load": 40}] * 10, 1.6)
    assert res["verdict"] == "нет полного газа" and "Полного газа не было" in ve.report(res, 1.6)


def test_from_record(s, home):
    _run(s)
    name = sorted((home / "logs" / "live").glob("*_ve.csv"))[-1].name
    again = s.ve_test(1.6, record=name)
    assert "НАПОЛНЕНИЕ В НОРМЕ" in again and name in again, again


def test_brain_uses_ve(s):
    s.connect("sim")
    s.diagnose("нет тяги на высоких оборотах, ошибка катализатора", "")
    s.session.transport.car.ve_fault = "cat"
    s.ve_test(1.6, seconds=20)
    from bridge import brain
    st = brain.read_journal(s.session.journal_path)
    assert ("ve_test", ["exhaust"]) in st.done, st.done
    assert brain.scores(st).get("catalyst", 0) >= 4
