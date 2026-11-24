"""Мост сам доставляет себе пакеты (bleak для Bluetooth LE): установка, журнал, повтор, тексты."""
import subprocess
import sys
import time
from types import SimpleNamespace

from bridge import extras
from bridge.transports import ble


def test_install_ok_and_failed(tmp_path, monkeypatch):
    monkeypatch.setitem(extras.PACKAGES, "fakepkg_ble", "fakepkg_ble>=1")
    monkeypatch.syspath_prepend(str(tmp_path))
    calls = []

    def runner(cmd, **kw):
        calls.append((cmd, kw))
        (tmp_path / "fakepkg_ble.py").write_text("X = 1\n", encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    assert extras.install("fakepkg_ble", tmp_path, runner) == "ok"
    cmd, kw = calls[0]
    assert cmd[:4] == [sys.executable, "-m", "pip", "install"] and cmd[-1] == "fakepkg_ble>=1"
    assert kw["stdin"] is subprocess.DEVNULL and kw["capture_output"]      # канал MCP не трогаем
    assert extras.last_attempt(tmp_path, "fakepkg_ble")["result"] == "ok"

    def broken(cmd, **kw):
        return SimpleNamespace(returncode=1, stdout="", stderr="Collecting bleak\nERROR: No matching distribution found for bleak")
    assert extras.install("bleak", tmp_path, broken) == "failed: ERROR: No matching distribution found for bleak"
    assert "запусти SETUP заново" in extras.describe("bleak")

    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 300)
    assert extras.install("bleak", tmp_path, slow).startswith("failed: pip не уложился")


def test_background_once_and_no_hammering(tmp_path, monkeypatch):
    monkeypatch.setitem(extras.PACKAGES, "nopkg_xyz", "nopkg_xyz")
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        time.sleep(0.2)
        return SimpleNamespace(returncode=1, stdout="", stderr="ERROR: нет интернета")
    extras.ensure_background(tmp_path, ["nopkg_xyz"], runner)
    assert extras.state("nopkg_xyz") == "installing" and "ставлю сам" in extras.describe("nopkg_xyz")
    for _ in range(50):
        if extras.state("nopkg_xyz").startswith("failed"):
            break
        time.sleep(0.05)
    assert extras.state("nopkg_xyz") == "failed: ERROR: нет интернета"
    extras.ensure_background(tmp_path, ["nopkg_xyz"], runner)       # неудача свежая - не долбим pip
    time.sleep(0.1)
    assert len(calls) == 1 and extras.state("nopkg_xyz").startswith("failed")
    extras.ensure_background(tmp_path, ["json"], runner)            # уже есть - ничего не ставим
    assert extras.state("json") == "ok" and len(calls) == 1


def test_adapters_tells_what_is_going_on(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports import elm327, j2534
    monkeypatch.setattr(srv, "session", Session(home))
    monkeypatch.setattr(j2534, "list_devices", lambda: [])
    monkeypatch.setattr(elm327, "list_serial_ports", lambda: [])
    monkeypatch.setattr(ble, "CLIENT", None)
    monkeypatch.setattr(ble, "SCANNER", None)
    if not ble.available():                                        # здесь bleak нет
        monkeypatch.setitem(extras._state, "bleak", "installing")
        assert "ставлю сам" in srv.adapters()
        assert "модуль для него ставлю сам" in srv.status()

    async def off(timeout=5.0, return_adv=False):
        raise OSError("Bluetooth device is turned off")
    monkeypatch.setattr(ble, "SCANNER", off)
    text = srv.adapters()
    assert "Bluetooth на ноутбуке выключен" in text
    assert "выключен" in ble.explain(RuntimeError("The Bluetooth radio is powered off"))
    assert "не найден Bluetooth" in ble.explain(RuntimeError("No Bluetooth adapters found."))
