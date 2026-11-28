"""Автопоиск параметров (1.21): перебор DID, запись с OBD, сопоставление, черновик словаря «(?)»."""
import json

import pytest

from bridge import hunt, learn
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def _wait(s):
    res = s.job_status(wait_seconds=30)
    for _ in range(20):
        if "идёт" not in res.split("\n")[0]:
            break
        res = s.job_status(wait_seconds=30)
    return res


def test_parse_ranges():
    assert hunt.parse_ranges("0100-0102, F40C", False) == [0x0100, 0x0101, 0x0102, 0xF40C]
    assert len(hunt.parse_ranges("", True)) == 254
    with pytest.raises(ValueError):
        hunt.parse_ranges("01-1FF", True)


def test_corr():
    assert hunt.corr([1, 2, 3, 4], [2, 4, 6, 8]) == pytest.approx(1.0)
    assert hunt.corr([1, 2, 3, 4], [5, 5, 5, 5]) == 0.0


def test_scan_then_hunt_finds_rpm_and_load(s, home):
    s.connect("sim")
    out = s.param_scan("sim", "engine", "0100-01FF, 0300-0303")
    assert "фоном" in out
    res = _wait(s)
    assert "отвечают" in res and "22 0110" in res, res
    scan = json.loads(hunt.scan_path(home, "sim", 0x7E0).read_text("utf-8"))
    assert {"22 0110", "22 0112", "22 0114", "22 0300"} <= set(scan["found"])
    rep = s.param_hunt("sim", "engine", seconds=45, fresh=True)
    assert "22 0110 поле 0:2 = Обороты" in rep and "x0.25" in rep, rep
    assert "22 0112 поле 1:1 = Расчётная нагрузка (?), %: x0.392157," in rep, rep
    assert "22 0114" in rep and "ни с чем не совпали" in rep
    store = learn.params_for(home, "sim", 0x7E0, "22 0110")
    assert store and store[0]["name"].endswith("(?)") and store[0]["scale"] == 0.25
    live = s.live_record(seconds=1, what="0110", brand="sim", module="engine", period=0.05)
    assert "(?)" in live and "22 0110" in live, live


def test_hunt_keeps_human_names(s, home):
    learn.save_param(home, "sim", 0x7E0, "22 0110", {"pos": 0, "size": 2, "signed": False, "scale": 0.25,
                                                      "offset": 0, "name": "Обороты двигателя", "unit": "об/мин"})
    s.connect("sim")
    s.param_scan("sim", "engine", "0110-0114")
    _wait(s)
    s.param_hunt("sim", "engine", seconds=45, fresh=True)
    names = [sp["name"] for sp in learn.params_for(home, "sim", 0x7E0, "22 0110")]
    assert names == ["Обороты двигателя"], names


def test_hunt_needs_scan(s):
    s.connect("sim")
    try:
        out = s.param_hunt("sim", "engine", seconds=5)
    except Exception as exc:                       # noqa: BLE001 - _safe может и вернуть текст
        out = str(exc)
    assert "сначала param_scan" in out, out


def test_scan_does_not_block_other_tools(s, home, monkeypatch):
    """Перебор держит замок адаптера на запрос, а не на всё время: другой инструмент
    не ждёт конца перебора (на живой машине вызов обрывался, мост перезапускали, итог терялся)."""
    import time
    s.connect("sim")
    tr = srv.session.transport
    fast = tr.request

    def slow(*a, **kw):                            # как живой блок: ~5 ответов в секунду не нужно,
        time.sleep(0.01)                           # хватит, чтобы перебор шёл десятки секунд
        return fast(*a, **kw)
    monkeypatch.setattr(tr, "request", slow)
    s.param_scan("sim", "engine", "0100-0FFF")
    time.sleep(0.3)
    t0 = time.monotonic()
    out = s.uds_read("sim", "engine", "22 F1 90")
    took = time.monotonic() - t0
    assert "ЗАНЯТО" not in out and took < 5, (took, out)
    first = s.job_status(wait_seconds=0)
    assert "идёт" in first, first
    s.job_status(stop=True)


def test_scan_saves_as_it_goes(s, home, monkeypatch):
    """Найденное пишется в файл по ходу: перезапуск моста посреди перебора его не теряет."""
    import time
    monkeypatch.setattr(srv.ScanJob, "SAVE_EVERY", 0.0)
    s.connect("sim")
    s.param_scan("sim", "engine", "0100-0FFF")
    path = hunt.scan_path(home, "sim", 0x7E0)
    for _ in range(100):
        if path.is_file() and "22 0110" in json.loads(path.read_text("utf-8")).get("found", {}):
            break
        time.sleep(0.1)
    data = json.loads(path.read_text("utf-8"))
    assert "22 0110" in data["found"], data
    s.job_status(stop=True)


def test_busy_adapter_answers_instead_of_hanging(s, home, monkeypatch):
    """Адаптер держит долгая работа - инструмент честно говорит «занято», а не висит."""
    import threading
    monkeypatch.setattr(srv, "IO_WAIT", 0.2)
    s.connect("sim")
    held, release = threading.Event(), threading.Event()

    def hold():
        with srv.session.io:
            held.set()
            release.wait(5)
    th = threading.Thread(target=hold)
    th.start()
    held.wait(2)
    try:
        out = s.uds_read("sim", "engine", "22 F1 90")
    finally:
        release.set()
        th.join(5)
    assert out.startswith("ЗАНЯТО"), out
    assert "ЗАНЯТО" not in s.uds_read("sim", "engine", "22 F1 90")
