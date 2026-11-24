"""Тест АКБ, стартера и зарядки: разбор записи и прогон на эмуляторе."""
from bridge import battery


def _rec(rest=12.5, crank_min=10.3, crank=1.0, run=14.2, load_after=0.0, sag=0.25, start=True,
         gap=False, rpm_ok=True):
    out, t = [], 0.0
    while t < 3.0:
        out.append((round(t, 2), rest, 0.0 if rpm_ok else None)); t += 0.05
    end = 3.0 + crank
    i = 0
    while t < end:
        v = None if gap and t < 3.2 else crank_min + 0.2 * (i % 2)
        out.append((round(t, 2), v, None)); t += 0.05; i += 1
    if not start:
        while t < end + 3:
            out.append((round(t, 2), rest - 0.1, 0.0 if rpm_ok else None)); t += 0.05
        return out
    while t < end + 12 + load_after:
        v = run - (sag if load_after and t >= end + load_after else 0.0)
        out.append((round(t, 2), v, 820.0 if rpm_ok else None)); t += 0.05
    return out


def keys(res):
    return [k for k, _ in res.verdicts]


def test_rules():
    good = battery.analyze(_rec())
    assert keys(good) == ["ok"] and good.crank_min == 10.3 and good.crank_seconds == 1.0
    assert keys(battery.analyze(_rec(rest=12.1, crank_min=8.7))) == ["battery_low", "battery_weak"]
    assert "no_start" in keys(battery.analyze(_rec(start=False)))
    assert "hard_start" in keys(battery.analyze(_rec(crank=4.0)))
    assert "charging" in keys(battery.analyze(_rec(run=12.4)))
    assert "overcharge" in keys(battery.analyze(_rec(run=15.3)))
    smart = battery.analyze(_rec(run=12.95))
    assert keys(smart) == ["smart_or_weak"]
    loaded = battery.analyze(_rec(run=12.95, load_after=6, sag=-0.9), load_after=6)   # умная: под нагрузкой поднялась
    assert keys(loaded) == ["ok"] and loaded.load_v == 13.85
    weak_gen = battery.analyze(_rec(run=13.6, load_after=6, sag=0.9), load_after=6)
    assert "charging" in keys(weak_gen)
    browned = battery.analyze(_rec(gap=True))
    assert any("ниже 7 В" in why for _, why in browned.verdicts)
    no_rpm = battery.analyze(_rec(rpm_ok=False))                   # обороты не читаются - пуск по зарядке
    assert no_rpm.started and keys(no_rpm) == ["ok"]


def test_render_orders_plan():
    text = battery.render(battery.analyze(_rec(rest=12.2, run=12.3)))
    assert "начинай с генератора" in text
    plan = text.split("ПЛАН:")[1]
    assert plan.index("Ремень генератора") < plan.index("Зарядить АКБ")


def test_tool_on_emulator(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "weak_battery")
    out = srv.battery_test()
    assert "просадкой до 8.72 В" in out and "АКБ теряет ёмкость" in out and "_battery.csv" in out
    srv.session.detach()
    srv.connect("sim", "charging")
    out = srv.battery_test(load_after=10)
    assert "зарядки нет" in out and "под нагрузкой 11.95 В" in out
    srv.session.detach()
    srv.connect("sim")
    assert "в норме" in srv.battery_test()
    srv.session.detach()


def test_tool_over_elm327(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import demo_car, starter_profile
    from tests.fakes import FakeElm
    car = demo_car()
    fake = FakeElm(car)
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: fake)
    t.open()
    t.sim_clock = lambda: car.clock
    t.sim_sleep = lambda s: setattr(car, "clock", car.clock + max(0.02, s))
    t.simulate_start = lambda load_after=0.0: starter_profile(car, load_after)
    monkeypatch.setattr(srv, "session", Session(home))
    srv.session.attach(t, already_open=True)
    out = srv.battery_test()
    srv.session.detach()
    assert "прокрутка" in out and "в норме" in out
    assert fake.commands.count("ATRV") > 20
