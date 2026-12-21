"""1.37.1: электромобили из ev-obd-pids (Apache-2.0) - формулы «как в Torque» считаются без eval."""
from pathlib import Path

from bridge import signaldb as s

ROOT = Path(__file__).resolve().parent.parent


def test_formulas():
    assert s.eval_expr("((A*256+B)-6015)/10", bytes([0x19, 0x00])) == 38.5
    assert s.eval_expr("(A==6)||(A==7)", bytes([7])) == 1
    assert s.eval_expr("Signed(A)-40", bytes([200])) == -96
    assert s.eval_expr("{A:3}", bytes([8])) == 1
    assert s.eval_expr("INT16(A:B)*0.1", bytes([1, 0])) == 25.6
    assert s.eval_expr("((an<<24)+(ao<<16)+(ap<<8)+aq)/10", bytes(39) + bytes([0, 0, 1, 0])) == 25.6
    assert s.eval_expr("{voltage}*{current}/1000", b"", {"voltage": 400, "current": 10}) == 4
    assert s.eval_expr("A*256+B", bytes([1])) is None                 # мало байт - не «0»


def test_formulas_from_internet_cannot_run_code():
    for bad in ('__import__("os").system("x")', "A.__class__", "(lambda: 1)()", "open('x')", "A**99999999",
                "[A]*99999999"):
        assert s.eval_expr(bad, bytes([1, 2, 3])) is None, bad


def test_deepal_in_changan_dictionary():
    repos = s.find_repos(ROOT, "changan", "S05")
    assert "Deepal-S05 EV-ABRP" in repos
    cmd = next(c for c in s.commands(ROOT, "Deepal-S05 EV-ABRP") if c.pid == "F22F")
    assert cmd.hdr == "7A1" and cmd.svc == "22"
    out = s.decode(cmd, bytes.fromhex("62F22F50"))
    (name, value, unit), = out.values()
    assert value == 0x50 and unit == "%" and "SOC" in name


def test_every_ev_formula_parses():
    import json
    for f in (ROOT / "signals" / "evpids").glob("*.json"):
        for c in json.loads(f.read_text("utf-8"))["default"]["commands"]:
            for sig in c["signals"]:
                v = s.eval_expr(sig["fmt"]["expr"], bytes(range(1, 255)), {"voltage": 400, "current": 10})
                assert v is not None, (f.name, sig["fmt"]["expr"])
