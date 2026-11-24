"""Пускач моста: чтобы после обновления кода НЕ перезапускать Claude.

Claude запускает этот файл, а он держит внутри настоящий мост (bridge.server) отдельным
процессом и передаёт сообщения туда и обратно. Когда файлы моста на диске меняются, пускач
сам перезапускает внутренний мост, повторяет ему рукопожатие MCP и говорит Claude, что список
инструментов обновился. Если внутренний мост упал - поднимает заново.

Перезапуск не трогает идущий запрос, а пока подключён адаптер - ждёт отключения
(или 15 минут тишины), чтобы не оборвать работу с машиной. Пока идёт фоновая запись (поездка,
прогрев) - не перезапускает вовсе: об этом мост сам пишет logs/bridge_state_<пускач>.json.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

ROOT = Path(__file__).resolve().parent.parent
WATCH = Path(os.environ.get("AUTODIAG_WATCH", str(ROOT / "bridge")))
CHECK_EVERY = float(os.environ.get("AUTODIAG_WATCH_PERIOD", "2"))
IDLE_RELOAD = 15 * 60
STUCK_AFTER = 10 * 60   # запрос без ответа дольше этого - считаем потерянным, не ждём его
RELOAD_ID = "autodiag-reload"


LOG_FILE = ROOT / "logs" / "launcher.log"


def log(text: str) -> None:
    line = f"[пускач] {text}"
    sys.stderr.write(line + "\n")
    sys.stderr.flush()
    try:  # копия в файл - чтобы видеть с ноута, что пускач жив и когда перезапускал мост
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 200_000:
            LOG_FILE.replace(LOG_FILE.with_suffix(".old.log"))
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


def code_stamp(folder: Path) -> float:
    stamp = 0.0
    for p in folder.rglob("*.py"):
        try:
            stamp = max(stamp, p.stat().st_mtime)
        except OSError:
            pass
    return stamp


class Launcher:
    def __init__(self, worker_cmd: Optional[List[str]] = None) -> None:
        self.cmd = worker_cmd or [sys.executable, "-m", "bridge.server"]
        self.out_lock = threading.Lock()
        self.state = threading.RLock()
        self.worker: Optional[subprocess.Popen] = None
        self.init_line: Optional[dict] = None
        self.initialized_line: Optional[dict] = None
        self.client_init_id = None
        self.inflight: dict = {}   # id запроса -> когда пришёл
        self.queue: List[bytes] = []
        self.restarting = False
        self.connected = False
        self.last_activity = time.monotonic()
        self.reload_done = threading.Event()
        self.reloads = 0
        self.stamp = code_stamp(WATCH)
        self.stopping = False

    # -- вывод клиенту ------------------------------------------------------------------
    def to_client(self, msg: dict) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self.out_lock:
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()

    # -- внутренний мост ------------------------------------------------------------------
    def start_worker(self) -> None:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        env = os.environ.copy()
        env["AUTODIAG_LAUNCHER"] = str(os.getpid())
        self.worker = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       cwd=str(ROOT), env=env, creationflags=flags)
        threading.Thread(target=self.pump_worker, args=(self.worker,), daemon=True).start()

    def to_worker(self, raw: bytes) -> None:
        w = self.worker
        if w is None or w.stdin is None:
            return
        try:
            w.stdin.write(raw if raw.endswith(b"\n") else raw + b"\n")
            w.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

    def pump_worker(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            mid = msg.get("id") if isinstance(msg, dict) else None
            if isinstance(mid, str) and mid.startswith(RELOAD_ID):
                self.reload_done.set()             # ответ на наше повторное рукопожатие
                continue
            if mid is not None and "method" not in msg:
                with self.state:
                    self.inflight.pop(mid, None)
                if mid == self.client_init_id and isinstance(msg.get("result"), dict):
                    caps = msg["result"].setdefault("capabilities", {})
                    caps.setdefault("tools", {})["listChanged"] = True
            self.to_client(msg)
        if proc is self.worker and not self.stopping and not self.restarting:
            log("внутренний мост завершился - поднимаю заново")
            threading.Thread(target=self.restart, args=("мост упал",), daemon=True).start()

    def restart(self, why: str) -> None:
        with self.state:
            if self.restarting or self.stopping:
                return
            self.restarting = True
        old = self.worker
        try:
            if old is not None and old.poll() is None:
                old.terminate()
                try:
                    old.wait(3)
                except subprocess.TimeoutExpired:
                    old.kill()
            self.stamp = code_stamp(WATCH)
            self.start_worker()
            if self.init_line is not None:
                self.reloads += 1
                again = dict(self.init_line, id=f"{RELOAD_ID}-{self.reloads}")
                self.reload_done.clear()
                self.to_worker(json.dumps(again, ensure_ascii=False).encode("utf-8"))
                if not self.reload_done.wait(20):
                    log("новый мост не ответил на рукопожатие за 20 с")
                if self.initialized_line is not None:
                    self.to_worker(json.dumps(self.initialized_line).encode("utf-8"))
            log(f"мост перезапущен ({why})")
        finally:
            with self.state:
                self.restarting = False
                pending, self.queue = self.queue, []
                self.connected = False
                lost = list(self.inflight)
                self.inflight.clear()          # старый мост на них уже не ответит
            for mid in lost:
                self.to_client({"jsonrpc": "2.0", "id": mid,
                                "error": {"code": -32000, "message": "мост перезапускался - повтори вызов"}})
            for raw in pending:
                self.to_worker(raw)
            if self.init_line is not None:
                self.to_client({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})

    # -- вход от клиента -----------------------------------------------------------------------
    def pump_client(self) -> None:
        for raw in sys.stdin.buffer:
            self.last_activity = time.monotonic()
            try:
                msg = json.loads(raw)
            except ValueError:
                msg = None
            if isinstance(msg, dict):
                method = msg.get("method")
                if method == "initialize":
                    self.init_line, self.client_init_id = msg, msg.get("id")
                elif method == "notifications/initialized":
                    self.initialized_line = msg
                if method and "id" in msg:
                    with self.state:
                        self.inflight[msg["id"]] = time.monotonic()
                elif method == "notifications/cancelled":   # на отменённый запрос ответа не будет
                    with self.state:
                        self.inflight.pop((msg.get("params") or {}).get("requestId"), None)
                if method == "tools/call":
                    name = (msg.get("params") or {}).get("name", "")
                    if name in ("connect", "full_check"):
                        self.connected = True
                    elif name == "disconnect":
                        self.connected = False
            with self.state:
                if self.restarting:
                    self.queue.append(raw)
                    continue
            self.to_worker(raw)
        self.stopping = True
        if self.worker is not None and self.worker.poll() is None:
            self.worker.terminate()

    def watch(self) -> None:
        seen = self.stamp
        while not self.stopping:
            time.sleep(CHECK_EVERY)
            now = code_stamp(WATCH)
            if now <= self.stamp:
                continue
            if now != seen:                    # файлы ещё пишутся - подождём, пока успокоятся
                seen = now
                continue
            with self.state:
                now_t = time.monotonic()
                busy = self.restarting or any(now_t - t < STUCK_AFTER for t in self.inflight.values())
            idle = time.monotonic() - self.last_activity
            st = self.worker_state()
            if st is not None:                     # мост сам говорит, подключён ли и идёт ли замер
                if st.get("job"):
                    continue                       # фоновая запись/прогрев - не рвать ни за что
                connected = bool(st.get("connected"))
            else:
                connected = self.connected
            if busy or (connected and idle < IDLE_RELOAD):
                continue
            self.restart("обновился код моста")

    def worker_state(self) -> Optional[dict]:
        """Состояние, которое пишет сам мост (session.publish_state). None - файла нет (старый мост)."""
        path = ROOT / "logs" / f"bridge_state_{os.getpid()}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        w = self.worker
        if not isinstance(data, dict) or w is None or data.get("pid") != w.pid:
            return None
        return data

    def run(self) -> None:
        self.start_worker()
        threading.Thread(target=self.watch, daemon=True).start()
        self.pump_client()


def main() -> None:
    Launcher().run()


if __name__ == "__main__":
    main()
