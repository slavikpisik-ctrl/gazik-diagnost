"""Дизельный тест (1.25): задание/факт рампы, наддува, VGT, EGR под нагрузкой."""
import json
from concurrent.futures import ThreadPoolExecutor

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
    live = _run(s, "rail")
    name = sorted((home / "logs" / "live").glob("*_diesel.csv"))[-1].name
    again = s.diesel_test(record=name)
    assert "ЕСТЬ ОТСТАВАНИЕ" in again and name in again, again
    assert "Адрес ответа блока OBD — 7E8." in live and "Адрес ответа блока OBD — 7E8." in again


def test_saved_diesel_report_finds_short_drop_while_adapter_is_busy(s, home):
    folder = home / "logs" / "live"
    folder.mkdir(parents=True)
    rows = ["t;rpm;pedal;rail_cmd;rail;boost_cmd;boost"]
    for t in range(12):
        rail = 900 if 4 <= t <= 6 else 1300
        boost = 180 if t == 5 else 220
        rows.append(f"{t},00;2200;90;1300;{rail},50;220;{boost}")
    (folder / "pull_diesel.csv").write_text("\n".join(rows), encoding="utf-8-sig")

    with ThreadPoolExecutor(max_workers=1) as pool, s.session.io:
        result = pool.submit(s.diesel_test, record="logs/live/pull_diesel.csv").result(timeout=3)

    assert "ЕСТЬ ОТДЕЛЬНЫЙ УЧАСТОК ОТКЛОНЕНИЯ" in result
    assert "Адрес ответа блока в записи отсутствует." in result
    assert "4.00–6.00 с (3 замеров)" in result
    assert "задание 1300 бар, факт 900 бар при 2200 об/мин" in result
    assert "Участок отставания наддува" not in result

    (folder / "mixed_diesel.csv").write_text(
        "t;ecu;rpm;pedal;rail_cmd;rail\n0;7E8;2200;90;1300;900\n1;7E9;2200;90;1300;1300\n",
        encoding="utf-8",
    )
    assert "Укажи запись одного блока" in s.diesel_test(record="mixed_diesel.csv")

    (folder / "raw_kwp.csv").write_text("время, с;гр022.2, сырое\n0;[64 47 2B]\n", encoding="utf-8-sig")
    raw_report = s.diesel_test(record="raw_kwp.csv")
    assert "сверь поля и единицы" in raw_report and "Нагрузки не было" not in raw_report


@pytest.mark.parametrize("commands,actual,expected", [
    ([0, 5, 20, 70, 80], [80, 85, 20, 70, 80], ["ok"]),
    ([0, 20, 40, 60, 80], [20, 40, 60, 35, 40], ["vgt", "egr_open"]),
])
def test_diesel_valve_positions_use_paired_measurements(commands, actual, expected):
    rows = [dict(t=i, rpm=2200, pedal=90, egr_cmd=c, egr=a, vgt_cmd=c, vgt=a)
            for i, (c, a) in enumerate(zip(commands, actual))]
    assert diesel.analyse(rows)["codes"] == expected


def test_diesel_compares_command_and_pressure_within_each_sample():
    points = [(900, 1500), (1000, 850), (1100, 950), (1300, 1150), (1400, 1250)]
    result = diesel.analyse([{"rail_cmd": cmd, "rail": act, "rpm": 2200, "pedal": 90} for cmd, act in points])
    assert result["codes"] == ["rail_low"]


@pytest.mark.parametrize("timestamps", [
    [0, 1, 2, 3, 33, 34, 35, 36, 37, 38],
    [0, 1, 2, 3, 3, 4, 5, 6, 7, 8],
    [0, 1, 2, 3, 0, 1, 2, 3, 4, 5],
])
def test_diesel_gap_cannot_extend_a_pressure_drop(timestamps):
    rows = [{"t": t, "rpm": 2200, "pedal": 90, "rail_cmd": 1300,
             "rail": 900 if 2 <= i <= 4 else 1300} for i, t in enumerate(timestamps)]
    result = diesel.analyse(rows)
    assert result["codes"] == ["time_gap"]
    assert not result["confirmed"]
    assert "разрывом записи" in diesel.report(result)
    for row in rows:
        row["rail"] = 1300
    for i in range(6, 9):
        rows[i]["rail"] = 850
    result = diesel.analyse(rows)
    assert "rail_transient" in result["codes"]
    assert f"{timestamps[6]:.2f}–{timestamps[8]:.2f} с" in diesel.report(result)


def test_diesel_csv_time_only_row_breaks_a_series(s, home):
    folder = home / "logs" / "live"
    folder.mkdir(parents=True)
    lines = ["t;ecu;rpm;pedal;rail_cmd;rail"]
    for t in range(11):
        pressure = 900 if t in (2, 3, 5) else 1300
        lines.append(f"{t};;;;;" if t == 4 else f"{t};7E8;2200;90;1300;{pressure}")
    (folder / "missing.csv").write_text("\n".join(lines), encoding="utf-8")
    report = s.diesel_test(record="missing.csv")
    assert "разрывом записи" in report and "7E8" in report


def test_diesel_reports_strongest_sustained_drop():
    pressures = [1300, 1100, 1100, 1100, 1300, 400, 1300, 900, 850, 900]
    rows = [{"t": t, "rpm": 2200, "pedal": 90, "rail_cmd": 1300, "rail": pressure}
            for t, pressure in enumerate(pressures)]
    report = diesel.report(diesel.analyse(rows))
    assert "7.00–9.00 с (3 замеров)" in report
    assert "задание 1300 бар, факт 850 бар при 2200 об/мин" in report


def test_relative_rail_gap_uses_each_positive_setpoint():
    pairs = [(300, 260), (400, 340), (1000, 890), (1200, 1180), (1500, 1470)]
    rows = [{"rpm": 1900, "load": 90, "rail_cmd": cmd, "rail": act} for cmd, act in pairs]
    zero = {"rpm": 1900, "load": 90, "rail_cmd": 0, "rail": 300}
    result = diesel.analyse(rows + [zero] * 5)
    assert result["codes"] == ["rail_low"] and "11 %" in diesel.report(result)
    assert not diesel.analyse([zero] * 5)["confirmed"]


def test_diesel_episode_affects_only_its_channel(tmp_path):
    from bridge import brain
    rows = [{"t": t, "rpm": 2200, "pedal": 90, "rail_cmd": 1300, "rail": 900 if 3 <= t < 6 else 1300,
             "boost_cmd": 200, "boost": 200} for t in range(10)]
    result = diesel.analyse(rows)
    assert result["codes"] == ["transient", "rail_transient"]
    path = tmp_path / "drive.jsonl"
    path.write_text(json.dumps({"kind": "diesel_test", "verdicts": result["codes"]}), encoding="utf-8")
    assert brain.scores(brain.read_journal(path)) == {"fuel_delivery": 2}
    for row in rows:
        row["boost"] = 170
    assert set(diesel.analyse(rows)["codes"]) == {"boost_low", "rail_transient"}
    for row in rows:
        row["rail"] = 1300
        row["boost"] = 170 if row["t"] < 3 else 200
    assert diesel.analyse(rows)["codes"] == ["transient", "boost_transient"]


def test_diesel_distinguishes_sparse_coverage_from_absent_signals():
    loaded = {"rpm": 2200, "pedal": 90}
    rail = {**loaded, "rail_cmd": 1300, "rail": 900}
    boost = {**loaded, "boost_cmd": 220, "boost": 220}
    assert diesel.analyse([rail] * 4)["codes"] == ["few_samples"]
    assert diesel.analyse([rail] * 3 + [loaded] * 2)["codes"] == ["few_pairs"]
    assert diesel.analyse([loaded] * 5)["codes"] == ["no_cmd"]
    partial = diesel.report(diesel.analyse([rail] * 3 + [boost] * 5))
    assert "рампа — 3" in partial and "Наддув под нагрузкой" in partial


def test_next_step_lowers_only_measured_diesel_hypotheses(tmp_path):
    from bridge import brain

    rows = [{"rpm": 2200, "pedal": 90, "boost_cmd": 220, "boost": 220}] * 5
    result = diesel.analyse(rows)
    assert result["confirmed"] == ["boost"]
    assert "по измеренным каналам" in result["verdict"]
    journal = tmp_path / "drive.jsonl"
    diagnosed = {"kind": "diagnose", "causes": [["fuel_delivery", 7], ["boost", 6], ["egr", 4]]}
    old = {"kind": "diesel_test", "verdicts": ["ok"]}
    current = {"kind": "diesel_test", "verdicts": result["codes"], "confirmed": result["confirmed"]}
    journal.write_text("\n".join(json.dumps(row) for row in (diagnosed, old, current)), encoding="utf-8")
    assert brain.scores(brain.read_journal(journal)) == {"fuel_delivery": 7, "boost": 3, "egr": 4}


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
