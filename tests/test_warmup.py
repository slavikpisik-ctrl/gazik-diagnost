"""Тест прогрева: разбор кривой ОЖ, фоновый замер, инструмент на эмуляторе и через ELM327."""
import math
import threading
import time

from bridge import warmup


def curve(ect, seconds=900, step=2.0, rpm=None, speed=None, amb=15.0, fuel=None, iat=None):
    """Запись прогрева: ect(t) -> °C; rpm/speed/fuel - функции времени или None."""
    rows, t = [], 0.0
    while t <= seconds:
        r = {"t": round(t, 1), "ect": float(round(ect(t)))}
        r["rpm"] = float(rpm(t)) if rpm else 800.0
        if speed:
            r["speed"] = float(speed(t))
        if amb is not None:
            r["amb"] = amb
        if iat is not None:
            r["iat"] = iat
        if fuel:
            r["fuel"] = float(fuel(t))
        rows.append(r)
        t += step
    return rows


def normal(open_at=88.0, hold=87.0, start=15.0, rate=5.5, dip=4.0):
    t_open = (open_at - start) / rate * 60

    def f(t):
        if t < t_open:
            return start + rate * t / 60
        k = t - t_open
        if k < 30:
            return open_at - dip * k / 30
        return hold + 1.2 * math.sin(k / 20)
    return f, t_open


def keys(res):
    return [k for k, _ in res.verdicts]


def test_normal_opening():
    f, t_open = normal()
    rows = curve(f, seconds=t_open + 200)
    res = warmup.analyze(rows, "opened")
    assert keys(res) == ["thermostat_ok"]
    assert abs(res.open_at - t_open) <= 30 and 86 <= res.open_temp <= 89
    assert 85 <= res.reg[0] <= 89 and res.dip >= 2
    assert warmup.done(rows) == "opened"
    assert warmup.done(curve(f, seconds=t_open + 60)) is None          # после открытия ещё мало записи
    text = warmup.render(res)
    assert "термостат открылся при" in text and "ПЛАН" not in text


def test_electronic_and_low_regulation():
    hot = warmup.analyze(curve(normal(open_at=103, hold=104, dip=2)[0], seconds=1300))
    assert keys(hot) == ["hot_reg"] and "электронного" in hot.verdicts[0][1]
    low = warmup.analyze(curve(normal(open_at=84, hold=77, dip=6)[0], seconds=1100))
    assert keys(low) == ["thermostat_low"]
    early = warmup.analyze(curve(normal(open_at=72, hold=70, dip=3)[0], seconds=1000))
    assert keys(early) == ["thermostat_early", "thermostat_open"]


def test_stuck_open_plateau():
    rows = curve(lambda t: 65 - 50 * math.exp(-t / 150), seconds=1000)
    assert warmup.done(rows) == "stuck"
    res = warmup.analyze(rows, "stuck")
    assert keys(res) == ["thermostat_open"] and "встала на" in res.verdicts[0][1]
    frost = warmup.analyze(curve(lambda t: 55 - 45 * math.exp(-t / 150), seconds=1000, amb=-18))
    assert "дизель" in frost.verdicts[0][1]
    assert "Заменить термостат" in warmup.render(res)


def test_cools_on_the_road():
    def f(t):
        return 20 + 6 * t / 60 if t < 600 else max(64.0, 80 - (t - 600) / 15)
    rows = curve(f, seconds=1100, speed=lambda t: 0 if t < 600 else 70)
    res = warmup.analyze(rows)
    assert keys(res) == ["thermostat_open"] and "на ходу" in res.verdicts[0][1]
    assert warmup.done(rows) in ("stuck", "opened")
    slow = curve(lambda t: 20 + 6 * t / 60 if t < 480 else max(58.0, 68 - (t - 480) / 15), seconds=1000,
                 speed=lambda t: 0 if t < 480 else 70)           # до 70 не дошла - полки нет, падает на ходу
    res = warmup.analyze(slow)
    assert keys(res) == ["thermostat_open"] and "упала с" in res.verdicts[0][1]


def test_overheat_with_and_without_opening():
    rows = curve(lambda t: 20 + 6 * t / 60, seconds=940)
    assert warmup.done(rows) == "overheat"
    res = warmup.analyze(rows, "overheat")
    assert keys(res) == ["overheat"] and "без полки" in res.verdicts[0][1]
    assert warmup.render(res).index("Заглушить мотор") < warmup.render(res).index("Вентилятор")
    f, t_open = normal(open_at=90, hold=89)

    def fan_dead(t):                       # термостат открылся, потом на ХХ без вентилятора ушла вверх
        return f(t) if t < t_open + 240 else 89 + (t - t_open - 240) / 12
    res = warmup.analyze(curve(fan_dead, seconds=t_open + 240 + 290), "overheat")
    assert keys(res) == ["overheat"] and "вентилятор" in res.verdicts[0][1]


def test_sensor_faults():
    dead = curve(lambda t: -40, seconds=60)
    assert warmup.done(dead) == "sensor" and keys(warmup.analyze(dead)) == ["ect_circuit"]
    f, t_open = normal()
    jumpy = curve(lambda t: f(t) + (15 if 300 <= t < 304 else 0), seconds=t_open + 200)
    assert "ect_jumps" in keys(warmup.analyze(jumpy))
    biased = curve(lambda t: 2 + 5 * t / 60, seconds=600, amb=16)
    assert "ect_bias" in keys(warmup.analyze(biased))
    iat_only = curve(lambda t: 2 + 5 * t / 60, seconds=600, amb=None, iat=16)
    res = warmup.analyze(iat_only)
    assert "ect_bias" in keys(res) and "на впуске" in res.verdicts[0][1]


def test_lambda_and_idle():
    f, t_open = normal()
    slow = curve(f, seconds=t_open + 200, fuel=lambda t: 1 if t < 700 else 2)
    assert "lambda_slow" in keys(warmup.analyze(slow))
    never = curve(f, seconds=t_open + 200, fuel=lambda t: 1)
    assert "так и не включился" in warmup.render(warmup.analyze(never))
    good = warmup.analyze(curve(f, seconds=t_open + 200, fuel=lambda t: 1 if t < 60 else 2))
    assert keys(good) == ["thermostat_ok"] and good.closed_at == 60
    failed = warmup.analyze(curve(f, seconds=t_open + 200, fuel=lambda t: 1 if t < 60 else 8))
    assert "lambda_fail" in keys(failed)
    high = warmup.analyze(curve(f, seconds=t_open + 200, rpm=lambda t: 1300 if t < 300 else 1200))
    assert "idle_high" in keys(high) and high.idle_cold == 1300


def test_incomplete_warm_and_not_started():
    rows = curve(lambda t: 15 + 4 * t / 60, seconds=600)
    res = warmup.analyze(rows, "time")
    assert keys(res) == ["incomplete"] and "до ~85 °C ещё примерно" in res.verdicts[0][1]
    warm = curve(lambda t: 88 + math.sin(t / 30), seconds=300)
    assert warmup.done(warm) == "warm" and keys(warmup.analyze(warm, "warm")) == ["warm"]
    off = curve(lambda t: 15, seconds=100, rpm=lambda t: 0)
    assert warmup.done(off) == "not_started"
    res = warmup.analyze(off, "not_started")
    assert not res.verdicts and "так и не завели" in warmup.render(res)
    stalled = curve(lambda t: 15 + 4 * t / 60, seconds=300, rpm=lambda t: 800 if t < 290 else 0)
    assert warmup.done(stalled) == "stopped"
    assert "мотор заглушили на" in warmup.render(warmup.analyze(stalled, "stopped"))


def test_progress_text():
    rows = curve(lambda t: 15 + 5 * t / 60, seconds=360)
    text = warmup.progress(rows, 1200)
    assert text.startswith("Тест прогрева идёт 6:00 из 20:00") and "растёт 5.0 °C/мин" in text
    assert "до ~85 °C примерно" in text
    hot = curve(lambda t: 100 + t / 30, seconds=300)
    assert "сразу глушить мотор" in warmup.progress(hot, 1200)
    assert "не заведён" in warmup.progress(curve(lambda t: 15, seconds=10, rpm=lambda t: 0), 1200)


def test_job_stop_and_events(tmp_path):
    lock = threading.RLock()
    temps = iter(range(20, 200))
    job = warmup.WarmupJob(lambda: {"ect": float(next(temps)), "rpm": 800.0}, lock, time.monotonic,
                           time.sleep, 0.01, 60, tmp_path / "w.csv")
    job.start()
    deadline = time.monotonic() + 5
    while not job.events and time.monotonic() < deadline:        # дойдёт до 108 - будит ожидающих
        time.sleep(0.01)
    job.stop()
    assert not job.active and "hot" in job.events
    assert job.reason in ("stop", "overheat")
    lines = (tmp_path / "w.csv").read_text(encoding="utf-8-sig").splitlines()
    assert lines[0].startswith("время, с;ОЖ, °C") and len(lines) > 10
    job2 = warmup.WarmupJob(lambda: {"ect": 20.0, "rpm": 800.0}, lock, time.monotonic, time.sleep, 0.01,
                            60, tmp_path / "w2.csv")
    job2.start()
    time.sleep(0.2)
    job2.stop()
    assert job2.reason == "stop" and "остановлен по команде" in job2.status()
    with lock:                                                      # замок занят - замер ждёт, не падает
        job3 = warmup.WarmupJob(lambda: {"ect": 20.0}, lock, time.monotonic, time.sleep, 0.01, 1,
                                tmp_path / "w3.csv")
        job3.start()
        time.sleep(0.1)
        assert job3.active and not job3.rows
    job3.finished.wait(5)
    assert job3.rows and job3.reason == "time"


def test_tool_on_emulator(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session

    def completed():
        # job_status также возвращает промежуточное событие (например, ОЖ достигла 105 °C).
        deadline = time.monotonic() + 20
        while not srv.session.job.finished.is_set():
            remaining = deadline - time.monotonic()
            assert remaining > 0, srv.job_status(wait_seconds=0)
            srv.job_status(wait_seconds=remaining)
        return srv.job_status(wait_seconds=0)

    monkeypatch.setattr(srv, "session", Session(home))
    assert "Фоновых замеров нет" in srv.job_status(wait_seconds=0)
    srv.connect("sim")
    started = srv.warmup_test()
    assert "пошёл фоном" in started and "ОЖ сейчас 15 °C" in started
    out = completed()
    assert "термостат открылся при 88 °C" in out and "в норме" in out and "_warmup.csv" in out
    srv.session.detach()
    srv.connect("sim", "thermostat")
    srv.warmup_test()
    assert "термостат открыт" in completed()
    srv.session.detach()
    srv.connect("sim", "overheat")
    srv.warmup_test()
    out = completed()
    assert "ПЕРЕГРЕВ" in out and "Заглушить мотор" in out
    journal = srv.session.journal_path.read_text(encoding="utf-8")
    assert '"kind": "warmup_test"' in journal and '"overheat"' in journal
    srv.session.detach()


def test_one_job_at_a_time_and_detach_stops(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim")
    lock = srv.session.io
    job = warmup.WarmupJob(lambda: {"ect": 20.0, "rpm": 800.0}, lock, time.monotonic, time.sleep, 0.05,
                           60, home / "x.csv", alive=lambda: srv.session.transport is not None)
    srv.session.job = job
    job.start()
    assert "уже идёт тест прогрева" in srv.warmup_test()
    assert "уже идёт" in srv.live_record(120, "0C")
    assert "Тест прогрева идёт" in srv.job_status(wait_seconds=0.2)
    srv.disconnect()
    assert not job.active


def test_live_record_in_background(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim")
    started = srv.live_record(120, "0C,05", period=1.0)
    assert "фоном на 120 с" in started
    out = srv.job_status(wait_seconds=20)
    assert out.startswith("Записано") and "обороты" in out and ".csv" in out
    srv.session.detach()


def test_tool_over_elm327(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import demo_car, warmup_profile
    from tests.fakes import FakeElm
    car = demo_car()
    fake = FakeElm(car)
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: fake)
    t.open()
    t.sim_clock = lambda: car.clock
    t.sim_sleep = lambda s: setattr(car, "clock", car.clock + max(0.02, s))
    t.simulate_warmup = lambda: warmup_profile(car)
    monkeypatch.setattr(srv, "session", Session(home))
    srv.session.attach(t, already_open=True)
    try:
        assert "пошёл фоном" in srv.warmup_test(period=4)
        assert srv.session.job.finished.wait(timeout=40)
        out = srv.job_status(wait_seconds=0)
    finally:
        srv.session.detach()
    assert "термостат открылся" in out and "в норме" in out
