"""Пускач: обновление кода моста без перезапуска Claude."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _read(proc, want, timeout=30.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = proc.stdout.readline()
        if not line:
            break
        msg = json.loads(line)
        if want(msg):
            return msg
    raise AssertionError("не дождался ответа")


def _send(proc, msg):
    proc.stdin.write((json.dumps(msg) + "\n").encode())
    proc.stdin.flush()


def test_reload_on_code_change(tmp_path, home):
    watch = tmp_path / "watch"
    watch.mkdir()
    (watch / "x.py").write_text("a = 1\n")
    env = dict(os.environ, AUTODIAG_WATCH=str(watch), AUTODIAG_WATCH_PERIOD="0.2",
               AUTODIAG_HOME=str(home), PYTHONPATH=str(ROOT))
    proc = subprocess.Popen([sys.executable, "-m", "bridge.launcher"], cwd=str(ROOT), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        _send(proc, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                     "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "test", "version": "1"}}})
        init = _read(proc, lambda m: m.get("id") == 1)
        assert init["result"]["capabilities"]["tools"]["listChanged"] is True
        _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = _read(proc, lambda m: m.get("id") == 2)["result"]["tools"]
        assert any(t["name"] == "full_check" for t in tools)

        time.sleep(0.5)
        (watch / "x.py").write_text("a = 2\n")
        os.utime(watch / "x.py", (time.time() + 5, time.time() + 5))
        _read(proc, lambda m: m.get("method") == "notifications/tools/list_changed")

        _send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                     "params": {"name": "status", "arguments": {}}})
        res = _read(proc, lambda m: m.get("id") == 3)
        assert "Адаптер не подключён" in res["result"]["content"][0]["text"]
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(5)


def test_status_tells_launch_mode(monkeypatch):
    from bridge import server
    monkeypatch.delenv("AUTODIAG_LAUNCHER", raising=False)
    assert "напрямую" in server.status()
    monkeypatch.setenv("AUTODIAG_LAUNCHER", "123")
    assert "через пускач" in server.status()


def test_worker_state_blocks_reload_during_job(tmp_path, monkeypatch):
    """Поездка пишется фоном - пускач не должен перезапускать мост посреди записи."""
    from bridge import launcher, jobs
    from bridge.session import Session
    monkeypatch.setattr(launcher, "ROOT", tmp_path)
    monkeypatch.setenv("AUTODIAG_LAUNCHER", str(os.getpid()))
    state = tmp_path / "logs" / f"bridge_state_{os.getpid()}.json"
    s = Session(home=tmp_path)

    class Slow(jobs.Job):
        def run(self):
            self.stop_event.wait(5)
    jobs.ON_STATE.append(s.publish_state)
    try:
        s.job = Slow()
        s.job.start()
        assert json.loads(state.read_text(encoding="utf-8"))["job"] is True
        s.job.stop()
        time.sleep(0.1)
        st = json.loads(state.read_text(encoding="utf-8"))
        assert st["job"] is False and st["connected"] is False
    finally:
        jobs.ON_STATE.remove(s.publish_state)

    l = launcher.Launcher(worker_cmd=[sys.executable, "-c", "import time; time.sleep(20)"])
    l.worker = subprocess.Popen(l.cmd)
    try:
        assert l.worker_state() is None                     # pid в файле - не этого моста
        state.write_text(json.dumps({"pid": l.worker.pid, "connected": True, "job": True}), encoding="utf-8")
        assert l.worker_state()["job"] is True
    finally:
        l.worker.kill()
