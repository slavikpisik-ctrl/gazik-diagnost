"""Умный мост: следующий шаг по журналу сессии."""
import pytest

from bridge import brain
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_leak_flow_on_sim(s):
    s.connect("sim", "leak")
    assert "diagnose" in s.next_step()
    s.diagnose("плавают обороты на холостом", "idle")
    first = s.next_step()
    assert "СЛЕДУЮЩИЙ ШАГ: mixture_test()" in first, first
    s.mixture_test()
    after = s.next_step()
    assert "mixture_test: vacuum_leak" in after, after
    assert "Подсос воздуха" in after.split("Главные причины сейчас:")[1].split(";")[0]


def test_effects_move_scores():
    st = brain.State(causes={"vacuum_leak": 6, "fuel_delivery": 5}, diagnosed=True)
    assert brain.pick(st)[0] == "mixture_test"
    st.done.append(("mixture_test", ["ok"]))
    test, top = brain.pick(st)
    assert test is None and top == [("vacuum_leak", 2), ("fuel_delivery", 1)]   # смесь в норме - баллы вниз


def test_no_tests_left_gives_manual_plan():
    st = brain.State(causes={"egr": 6}, diagnosed=True)
    out = brain.render(st, {"egr": "Клапан EGR"}, {"egr": ["снять и осмотреть клапан"]})
    assert "проверка руками: Клапан EGR" in out and "снять и осмотреть" in out


def test_similar_case_from_other_car(s, home):
    from bridge import experience
    experience.seen(home, "KMHSH81XD8U000001", brand="hyundai-kia")
    experience.add_case(home, "KMHSH81XD8U000001", "плавают обороты на холостом", ["P0171"])
    experience.close_case(home, "KMHSH81XD8U000001", "треснул шланг вентиляции картера")
    s.connect("sim", "leak")
    s.obd_scan()
    s.diagnose("плавают обороты на холостом", "idle")
    out = s.next_step()
    assert "похожий случай" in out and "шланг вентиляции картера" in out, out


def test_connect_starts_full_check_itself(s):
    out = s.connect("sim", "misfire", auto_check="yes")
    assert "Полная проверка пошла сама" in out
    res = s.job_status(wait_seconds=50)
    for _ in range(5):
        if "VIN" in res:
            break
        res = s.job_status(wait_seconds=50)
    assert "VIN" in res, res
    assert "Полная проверка пошла сама" not in s.connect("sim", "misfire")   # эмулятор по умолчанию - нет
