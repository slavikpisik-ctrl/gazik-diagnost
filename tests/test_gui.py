"""Окно для человека: страница и кнопки поверх тех же функций моста (на эмуляторе)."""
import json
import threading
import urllib.error
import urllib.request

import pytest

from bridge import gui
from bridge import server as srv
from bridge.session import Session


@pytest.fixture
def base(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    monkeypatch.setattr(gui, "APP", gui.App())
    httpd = gui.make_server(0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    srv.session.detach()


def get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8")


def post(url, body, headers=None):
    req = urllib.request.Request(url, json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


def act(base, action, **params):
    return post(base + "/api/run", {"action": action, "params": params})


def test_page_and_lists(base):
    page = get(base + "/")
    assert "Газик Диагност" in page and "Ошибки всех блоков" in page
    ads = json.loads(get(base + "/api/adapters"))
    assert any(a["adapter"] == "sim" and a["port"] == "leak" for a in ads)
    brands = json.loads(get(base + "/api/brands"))
    assert {"key": "vag", "title": "VW / Skoda / Audi / Seat"} in brands
    mods = json.loads(get(base + "/api/modules/vag"))
    assert any(m["key"] == "engine" and m["name"].startswith("[01]") for m in mods)
    st = json.loads(get(base + "/api/state"))
    assert st["connected"] is False


def test_buttons_on_emulator(base):
    r = act(base, "connect", adapter="sim", port="leak")
    assert r["text"].startswith("Подключено") and r["state"]["connected"]
    assert r["state"]["volts"] is not None
    r = act(base, "check")
    assert "P0171" in r["text"] and r["state"]["brand"] == "sim"
    assert "Подсос" in act(base, "diagnose", symptoms="плавают обороты", stage="idle")["text"]
    assert "обороты" in act(base, "live")["text"]
    rec = act(base, "record", seconds="1")["text"]
    assert "Записано" in rec and ".csv" in rec
    assert "ответили" in act(base, "modules")["text"]
    assert "Ответили блоков" in act(base, "dtcs")["text"]
    assert "7E8" in act(base, "clear", module="obd", reason="тест")["text"]
    assert act(base, "disconnect")["state"]["connected"] is False


def test_old_vag_button(base):
    r = act(base, "connect", adapter="sim", port="demo", old_vag="1")
    assert "TP2.0" in r["text"] and r["state"]["old_vag"] and r["state"]["brand"] == "vag"
    assert "ответили: 5" in act(base, "modules")["text"]
    assert "группа 001" in act(base, "live")["text"]
    assert "гр001.1" in act(base, "record", seconds="1")["text"]


def test_needs_brand(base):
    act(base, "connect", adapter="sim", port="demo")
    gui.APP.brand = ""
    assert "Выбери марку" in act(base, "dtcs")["text"]


def test_foreign_pages_are_refused(base):
    with pytest.raises(urllib.error.HTTPError) as e:
        post(base + "/api/run", {"action": "disconnect"}, {"Origin": "http://evil.example"})
    assert e.value.code == 403
    with pytest.raises(urllib.error.HTTPError):
        get(base + "/api/state", {"Host": "evil.example"})


def test_monitor_observes_separate_bridge(base):
    import os
    import subprocess
    import sys

    assert "/logo.svg" in get(base + "/monitor")
    assert "<svg" in get(base + "/logo.svg")
    assert json.loads(get(base + "/api/activity"))["events"] == []
    env = dict(os.environ, GAZIK_HOME=str(srv.session.home))
    subprocess.run([sys.executable, "-c",
                    "from bridge import server as s; s.connect('sim', 'leak'); "
                    "s.obd_scan(); s.disconnect()"], env=env, check=True, timeout=30)
    data = json.loads(get(base + "/api/activity"))
    assert data["state"]["source"] == "MCP" and not data["state"]["attached"]
    assert data["current"] is None
    assert any(e.get("category") == "bus" and e.get("tx") for e in data["events"])
    start = next(e for e in data["events"] if e.get("detail") == "obd_scan")
    end = next(e for e in data["events"] if e.get("call") == start["call"] and e["phase"] == "end")
    assert isinstance(end["duration_ms"], int) and end["duration_ms"] >= 0
    assert json.loads(get(base + "/api/state"))["connected"] is False


def test_monitor_shows_value_for_each_reply():
    from bridge.monitor import exchange
    row = exchange({"t": 4, "kind": "functional", "tx": "7DF", "req": "010C",
                    "resp": ["7E8:410C0FA0", "7E9:7F0111"]})
    assert "1000" in row["detail"] and "7E9 · отказ 11" in row["detail"] and row["error"]


def test_monitor_shows_stage_while_full_check_waits_for_ecu(base, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from bridge import jobs

    srv.connect("sim", "leak")
    saw_stage = threading.Event()
    resume = threading.Event()
    original_scan = srv._obd_scan

    def scan(t):
        saw_stage.set()
        assert resume.wait(10)
        return original_scan(t)

    monkeypatch.setattr(srv, "_obd_scan", scan)
    monkeypatch.setattr(jobs, "ON_STATE", [srv.session.publish_state])
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(srv.full_check)
        try:
            assert saw_stage.wait(5)
            srv.session.publish_state()
            nested = srv.session.activity.start("read_dtcs")
            current = json.loads(get(base + "/api/activity"))["current"]
            srv.session.activity.end("read_dtcs", nested, "Ответ получен")
            assert current["title"] == "полная проверка"
            assert current["detail"] == "VIN, коды и готовность по OBD"
        finally:
            resume.set()
        assert "== Разбор ==" in result.result(timeout=30)
    data = json.loads(get(base + "/api/activity"))
    assert data["current"] is None
    assert any(e.get("phase") == "progress" and e["detail"] == "живые данные и разбор" for e in data["events"])


def test_history_page_without_adapter(base):
    from bridge.diagnose import Snapshot
    snap = Snapshot(ts=1000, stage="idle", pending=["P0171"])
    snap.save(srv.session.home / "logs" / "diag")
    assert "/history" in get(base + "/monitor") and "Архив диагностик" in get(base + "/history")
    name = json.loads(get(base + "/api/history?q=P0171"))["rows"][0]["name"]
    assert "P0171" in post(base + "/api/history/review", {"name": name})["text"]
    url = post(base + "/api/history/report", {"name": name, "findings": "Проверить впуск"})["url"]
    assert "Проверить впуск" in get(base + url)
    assert not json.loads(get(base + "/api/state"))["connected"]


def test_monitor_keeps_measurement_visible_while_polling(base, monkeypatch):
    from bridge import jobs

    srv.connect("sim")
    session = srv.session
    monkeypatch.setattr(jobs, "ON_STATE", [session.publish_state])
    # Удержать часы эмулятора, чтобы короткий тест успел увидеть незавершённый замер.
    resume = threading.Event()
    sleep = session.transport.sim_sleep

    def hold_sleep(seconds):
        resume.wait(5)
        sleep(seconds)

    monkeypatch.setattr(session.transport, "sim_sleep", hold_sleep)
    try:
        srv.warmup_test()
        job = session.job
        assert job and not job.finished.is_set()
        activity = session.activity
        waiting = threading.Event()
        release = threading.Event()

        def wait_for_poll(seconds):
            waiting.set()
            release.wait(seconds)

        monkeypatch.setattr(job, "wait", wait_for_poll)
        poll = threading.Thread(target=srv.job_status, kwargs={"wait_seconds": 5})
        poll.start()
        try:
            assert waiting.wait(2)
            current = json.loads(get(base + "/api/activity"))["current"]
            assert current["title"] == job.title
        finally:
            release.set()
            poll.join(5)
        for _ in range(180):
            srv.job_status(wait_seconds=0)
        assert activity.path.stat().st_size > 65536
        current = json.loads(get(base + "/api/activity"))["current"]
        assert current["title"] == job.title
    finally:
        resume.set()
        srv.job_status(stop=True)
    assert json.loads(get(base + "/api/activity"))["current"] is None


def test_monitor_reads_legacy_activity(home):
    from bridge.monitor import snapshot

    folder = home / "logs" / "activity"
    folder.mkdir(parents=True)
    rows = [
        {"t": 1, "category": "action", "phase": "start", "call": "job-1", "title": "замер"},
        {"t": 2, "category": "action", "phase": "start", "call": "poll", "detail": "job_status"},
    ]
    (folder / "old.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    assert snapshot(home, "old")["current"] == rows[0]
