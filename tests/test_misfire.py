"""Тест пропусков по цилиндрам (режим 06): эмулятор и разбор на готовых данных."""
import pytest

from bridge import misfire as mf
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_sim_misfire_points_to_cylinder_and_phase(s):
    s.connect("sim", "misfire")
    out = s.misfire_test()
    assert "ВЫВОД: пропуски в цилиндре 3 - и на холостом, и на 2500" in out, out
    assert "поменять местами катушки цилиндров 3 и 4" in out
    assert "компрессия цилиндра 3" in out
    assert "среднее за 10 прошлых поездок: ц1: 0, ц2: 0, ц3: 31, ц4: 0" in out
    path = out.rsplit("Запись: ", 1)[1].strip()
    head = open(path, encoding="utf-8-sig").readline()
    assert "пропуски ц3 (за поездку)" in head


def test_refuses_without_can(s):
    s.connect("sim", "vw-old")
    out = s.misfire_test()
    assert "только по CAN" in out


def test_no_counters_on_healthy_sim(s):
    s.connect("sim")
    out = s.misfire_test()
    assert "не отдаёт счётчики пропусков" in out


def _run(counts_idle, counts_high, cyls=(1, 2, 3, 4), avg=None):
    """Синтетика: ХХ 0-14 с, 2500 16-30 с; счётчики растут на заданное число за фазу."""
    samples = [{"t": float(t), "rpm": 800.0, "ect": 90.0} for t in range(0, 15)]
    samples += [{"t": 15.0, "rpm": 1600.0}]
    samples += [{"t": float(t), "rpm": 2500.0, "ect": 90.0} for t in range(16, 31)]
    base = {c: 5 for c in cyls}
    after_idle = {c: base[c] + counts_idle.get(c, 0) for c in cyls}
    end = {c: after_idle[c] + counts_high.get(c, 0) for c in cyls}
    snaps = [mf.Snapshot(0.0, base, avg or {}), mf.Snapshot(14.0, after_idle, avg or {}),
             mf.Snapshot(16.0, after_idle, avg or {}), mf.Snapshot(30.0, end, avg or {})]
    return mf.analyze(samples, snaps, list(cyls))


def test_only_under_load_starts_with_ignition():
    res = _run({}, {2: 12})
    assert res.verdict == "one" and res.culprits == [2] and res.when == "high"
    assert res.plan[0].startswith("Под нагрузкой")
    text = mf.render(res)
    assert "только на оборотах" in text and "ц2: 12" in text


def test_only_idle_starts_with_injector():
    res = _run({1: 6}, {})
    assert res.when == "idle" and res.plan[0].startswith("На холостом")


def test_pair_of_wasted_spark_coil():
    res = _run({1: 5, 4: 6}, {1: 4, 4: 5})
    assert res.verdict == "pair_coil" and res.culprits == [1, 4]


def test_adjacent_cylinders_point_to_head_gasket():
    res = _run({3: 5, 4: 5}, {3: 3, 4: 4})
    assert res.verdict == "adjacent"
    assert "прокладка ГБЦ" in res.plan[0]


def test_spread_is_random():
    res = _run({1: 3, 2: 2, 3: 3, 4: 2}, {1: 2, 2: 3, 3: 2, 4: 3})
    assert res.verdict == "random" and "mixture_test" in res.plan[0]


def test_nothing_now_but_history():
    res = _run({}, {}, avg={1: 0, 2: 14, 3: 0, 4: 0})
    assert res.verdict == "history" and res.culprits == [2]
    res = _run({}, {})
    assert res.verdict == "none"


def test_counter_reset_counts_from_zero():
    samples = [{"t": float(t), "rpm": 800.0} for t in range(0, 11)]
    snaps = [mf.Snapshot(0.0, {1: 40, 2: 0}), mf.Snapshot(10.0, {1: 6, 2: 0})]
    ph = mf.split(samples, snaps)
    assert ph["idle"].counts == {1: 6}
