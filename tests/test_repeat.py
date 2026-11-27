import shutil
from pathlib import Path

from bridge import experience


def test_repeats_codes_words_and_skipped(tmp_path):
    vin = "XTEST000000000001"
    experience.add_case(tmp_path, vin, "плавают обороты на холостом", ["P0171"])
    experience.close_case(tmp_path, vin, "трещина патрубка", ["шаг 1", "шаг 2", "шаг 3"], "шаг 2")
    r = experience.repeats(tmp_path, vin, "опять плавают обороты", [])
    assert r and r[0]["skipped"] == ["шаг 3"] and r[0]["result"] == "трещина патрубка"
    assert experience.repeats(tmp_path, vin, "", ["P0171"])[0]["codes"] == ["P0171"]
    assert experience.repeats(tmp_path, vin, "стук в подвеске", ["P0300"]) == []
    assert experience.repeats(tmp_path, "XOTHER0000000001", "плавают обороты", ["P0171"]) == []


def test_next_step_says_repeat(tmp_path):
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    old = srv.session
    try:
        for visit in (1, 2):
            srv.session = Session(tmp_path)
            srv.connect("sim", "leak")
            srv.obd_scan()
            srv.diagnose("плавают обороты на холостом, бедная смесь", "idle")
            out = srv.next_step()
            if visit == 1:
                assert "ПОВТОР" not in out
                srv.case_note("дымогенератором во впуск нашли трещину патрубка")
            else:
                assert out.startswith("ПОВТОР: машина уже была")
                assert "трещину патрубка" in out and "НЕ проверяли" in out
            srv.session.detach()
    finally:
        srv.session = old
