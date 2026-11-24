"""Тест лямбд: разбор записи (узко- и широкополосная передняя, задняя) и прогон на эмуляторе."""
import math

from bridge import o2


def record(front, rear=None, wide=False, seconds=32.0, step=0.04, tps_known=True):
    """Сценарий мастера: 3 с ХХ, 1 с разгон, 10 с на 2500, 3 раза: сброс 3 с и снова 2500 3 с."""
    rows, t = [], 0.0
    while t <= seconds:
        if t < 3:
            ph, x, rpm, tps = "idle", t, 800, 0
        elif t < 4:
            ph, x, rpm, tps = "ramp", t - 3, 800 + 1700 * (t - 3), 15
        elif t < 14:
            ph, x, rpm, tps = "hold", t - 4, 2500, 22
        elif t < 32:
            w = (t - 14) % 6
            if w < 3:
                ph, x, rpm, tps = "cut", w, max(850, 2500 - 900 * w), 0
            else:
                ph, x, rpm, tps = "back", w - 3, min(2500, 850 + 3000 * (w - 3)), 25
        else:
            ph, x, rpm, tps = "idle", t, 800, 0
        row = {"t": round(t, 3), "rpm": float(rpm), "fuel": 2.0}
        if tps_known:
            row["tps"] = float(tps)
        row["fl" if wide else "f"] = front(ph, x, t)
        if rear is not None:
            row["r"] = rear(ph, x, t)
        rows.append(row)
        t += step
    return rows


def good_front(ph, x, t):
    if ph == "cut":
        return 0.05 if x >= 0.3 else 0.8
    if ph == "back" and x < 0.5:
        return 0.85
    return 0.85 if math.sin(2 * math.pi * 1.4 * t) >= 0 else 0.1


def good_rear(ph, x, t):
    if ph == "cut":
        return 0.1 if x >= 1.2 else 0.68
    if ph == "back" and x < 1.5:
        return 0.1
    return 0.68 + 0.02 * math.sin(3 * t)


def keys(res):
    return [k for k, _ in res.verdicts]


def test_healthy_narrowband_and_cat():
    rows = record(good_front, good_rear)
    assert o2.done(rows)
    res = o2.analyze(rows)
    assert keys(res) == ["o2_ok", "rear_ok"] and "катализатор держит" in res.verdicts[1][1]
    assert 1.2 <= res.f_hz <= 1.6 and len([c for c in res.cuts if c.length >= 1.5]) == 3
    assert all(c.front_lean <= 0.4 and 1.0 <= c.rear_lean <= 1.6 for c in res.cuts if c.length >= 1.5)
    assert "ПЛАН" not in o2.render(res)


def test_catalyst_mirror_and_rear_faults():
    mirror = o2.analyze(record(good_front, lambda ph, x, t: 0.75 if good_front(ph, x, t) > 0.45 else 0.15))
    assert "cat_weak" in keys(mirror) and "ложный P0420" in o2.render(mirror)
    lazy_rear = o2.analyze(record(good_front, lambda ph, x, t: 0.62 + 0.03 * math.sin(3 * t)))
    assert "rear_lazy" in keys(lazy_rear)
    dead_rear = o2.analyze(record(good_front, lambda ph, x, t: 0.42))
    assert "rear_dead" in keys(dead_rear)


def test_dead_and_lazy_front():
    dead = o2.analyze(record(lambda ph, x, t: 0.45, good_rear))
    assert keys(dead)[0] == "o2_dead" and "смещения" in dead.verdicts[0][1]
    assert "оценить нельзя" in dead.verdicts[1][1]
    assert not any("отсечкой не видно" in w for w in dead.warnings)

    def lazy(ph, x, t):
        if ph == "cut":
            return 0.15 if x >= 2.0 else 0.6
        return 0.62 if math.sin(2 * math.pi * 0.2 * t) >= 0 else 0.3
    res = o2.analyze(record(lazy, good_rear))
    assert keys(res)[0] == "o2_lazy"
    text = res.verdicts[0][1]
    assert "размах всего" in text and "раз/с на 2500" in text and "в бедную за" in text


def test_wideband_front():
    def wb(ph, x, t):
        if ph == "cut":
            return 1.99 if x >= 0.3 else 1.0
        return 1.0 + 0.01 * math.sin(5 * t)
    res = o2.analyze(record(wb, good_rear, wide=True), wide=True)
    assert keys(res) == ["o2_ok", "rear_ok"] and "широкополосная" in res.verdicts[0][1]
    stuck = o2.analyze(record(lambda ph, x, t: 1.0, good_rear, wide=True), wide=True)
    assert keys(stuck)[0] == "wb_slow"
    rich = o2.analyze(record(lambda ph, x, t: 1.99 if ph == "cut" and x > 0.3 else 0.9, good_rear, wide=True),
                      wide=True)
    assert any("не около 1.00" in w for w in rich.warnings)


def test_procedure_warnings():
    no_cut = record(good_front, good_rear, seconds=13.9)            # только 2500, педаль не бросали
    res = o2.analyze(no_cut)
    assert not o2.done(no_cut) and any("отсечкой не видно" in w for w in res.warnings)
    short = o2.analyze(record(good_front, good_rear)[:150])
    assert any("ровных 2500" in w for w in short.warnings)
    sparse = o2.analyze(record(good_front, good_rear, step=0.4))
    assert any("опрос редкий" in w for w in sparse.warnings)
    no_tps = o2.analyze(record(good_front, good_rear, tps_known=False))
    assert len([c for c in no_tps.cuts if c.length >= 1.5]) == 3


def test_tool_on_emulator(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    for fault, expect in (("", "катализатор держит"), ("catalyst", "катализатор не держит"),
                          ("lazy_o2", "передняя лямбда вялая"), ("lambda", "напряжение смещения")):
        srv.connect("sim", fault)
        out = srv.o2_test()
        assert expect in out and "_o2.csv" in out, out
        srv.session.detach()
    srv.connect("sim", "overheat")                                     # «холодный» мотор не проверяем
    srv.session.transport.car.ecu("engine").obd_pids[0x05] = b"\x5A"   # 50 °C
    assert "мотор не прогрет" in srv.o2_test()
    srv.session.detach()


def test_tool_over_elm327(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import demo_car, o2_profile
    from tests.fakes import FakeElm
    car = demo_car()
    fake = FakeElm(car)
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: fake)
    t.open()
    t.sim_clock = lambda: car.clock
    t.sim_sleep = lambda s: setattr(car, "clock", car.clock + max(0.05, s))
    t.simulate_o2_driver = lambda: o2_profile(car)
    monkeypatch.setattr(srv, "session", Session(home))
    srv.session.attach(t, already_open=True)
    out = srv.o2_test()
    srv.session.detach()
    assert "передняя лямбда живая" in out and "катализатор держит" in out
