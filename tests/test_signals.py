"""Базы сигналов (OBDb, opendbc) и опыт машин."""
import json

import pytest

from bridge import server as srv
from bridge import signaldb as sd
from bridge.session import Session
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ответ щитка Santa Fe на 22 B002 из тестов OBDb (топливо 38 л, напряжение 12,27 В)
B002 = bytes.fromhex("62B002D00000004C9D00000000F81E")


@pytest.fixture
def s(home, monkeypatch):
    import shutil
    shutil.copytree(ROOT / "signals" / "obdb", home / "signals" / "obdb",
                    ignore=lambda d, names: [n for n in names if n.endswith(".json")
                                             and n not in ("Hyundai-Santa-Fe.json", "Hyundai.json", "Kia.json")])
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def test_decode_matches_obdb_test_case():
    cmd = next(c for c in sd.commands(ROOT, "Hyundai-Santa-Fe", 2020) if c.key == "7C6.7CE.22B002")
    vals = {k: v[1] for k, v in sd.decode(cmd, B002).items()}
    assert vals["SANTAFE_FLI_VOL"] == 38 and abs(vals["SANTAFE_CLUSTER_VOLTAGE"] - 12.26562) < 1e-4


def test_find_repos_by_brand_key():
    found = sd.find_repos(ROOT, "hyundai-kia", "Santa Fe")
    assert found[0] == "Hyundai-Santa-Fe" and "Hyundai" in found
    assert sd.year_ok({"to": 2013}, 2008) and not sd.year_ok({"from": 2014}, 2008)
    assert sd.year_ok({"to": 2023, "years": [2025], "from": 2027}, 2025)


def test_signals_read_on_sim_remembers_support(s, home):
    s.connect("sim", "kia")
    s.obd_scan()                                         # VIN -> опыт машины
    car = s.session.transport.car
    car.ecu("cluster").dids[0xB002] = B002[3:]
    out = s.signals_find("Hyundai", "Santa Fe", 2020, "fuel level")
    assert "7C6->7CE 22 B002" in out
    out = s.signals_read("Hyundai", "Santa Fe", 2020, "fuel level voltage")
    assert "Fuel level: 38 л" in out, out
    s.signals_read("Hyundai", "Santa Fe", 2020, "", limit=15)
    rec = json.loads(next((home / "logs" / "garage").glob("*.json")).read_text(encoding="utf-8"))
    assert rec["support"]["7C6.7CE.22B002"] is True
    assert any(v is False for v in rec["support"].values())          # чего блоки не знают - запомнено


def test_case_note_and_garage(s, home):
    s.connect("sim", "kia")
    first = s.obd_scan()
    assert "Знакомая машина" not in first
    out = s.case_note("забита обратка 3-й форсунки, после замены едет", brand="hyundai-kia",
                      about="D4EA", general=True)
    assert "к машине" in out and "в выводы марки hyundai-kia" in out
    again = s.obd_scan()
    assert "Знакомая машина" in again and "обратка 3-й форсунки" in again
    g = s.garage("hyundai-kia", "D4EA")
    assert "[D4EA] забита обратка" in g


def test_dbc_decode_intel_and_motorola(tmp_path):
    dbc = tmp_path / "x.dbc"
    dbc.write_text('BO_ 832 ENG: 8 ECU\n SG_ RPM : 0|16@1+ (0.25,0) [0|16000] "rpm" X\n'
                   ' SG_ TEMP : 23|8@0+ (1,-40) [-40|215] "C" X\n\n', encoding="utf-8")
    msgs = sd.parse_dbc(str(dbc))
    data = (3200).to_bytes(2, "little") + bytes([130]) + b"\x00" * 5
    rpm, temp = msgs[832].signals
    assert rpm.value(data) == 800 and temp.value(data) == 90
    assert sd.dbc_for(ROOT, "hyundai-kia")


def test_functional_reply_uses_catalogue_ecu_and_recovers_after_silence(s, home):
    from bridge.transports.sim import SimEcu
    from bridge import experience

    cmds = [{"hdr": "7DF", "rax": "7E9", "cmd": {"01": "31"},
             "signals": [{"id": "DIST", "name": "Distance", "fmt": {"len": 16}}]}]
    cmds.append({"hdr": "7DF", "cmd": {"01": "31"},
                 "signals": [{"id": "ENGINE_DIST", "name": "Engine distance", "fmt": {"len": 16}}]})
    catalogue = home / "signals/obdb/Bench.json"
    catalogue.write_text(json.dumps({"default": {"commands": cmds}}))
    s.connect("sim")
    s.obd_scan()
    engine = s.session.transport.car.ecu("engine")
    engine.obd_pids[0x31] = bytes.fromhex("BD18")
    key = "7DF.7E9.0131"
    experience.remember_support(home, s.session.vin, {key: False})
    assert "Distance:" not in s.signals_read("Bench")
    gearbox = SimEcu("gearbox", 0x7E1, 0x7E9, obd=True, obd_pids={0x31: bytes.fromhex("AC8F")})
    s.session.transport.car.ecus.append(gearbox)
    out = s.signals_read("Bench")
    assert "Distance: 44175" in out
    s.session.transport.car.ecus.remove(gearbox)
    s.session.transport.car.ecus.insert(0, gearbox)
    assert "Engine distance: 48408" in s.signals_read("Bench")
    assert experience.support(home, s.session.vin)[key] is True
