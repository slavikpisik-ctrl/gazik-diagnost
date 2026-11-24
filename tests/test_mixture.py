"""Двухэтапный тест смеси: разбор и прогон на эмуляторе."""
from bridge import mixture, obd2


def _run(idle_total, high_total, bank2=None, o2=None, ect=90.0):
    rows = []
    t = 0.0
    for phase, rpm, total in (("idle", 800, idle_total), ("high", 2500, high_total)):
        for i in range(40):
            row = {"t": t, "rpm": rpm, "stft1": total * 0.3, "ltft1": total * 0.7, "ect": ect,
                   "fuelsys": 2}
            if bank2 is not None:
                b2 = bank2[0] if phase == "idle" else bank2[1]
                row.update({"stft2": b2 * 0.3, "ltft2": b2 * 0.7})
            if o2 is not None and phase == "high":
                row["o2"] = o2[i % len(o2)]
            rows.append(row)
            t += 0.5
    return mixture.analyze(rows, 10.0)


def keys(res):
    return [k for k, _ in res.verdicts]


def test_verdict_rules():
    assert keys(_run(25, 4)) == ["vacuum_leak"]                 # подсос: на оборотах уходит
    assert keys(_run(8, 28)) == ["fuel_delivery"]               # недолив: беднеет с расходом
    assert keys(_run(18, 19)) == ["fuel_delivery"]              # бедно везде
    assert keys(_run(-22, -3)) == ["rich"]                      # богато только на ХХ
    assert keys(_run(-3, 2)) == ["ok"]
    res = _run(3, 2, bank2=(24, 5))                             # V-мотор: подсос на ряду 2
    assert keys(res) == ["ok", "vacuum_leak"]
    assert any("на ряду 2" in f for f in res.facts)
    assert "o2_sensor" in keys(_run(1, 1, o2=[0.44, 0.45, 0.46]))
    assert "o2_sensor" not in keys(_run(1, 1, o2=[0.1, 0.8, 0.2, 0.7]))
    cold = _run(25, 4, ect=55)
    assert any("не прогрет" in w for w in cold.warnings)
    assert "o2_sensor" not in keys(_run(1, 1, o2=[0.45], ect=55))   # холодный - лямбду не судим


def test_phases_and_render():
    rows = [{"t": i * 0.5, "rpm": 800.0, "stft1": 0.0, "ltft1": 0.0} for i in range(30)]
    res = mixture.analyze(rows, 10.0)
    assert any("2500 об/мин пойманы только 0 с" in w for w in res.warnings)
    assert "данных на обе фазы не хватило" in mixture.render(res)
    assert not mixture.done(rows, 10.0)
    text = mixture.render(_run(25, 4))
    assert "ХХ +25.0%" in text and "ПЛАН" in text and "Дымогенератор" in text
    assert "2500 об/мин (diagnose" not in text                  # этот шаг тест уже сделал


def test_multi_pid_parse():
    resp = bytes.fromhex("410C0C80068307 7A05821001 2C".replace(" ", ""))
    got = obd2.parse_multi_pid(resp, [0x0C, 0x06, 0x07, 0x05, 0x10])
    assert got == {0x0C: b"\x0C\x80", 0x06: b"\x83", 0x07: b"\x7A", 0x05: b"\x82", 0x10: b"\x01\x2C"}
    assert obd2.parse_multi_pid(b"\x41\x0C\x0C", [0x0C]) is None    # обрезанный
    assert obd2.parse_multi_pid(b"\x7F\x01\x12", [0x0C]) is None


def test_mixture_tool_on_emulator(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "leak")
    out = srv.mixture_test()
    assert "подсос воздуха" in out and "ХХ +25.0%" in out and "Дымогенератор" in out
    assert "_mixture.csv" in out
    srv.session.detach()
    srv.connect("sim", "pump")
    assert "недолив топлива" in srv.mixture_test()
    srv.session.detach()


def test_mixture_over_elm327_multi_pid(home, monkeypatch):
    """Через ELM327: адресно к 7E0, по 6 PID за запрос (ответ - несколько кадров)."""
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import apply_fault, demo_car, drive_profile
    from tests.fakes import FakeElm
    car = demo_car()
    apply_fault(car, "leak")
    fake = FakeElm(car)
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: fake)
    t.open()
    t.sim_clock = lambda: car.clock                              # время эмулятора, а не настоящее
    t.sim_sleep = lambda s: setattr(car, "clock", car.clock + max(0.02, s))
    t.simulate_driver = lambda: drive_profile(car)
    monkeypatch.setattr(srv, "session", Session(home))
    srv.session.attach(t, already_open=True)
    out = srv.mixture_test()
    srv.session.detach()
    assert "подсос воздуха" in out
    multi = [c for c in fake.commands if c.startswith("010C")]
    assert multi and len(multi[0]) == 14                         # 01 + 6 PID одним запросом
