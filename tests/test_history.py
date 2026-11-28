import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from bridge import history, server as srv
from bridge.diagnose import Snapshot
from bridge.session import Session


@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(tmp_path))
    return tmp_path / "logs" / "diag"


def sample(ts=100, **fields):
    return Snapshot(ts, **dict({"stage": "idle", "vin": "XSIMCAR0000000001"}, **fields))


def test_legacy_search_and_offline_comparison(folder):
    folder.mkdir(parents=True)
    first = sample(stored=["P0171"], live={"05": 80, "0C": 790}, symptoms="Троит утром").__dict__.copy()
    del first["visit"]
    (folder / "old.json").write_text(json.dumps(first), "utf-8")
    (folder / "bad.json").write_text("{", "utf-8")
    second = sample(102, pending=["P0171"], live={"05": 84, "42": 14}).save(folder)
    rows, skipped = history.listing(folder, "троит 000001 p0171", 5)
    assert skipped == 1 and [r["name"] for r in rows] == ["old"]
    assert "old" in srv.snapshot_list("утром")
    assert "температура ОЖ: 80 °C" in srv.snapshot_review("old")
    diff = srv.snapshot_review(second.stem, "old.json")
    assert "Сохранённые · ушли: P0171" in diff and "Ожидающие · появились: P0171" in diff
    assert "80 → 84 °C" in diff and "обороты" not in diff
    assert "позже" in srv.snapshot_review("old", second.stem)
    assert "два разных" in srv.snapshot_review("old.json", "old")
    assert "ОШИБКА" in srv.snapshot_review("../old")


def test_vehicle_identity_and_same_second_writes(folder):
    with ThreadPoolExecutor(max_workers=3) as pool:
        names = list(pool.map(lambda _: sample().save(folder).stem, range(5)))
    assert len(set(names)) == 5 and all(history.read(folder, name).ts == 100 for name in names)
    assert "разные VIN" in srv.snapshot_review(sample(101, vin="XSIMCAR0000000002").save(folder).stem, names[0])
    unknown = sample(102, vin="").save(folder)
    assert "не подтверждена" in srv.snapshot_review(unknown.stem, names[0])
    assert "Сравнение" in history.comparison(sample(vin="", visit="visit"), sample(vin="", visit="visit"))


def test_report_uses_selected_visit_and_keeps_prior_prints(folder):
    sessions = folder.parent / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "prior.jsonl").write_text('{"kind":"battery_test"}\n', "utf-8")
    current = sessions / "today.jsonl"
    current.write_text('{"kind":"misfire_test"}\n', "utf-8")
    srv.session.journal_path = current
    old = sample(100, visit="prior.jsonl").save(folder)
    newer = sample(101, vin="XSIMCAR0000000002", visit=current.name).save(folder)
    srv.session.last_snapshot = newer.stem
    text = srv.report("Вывод <мастера>", snapshot=old.stem)
    path = Path(text.split(": ", 1)[1].splitlines()[0])
    html = path.read_text("utf-8")
    assert "АКБ, стартер" in html and "пропусков зажигания" not in html
    assert "XSIMCAR0000000001" in html and "XSIMCAR0000000002" not in html
    assert "&lt;мастера&gt;" in html and "<svg" in html and "Дата замера" in html
    assert srv.report("Повтор", snapshot=old.stem) != text and path.read_text("utf-8") == html
    assert "не найден" in srv.report("Вывод", snapshot="missing")


def test_diagnose_archives_engine_when_gearbox_replies_first(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim")
    obd = srv._obd
    def gearbox_first(t, req, *args):
        replies = obd(t, req, *args)
        if req[0] == 1 and len(req) > 2:
            return [(0x7E9, bytes([0x41, 5, 45]))]
        if req == bytes([1, 5]):
            return [(0x7E9, bytes([0x41, 5, 45])), (0x7E8, bytes([0x41, 5, 129]))]
        return replies
    monkeypatch.setattr(srv, "_obd", gearbox_first)
    try:
        srv.diagnose()
        assert history.read(home / "logs" / "diag", srv.session.last_snapshot).get(5) == 89
    finally:
        srv.session.detach()

