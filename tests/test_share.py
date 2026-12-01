"""Общая база опыта: обезличивание, согласие, сборка присланного."""
import json
import sys
from pathlib import Path

import pytest

from bridge import experience, share
from bridge import server as srv
from bridge.session import Session

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    monkeypatch.delenv("GAZIK_SHARE_URL", raising=False)
    yield srv
    srv.session.detach()


def test_bundle_is_anonymous(home):
    vin = "KMHSH81XD8U123456"
    experience.seen(home, vin, brand="hyundai-kia", adapter="sim")
    experience.note(home, vin, f"машина {vin}, хозяин +7 912 345-67-89, обратка 3-й форсунки")
    data = share.bundle(home)
    text = json.dumps(data, ensure_ascii=False)
    assert vin not in text and "345-67-89" not in text
    assert data["cars"][0]["vin10"] == "KMHSH81XD8" and "обратка 3-й форсунки" in data["cars"][0]["notes"][0]


def test_share_needs_consent_and_falls_back_to_outbox(s, home):
    out = s.share()
    assert "не спрашивали" in out
    assert "не согласился" in s.share(send=True)
    out = s.share(consent="да", send=True)
    assert "адрес общей базы не настроен" in out
    assert list((home / "logs" / "share" / "outbox").glob("*_share.json"))


def test_merge_shared(home, monkeypatch):
    import merge_shared as ms
    monkeypatch.setattr(ms, "ROOT", home)
    packet = {"program": "gazik-diagnost", "learned": {"hyundai-kia": {
        "params": {"7E0": {"22 F40C": [{"pos": 0, "size": 2, "name": "Обороты", "scale": 0.25, "offset": 0}]}},
        "notes": [{"t": "2026-11-24", "about": "D4EA", "text": "обратка 3-й форсунки"}],
        "procedures": {"epb_open": {"name": "epb_open", "steps": []}}}},
        "cars": [{"vin10": "KMHSH81XD8", "brand": "hyundai-kia", "support": {"7C6.7CE.22B002": True}}]}
    stat = ms.merge_bundle(packet)
    assert stat == {"params": 1, "notes": 1, "procedures": 1, "support": 1}
    assert ms.merge_bundle(packet)["notes"] == 0                      # повтор не дублируется
    learned = home / "brands" / "hyundai-kia" / "learned"
    assert (learned / "shared" / "epb_open.json").is_file()
    assert not (learned / "epb_open.json").exists()                  # процедура - только на проверку
    assert json.loads((learned / "support_stats.json").read_text())["7C6.7CE.22B002"] == [2, 2]


@pytest.mark.parametrize("stored", [{"enabled": "false"}, {"enabled": 1}, [], {}])
def test_invalid_consent_never_enables_sharing(s, home, stored):
    path = share.folder(home) / "consent.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert share.consent(home) is None
    assert "не согласился" in s.share(send=True)
    assert not (path.parent / "outbox").exists()


def test_disconnect_honours_withdrawal_before_dispatch(s, home, monkeypatch):
    import threading

    s.connect("sim")
    s.share(consent="да")
    workers = []
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", lambda worker: workers.append(worker))
        s.disconnect()
    assert len(workers) == 1
    s.share(consent="нет")
    monkeypatch.setenv("GAZIK_SHARE_URL", "https://example.invalid/share")
    monkeypatch.setattr(share.urllib.request, "urlopen", lambda *a, **kw: pytest.fail("unexpected POST"))
    workers[0].run()
    assert not (share.folder(home) / "outbox").exists()
    assert not (share.folder(home) / "last_sent.json").exists()


def test_withdrawal_during_network_failure_skips_outbox(home, monkeypatch):
    share.set_consent(home, True)
    monkeypatch.setenv("GAZIK_SHARE_URL", "https://example.invalid/share")

    def network_failure(request, timeout):
        share.set_consent(home, False)
        raise OSError("offline")

    monkeypatch.setattr(share.urllib.request, "urlopen", network_failure)
    assert "отменена" in share.send(home, {})
    assert not (share.folder(home) / "outbox").exists()


def test_imported_passport_visible_for_review_only(s, home, monkeypatch, tmp_path_factory):
    import merge_shared as ms

    sender = tmp_path_factory.mktemp("sender")
    learned = sender / "brands" / "vag" / "learned"
    learned.mkdir(parents=True)
    procedure = {
        "kind": "epb", "module": "parking_brake", "status": "verified",
        "module_id": {"supplier": "Bosch", "supplier_hw": "0265956123", "name": "EPB"},
        "steps": [{"send": "22 F1 89"}],
    }
    (learned / "bench_sample.json").write_text(json.dumps(procedure))
    monkeypatch.setattr(ms, "ROOT", home)
    assert ms.merge_bundle(share.bundle(sender))["procedures"] == 1
    inbox = home / "brands/vag/learned/shared"
    (inbox / "broken.json").write_text("{")
    (inbox / "no_passport.json").write_text(json.dumps(dict(procedure, module_id={})))
    out = s.block_catalog(" EPB ")
    assert "на проверку" in out and "Bosch" in out and "0265956123" in out, out
    assert "brands/vag/learned/shared/bench_sample.json" in out
    assert "22 F1 89" not in out and "no_passport" not in out
    assert "Для вида dpf в каталоге пока нет записей" in s.block_catalog("dpf")
    s.connect("sim")
    matches = s.service_find("epb", module="7A0:7A8", brand="sim")
    assert "Bosch" in matches and "пока нет" in matches and "bench_sample" not in matches, matches
    assert "bench_sample" not in s.procedure_list("vag")


def test_exchange_catalog_observations(s, home, tmp_path_factory, monkeypatch):
    import shutil
    from bridge import catalog
    import merge_shared as ms

    s.connect("sim")
    assert "Bosch" in s.service_find("epb", module="7A0:7A8", brand="sim")
    # Эти поля мастерской не должны попасть в раздел наблюдений.
    catalog.record(home, {"supplier": "Bosch", "supplier_hw": "TEST0000000000001"}, "sim", "read", "epb")
    catalog.record(home, {"supplier": "Bosch", "supplier_hw": "79990000000"}, "sim", "read", "epb")
    assert "не согласился" in s.share(send=True)
    assert "пакет сохранён" in s.share(send=True, consent="да")
    packet_path, = (share.folder(home) / "outbox").glob("*.json")
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    observed = {"brand": "sim", "supplier": "Bosch", "hw": "0265956123", "kind": "epb"}
    assert packet["blocks"] == [observed]
    recipient = tmp_path_factory.mktemp("recipient")
    shutil.copytree(home / "brands/sim", recipient / "brands/sim")
    monkeypatch.setattr(ms, "ROOT", recipient)
    monkeypatch.setattr(ms, "done_path", recipient / "logs/share/merged.json")
    assert ms.main(["merge_shared.py", str(packet_path)]) == 0
    assert ms.merge_bundle(packet)["blocks"] == 0
    assert ms.merge_bundle({"program": "gazik-diagnost", "blocks": [
        dict(observed, brand="../other"), dict(observed, supplier=[]), dict(observed, hw="TEST0000000000001")
    ]})["blocks"] == 0
    s.session.detach()
    monkeypatch.setattr(srv, "session", Session(recipient))
    out = s.block_catalog("epb")
    assert "Наблюдения других мастерских" in out and "0265956123" in out and "sim" in out, out
    assert "0265956123" not in s.block_catalog("dpf")
    assert share.bundle(recipient)["blocks"] == []
