"""Мост 64 бит + драйвер J2534 32 бит: помощник в отдельном процессе, вызовы по JSON."""
import hashlib
import io
import sys
import time
import zipfile
from pathlib import Path

import pytest

from bridge import extras
from bridge.transports import j2534
from bridge.transports.base import TransportError

ROOT = str(Path(__file__).resolve().parents[1])


def helper_cmd(factory: str):
    boot = (f"import sys;sys.path.insert(0,{ROOT!r});"
            "from bridge.j2534_helper import main;"
            "from tests.fakes import FakeJ2534Api;"
            "from bridge.transports.sim import demo_car;"
            f"sys.exit(main(sys.argv, api_factory={factory}))")
    return [sys.executable, "-u", "-c", boot, "SM2.dll"]


def test_helper_end_to_end_obd(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    api = j2534.RemoteJ2534Api(sys.executable, "SM2.dll",
                               cmd=helper_cmd("lambda dll: FakeJ2534Api(demo_car())"))
    assert api.bits == 64
    t = j2534.J2534Transport(api=api, label="SM2 USB")
    monkeypatch.setattr(srv, "session", Session(home))
    srv.session.attach(t, already_open=False)
    assert "через 64-битного помощника" in t.describe()
    scan = srv.obd_scan()
    assert "P0171" in scan and "VIN" in scan, scan
    assert t.voltage() is not None
    srv.session.detach()
    api.shutdown()
    with pytest.raises(TransportError, match="недоступен|завершился"):
        api.read_vbatt(1)


def test_helper_errors_keep_j2534_codes():
    api = j2534.RemoteJ2534Api(sys.executable, "SM2.dll",
                               cmd=helper_cmd("lambda dll: FakeJ2534Api(demo_car(), reject_can_id_both=True)"))
    dev = api.open()
    with pytest.raises(j2534.RemoteJ2534Error) as err:
        api.connect(dev, j2534.CAN, j2534.CAN_ID_BOTH, 500000)
    assert err.value.code == j2534.ERR_INVALID_FLAGS and "подключение к шине" in str(err.value)
    assert isinstance(err.value, j2534.J2534Error)
    with pytest.raises(TransportError, match="не положен"):
        api._call("format_disk")
    chan = api.connect(dev, j2534.CAN, 0, 500000)                 # после ошибки помощник жив
    assert isinstance(chan, int)
    api.shutdown()


def test_helper_cannot_load_driver():
    with pytest.raises(TransportError, match="не загрузил драйвер: нет такой DLL"):
        j2534.RemoteJ2534Api(sys.executable, "SM2.dll",
                             cmd=helper_cmd("lambda dll: (_ for _ in ()).throw(OSError('нет такой DLL'))"))


def test_find_python_and_pick_device(monkeypatch):
    j2534.forget_python_cache()
    monkeypatch.setenv("GAZIK_PY64", sys.executable)
    assert j2534.find_python(64) == sys.executable
    j2534.forget_python_cache()
    if sys.platform != "win32":
        assert j2534.find_python(32) is None
    devs = [{"name": "SM2 USB", "vendor": "Scanmatik", "dll": "x.dll", "dll_bits": 32, "usable": False,
             "helper": None}]
    monkeypatch.setattr(j2534, "list_devices", lambda: devs)
    with pytest.raises(TransportError, match="мост скачивает его сам"):
        j2534.pick_device()
    devs[0].update(usable=True, helper="C:/py32/python.exe")
    assert j2534.pick_device("sm2")["helper"] == "C:/py32/python.exe"


def fake_zip(with_exe=True) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("python.exe" if with_exe else "readme.txt", b"MZ fake")
        z.writestr("python311.zip", b"stdlib")
    return buf.getvalue()


class FakeResp:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self.data


def test_embedded_python_download(tmp_path, monkeypatch):
    data = fake_zip()
    monkeypatch.setitem(extras.PY32, "md5", hashlib.md5(data).hexdigest())
    urls = []

    def opener(url, timeout=0):
        urls.append(url)
        return FakeResp(data)
    assert extras.install_embedded_python(tmp_path, opener) == "ok"
    assert (tmp_path / ".py32" / "python.exe").read_bytes() == b"MZ fake"
    assert urls == ["https://www.python.org/ftp/python/3.11.9/python-3.11.9-embed-win32.zip"]
    bad = extras.install_embedded_python(tmp_path / "x", lambda url, timeout=0: FakeResp(b"evil"))
    assert bad.startswith("failed: контрольная сумма") and not (tmp_path / "x" / ".py32").exists()
    monkeypatch.setitem(extras.PY32, "md5", hashlib.md5(fake_zip(False)).hexdigest())
    res = extras.install_embedded_python(tmp_path / "y", lambda url, timeout=0: FakeResp(fake_zip(False)))
    assert res.startswith("failed: python.exe после распаковки не найден") and "readme.txt" in res
    assert not list((tmp_path / "y").glob(".py32*")) and not (tmp_path / "y" / "logs" / "python32.lock").exists()


def test_embedded_python_in_subfolder(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("python-3.11.9-embed-win32/python.exe", b"MZ sub")
        z.writestr("python-3.11.9-embed-win32/python311.zip", b"stdlib")
    data = buf.getvalue()
    monkeypatch.setitem(extras.PY32, "md5", hashlib.md5(data).hexdigest())
    assert extras.install_embedded_python(tmp_path, lambda url, timeout=0: FakeResp(data)) == "ok"
    assert (tmp_path / ".py32" / "python.exe").read_bytes() == b"MZ sub"
    assert (tmp_path / ".py32" / "python311.zip").exists()


def test_two_bridges_do_not_break_each_other(tmp_path, monkeypatch):
    """1.11.2 на ноуте: два моста стартуют разом и стирали друг другу распаковку."""
    import threading
    data = fake_zip()
    monkeypatch.setitem(extras.PY32, "md5", hashlib.md5(data).hexdigest())
    gate = threading.Event()
    downloads = []

    def opener(url, timeout=0):
        downloads.append(url)
        gate.wait(2)
        return FakeResp(data)
    results = []
    threads = [threading.Thread(target=lambda: results.append(extras.install_embedded_python(tmp_path, opener)))
               for _ in range(2)]
    for t in threads:
        t.start()
    time.sleep(0.3)
    gate.set()
    for t in threads:
        t.join(10)
    assert results == ["ok", "ok"] and len(downloads) == 1
    assert (tmp_path / ".py32" / "python.exe").read_bytes() == b"MZ fake"
    assert not (tmp_path / "logs" / "python32.lock").exists()
    assert extras.last_attempt(tmp_path, "python32")["v"]


def test_lock_held_by_other_bridge(tmp_path):
    lock = extras.acquire(tmp_path, "python32")
    assert lock is not None and extras.acquire(tmp_path, "python32") is None
    extras.release(lock)
    lock = extras.acquire(tmp_path, "python32")
    import os
    os.utime(lock, (time.time() - 3600, time.time() - 3600))     # давняя блокировка
    assert extras.acquire(tmp_path, "python32") is not None
    lock.write_text("999999", encoding="ascii")                   # держатель умер (мост перезапущен)
    os.utime(lock, (time.time() - 5, time.time() - 5))
    assert extras.acquire(tmp_path, "python32") is not None
    lock.write_text(str(os.getppid()), encoding="ascii")          # держатель жив - ждём
    os.utime(lock, (time.time() - 5, time.time() - 5))
    assert extras.acquire(tmp_path, "python32") is None


def test_old_race_failure_does_not_block_retry(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "extras.json").write_text(
        '{"python32": {"result": "failed: в архиве нет python.exe", "t": %f}}' % time.time(), encoding="utf-8")
    assert not extras.blocks_retry(extras.last_attempt(tmp_path, "python32"))
    extras._record(tmp_path, "python32", "failed: нет интернета")
    assert extras.blocks_retry(extras.last_attempt(tmp_path, "python32"))


def test_ensure_helper_only_when_needed(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(j2534, "python_bits", lambda: 64)
    extras.ensure_j2534_helper(tmp_path, devices=[{"dll_bits": 64, "usable": True}],
                               installer=lambda home: calls.append(home))
    assert not calls
    extras.ensure_j2534_helper(tmp_path, devices=[{"dll_bits": 32, "usable": False}],
                               installer=lambda home: calls.append(home))
    for _ in range(40):
        if calls:
            break
        time.sleep(0.05)
    assert calls == [tmp_path] and "докачиваю Python 32 бит" in extras.describe("python32")


def test_missing_dll_found_and_retried(tmp_path, monkeypatch):
    """SM2 Bluetooth на ноуте: «FAILED TO LOAD SMJ2534.DLL» - найти её папку и открыть ещё раз."""
    root = tmp_path / "Scanmatik"
    (root / "Bin" / "J2534").mkdir(parents=True)
    loader = root / "Bin" / "sm2bt.dll"
    loader.write_bytes(b"MZ")
    (root / "Bin" / "J2534" / "SMJ2534.dll").write_bytes(b"MZ")
    starts = []

    class FakeRemote:
        bits = 32

        def __init__(self, python, dll, dll_dirs=None, **kw):
            starts.append(list(dll_dirs or []))
            self.dirs = list(dll_dirs or [])

        def open(self):
            if not any(d.endswith("J2534") for d in self.dirs):
                raise j2534.RemoteJ2534Error(8, "J2534 открытие адаптера: адаптер не подключён к компьютеру "
                                                "(FAILED TO LOAD SMJ2534.DLL)")
            return 1

        def read_version(self, dev):
            return ("fw", "dll", "04.04")

        def connect(self, dev, proto, flags, baud):
            return 7

        def shutdown(self):
            starts.append("shutdown")

    monkeypatch.setattr(j2534, "RemoteJ2534Api", FakeRemote)
    monkeypatch.setattr(j2534, "pick_device", lambda name="": {
        "name": "SM2 Bluetooth #A63193", "vendor": "Scanmatik", "dll": str(loader), "dll_bits": 32,
        "usable": True, "helper": "C:/py32/python.exe"})
    t = j2534.J2534Transport("Bluetooth")
    t.open()
    assert t.dev == 1 and t.chan == 7
    assert starts[0] == [str(root / "Bin")] and starts[1] == "shutdown"
    assert starts[2][-1] == str(root / "Bin" / "J2534")


def test_missing_dll_absent_says_reinstall(tmp_path, monkeypatch):
    for env in ("ProgramFiles(x86)", "ProgramFiles", "ProgramData", "ProgramW6432"):
        monkeypatch.delenv(env, raising=False)     # на ноуте со Scanmatik настоящая DLL нашлась бы там
    loader = tmp_path / "Vendor" / "x.dll"
    loader.parent.mkdir()
    loader.write_bytes(b"MZ")

    class FakeRemote:
        bits = 32

        def __init__(self, python, dll, dll_dirs=None, **kw):
            pass

        def open(self):
            raise j2534.RemoteJ2534Error(8, "(FAILED TO LOAD SMJ2534.DLL)")

        def shutdown(self):
            pass

    monkeypatch.setattr(j2534, "RemoteJ2534Api", FakeRemote)
    monkeypatch.setattr(j2534, "pick_device", lambda name="": {
        "name": "SM3 USB", "vendor": "Scanmatik", "dll": str(loader), "dll_bits": 32, "usable": True,
        "helper": "py"})
    with pytest.raises(TransportError) as e:
        j2534.J2534Transport("SM3").open()
    assert "на диске её нет" in str(e.value)
