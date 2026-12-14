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
    step = next(line for line in after.splitlines() if line.startswith("СЛЕДУЮЩИЙ ШАГ"))
    assert "Осмотр и прослушка впуска" in step
    assert "_test()" not in step


@pytest.mark.parametrize("verdicts", [["fuel_delivery"], ["vacuum_leak", "fuel_delivery"], []])
def test_latest_mixture_result_can_reopen_other_causes(verdicts):
    st = brain.State(causes={"vacuum_leak": 9, "maf_under": 6}, diagnosed=True,
                     done=[("mixture_test", ["vacuum_leak"]), ("mixture_test", verdicts)])
    assert brain.pick(st)[0] == "ve_test"


def test_leak_result_with_tied_causes_keeps_discriminating_test():
    st = brain.State(causes={"vacuum_leak": 2, "maf_under": 8}, diagnosed=True,
                     done=[("mixture_test", ["vacuum_leak"])])
    assert brain.pick(st)[0] == "ve_test"


def test_battery_retry_after_missing_voltage_on_sim(s, monkeypatch):
    s.connect("sim", "cleared")
    s.diagnose("аккумулятор разряжается")
    transport = s.session.need()
    start = transport.sim_clock()
    voltage = transport.voltage
    with monkeypatch.context() as m:
        m.setattr(transport, "voltage", lambda: None if 6 < transport.sim_clock() - start < 7 else voltage())
        assert "Замер неполный" in s.battery_test(load_after=10)
    for _ in range(2):  # чтение рекомендации не расходует попытку
        out = s.next_step()
        assert "СЛЕДУЮЩИЙ ШАГ: battery_test(load_after=10)" in out
        assert "Через 10 с после пуска" in out
    assert "в норме" in s.battery_test(load_after=10)
    assert "СЛЕДУЮЩИЙ ШАГ: battery_test" not in s.next_step()


@pytest.mark.parametrize("first", [[], ["incomplete"]])
def test_incomplete_battery_retry_is_bounded(first):
    st = brain.State(causes={"battery": 4}, diagnosed=True, done=[("battery_test", first)])
    assert brain.pick(st)[0] == "battery_test"
    assert brain.pick(st, can_obd=False)[0] is None
    st.done.append(("battery_test", ["incomplete"]))
    assert brain.pick(st)[0] is None and brain.scores(st) == {"battery": 4}
    st.done[0] = ("battery_test", ["battery_weak"])
    assert brain.pick(st)[0] is None and brain.scores(st) == {"battery": 8}


def test_incomplete_battery_does_not_override_more_likely_cause():
    st = brain.State(causes={"battery": 2, "vacuum_leak": 9}, diagnosed=True,
                     done=[("battery_test", ["incomplete"])])
    assert brain.pick(st)[0] == "mixture_test"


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


def test_web_knowledge_marked_unverified(s, home):
    from bridge import experience
    out = s.case_note("плавают обороты и запах выхлопа - трещина выпускного коллектора", brand="sim",
                      about="G4FC", source="https://example.org/forum/1")
    assert "в выводы марки sim" in out and "к машине" not in out
    g = s.garage(brand="sim", about="G4FC")
    assert "не проверено: https://example.org/forum/1" in g, g
    s.connect("sim", "leak")
    scan = s.obd_scan()
    assert "1 из открытых источников" in scan, scan
    s.diagnose("плавают обороты на холостом", "idle")
    nxt = s.next_step()
    assert "трещина выпускного коллектора" in nxt and "не проверено" in nxt, nxt
    assert experience.load(home, s.session.vin).get("notes", []) == []


def test_scrub_keeps_links():
    from bridge.share import scrub
    url = "https://www.drive2.ru/r/volkswagen/polo_sedan/485259287510122824/"
    assert scrub(url) == url
    assert scrub("хозяин 8 912 345-67-89") == "хозяин [телефон]"
