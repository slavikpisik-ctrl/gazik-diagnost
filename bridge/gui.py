"""Окно Газик Диагноста для человека: страница в браузере на этом же компьютере.

Запуск: ярлык «Газик Диагност» на рабочем столе (или python -m bridge.gui).
Сервер слушает только 127.0.0.1 - снаружи к нему не подключиться.
Кнопки зовут те же функции, что и ИИ через мост, поэтому результат одинаковый.
Адаптер за раз может держать кто-то один: окно или Claude.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

from .monitor import snapshot

HOME = Path(__file__).resolve().parent.parent
os.environ.setdefault("GAZIK_HOME", str(HOME))

from . import __version__  # noqa: E402
from . import server as srv  # noqa: E402
from .brands import BrandError, available_brands, load_brand  # noqa: E402

HOST = "127.0.0.1"
PORT = 8765
IDLE_EXIT = 15 * 60          # окно закрыли и не открывают - отпускаем адаптер и выходим

BRAND_TITLES = {
    "vag": "VW / Skoda / Audi / Seat",
    "hyundai-kia": "Kia / Hyundai",
    "renault": "Renault / Dacia / Lada Largus",
    "toyota": "Toyota / Lexus",
    "lada": "Lada (кроме Largus)",
    "ford": "Ford", "mazda": "Mazda", "nissan": "Nissan / Infiniti", "psa": "Peugeot / Citroen / DS", "honda": "Honda / Acura",
    "china": "Китайские: Haval, Chery, Geely, Changan, BYD...",
    "changan": "Changan",
    "sim": "Эмулятор",
}
SIM_CHOICES = [
    ("demo", "Эмулятор: машина без поломок"),
    ("leak", "Эмулятор: подсос воздуха"),
    ("lambda", "Эмулятор: умерший лямбда-зонд"),
    ("thermostat", "Эмулятор: термостат не закрывается"),
    ("charging", "Эмулятор: нет зарядки"),
    ("misfire", "Эмулятор: пропуски в 3-м цилиндре"),
    ("catalyst", "Эмулятор: умерший катализатор"),
    ("kia", "Эмулятор: Kia"),
    ("toyota", "Эмулятор: Toyota"),
    ("lada", "Эмулятор: Lada"),
    ("vw", "Эмулятор: VW (новый, UDS)"),
    ("vw-old", "Эмулятор: VW ~2008 (TP2.0)"),
]


class App:
    """Состояние окна: что подключено, какая марка, когда последний раз заходили."""

    def __init__(self) -> None:
        self.brand = ""
        self.last_seen = time.monotonic()
        self.stop: Optional[Callable[[], None]] = None

    # -- что показать -------------------------------------------------------------
    def adapters(self) -> List[dict]:
        from .transports import elm327, j2534
        out = []
        for d in j2534.list_devices():
            note = "" if d["usable"] else f" (не подходит: драйвер {d['dll_bits']} бит)"
            out.append({"adapter": "j2534", "port": d["name"], "usable": bool(d["usable"]),
                        "label": f"J2534: {d['name']}{note}"})
        for p in elm327.list_serial_ports():
            desc = f" - {p['description']}" if p["description"] else ""
            out.append({"adapter": "elm327", "port": p["port"], "usable": True,
                        "label": f"ELM327 на {p['port']}{desc}"})
        out += [{"adapter": "sim", "port": key, "usable": True, "label": label}
                for key, label in SIM_CHOICES]
        return out

    def brands(self) -> List[dict]:
        out = []
        for key in available_brands(srv.session.home):
            title = BRAND_TITLES.get(key)
            if title is None:
                try:
                    title = load_brand(key, srv.session.home).title or key
                except BrandError:
                    title = key
            out.append({"key": key, "title": title})
        return out

    def modules(self, brand: str) -> List[dict]:
        try:
            table = load_brand(brand, srv.session.home)
        except BrandError:
            return []
        return [{"key": m.key, "name": f"[{m.addr}] {m.name}" if m.addr else m.name}
                for m in table.modules if m.core]

    def state(self) -> dict:
        self.last_seen = time.monotonic()
        t = srv.session.transport
        state = {"version": __version__, "connected": t is not None, "brand": self.brand,
                 "old_vag": bool(t is not None and srv._tp20(t)), "text": "", "volts": None}
        if t is not None:
            state["text"] = t.describe()
            if srv.session.io.acquire(timeout=0.05):    # не мешаем идущему опросу
                try:
                    state["volts"] = t.voltage()
                except Exception:
                    state["volts"] = None
                finally:
                    srv.session.io.release()
        return state

    # -- действия ------------------------------------------------------------------
    def run(self, action: str, p: Dict[str, str]) -> str:
        brand = (p.get("brand") or self.brand or "").strip()
        need_brand = action in ("dtcs", "modules", "clear") and not brand
        if need_brand:
            return "Выбери марку машины (список «Марка»)."
        if action == "connect":
            text = srv.connect(p.get("adapter", ""), p.get("port", ""),
                               protocol="tp20" if p.get("old_vag") else "")
            if text.startswith("Подключено"):
                t = srv.session.transport
                if t is not None and srv._tp20(t):
                    self.brand = "vag"
                elif p.get("adapter") == "sim":
                    self.brand = {"kia": "hyundai-kia", "vw": "vag", "toyota": "toyota", "lada": "lada"}.get(p.get("port", ""), "sim")
            return text
        if action == "disconnect":
            return srv.disconnect()
        if action == "check":
            text = srv.obd_scan()
            found = re.search(r"словарь марки: ([\w-]+)\)", text)
            if found:
                self.brand = found.group(1)
            return text
        if action == "dtcs":
            self.brand = brand
            return srv.read_dtcs(brand, "all")
        if action == "modules":
            self.brand = brand
            return srv.scan_modules(brand, "core")
        if action == "live":
            t = srv.session.transport
            if t is not None and srv._tp20(t):
                return "\n".join(srv.uds_read("vag", "01", f"21 0{g}") for g in (1, 2, 3))
            return srv.obd_live()
        if action == "record":
            try:
                seconds = float(p.get("seconds") or 30)
            except ValueError:
                seconds = 30
            t = srv.session.transport
            if t is not None and srv._tp20(t):
                return srv.live_record(seconds, brand="vag", module="01")
            return srv.live_record(seconds)
        if action == "diagnose":
            stage = p.get("stage") if p.get("stage") in ("idle", "2500", "off") else "idle"
            text = srv.diagnose(p.get("symptoms", ""), stage)
            return text.replace("(diagnose stage='2500')", "(«Найти причину» → «держу 2500»)")
        if action == "clear":
            module = p.get("module") or "obd"
            reason = (p.get("reason") or "").strip() or "мастер стёр ошибки из окна Газик Диагноста"
            return srv.clear_dtcs(brand, module, reason)
        return f"Неизвестное действие: {action}"


APP = App()


class Handler(BaseHTTPRequestHandler):
    server_version = "GazikDiagnost"

    def log_message(self, fmt: str, *args) -> None:      # тишина в консоли
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data, code: int = 200) -> None:
        self._send(code, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _local(self) -> bool:
        """Только со своей страницы: чужие сайты в браузере не должны жать наши кнопки."""
        host = (self.headers.get("Host") or "").split(":")[0]
        origin = self.headers.get("Origin")
        if host not in ("127.0.0.1", "localhost"):
            return False
        return origin is None or re.match(r"^http://(127\.0\.0\.1|localhost):\d+$", origin) is not None

    def do_GET(self) -> None:
        if not self._local():
            return self._send(403, b"forbidden", "text/plain")
        path = self.path.split("?")[0]
        if getattr(self.server, "observe_only", False) and path not in (
                "/observe", "/api/activity", "/icon.svg", "/icon.ico", "/logo.svg"):
            return self._send(404, b"", "text/plain")
        if path == "/":
            return self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        if path in ("/monitor", "/observe"):
            return self._send(200, (HOME / "bridge" / "monitor.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/history":
            return self._send(200, (HOME / "bridge" / "history.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/history":
            APP.last_seen = time.monotonic()
            query = parse_qs(urlsplit(self.path).query).get("q", [""])[0]
            rows, skipped = srv.history.listing(srv.session.home / "logs" / "diag", query, 100)
            return self._json({"rows": rows, "skipped": skipped})
        if re.fullmatch(r"/reports/\d{8}_\d{6}_[0-9a-f]{12}\.html", path):
            report = srv.session.home / "logs" / "reports" / path.rsplit("/", 1)[1]
            if report.is_file() and not report.is_symlink():
                return self._send(200, report.read_bytes(), "text/html; charset=utf-8")
        if path == "/icon.svg":
            return self._send(200, srv._MARK, "image/svg+xml")
        if path == "/logo.svg":
            return self._send(200, (HOME / "docs" / "logo.svg").read_bytes(), "image/svg+xml")
        if path == "/api/activity":
            APP.last_seen = time.monotonic()
            selected = parse_qs(urlsplit(self.path).query).get("stream", [""])[0]
            return self._json(snapshot(srv.session.home, selected))
        if path == "/icon.ico":
            icon = HOME / "setup" / "gazik.ico"
            if icon.is_file():
                return self._send(200, icon.read_bytes(), "image/x-icon")
            return self._send(404, b"", "text/plain")
        if path == "/api/state":
            return self._json(APP.state())
        if path == "/api/adapters":
            return self._json(APP.adapters())
        if path == "/api/brands":
            return self._json(APP.brands())
        if path.startswith("/api/modules/"):
            return self._json(APP.modules(path.rsplit("/", 1)[1]))
        self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        if getattr(self.server, "observe_only", False):
            return self._send(405, b"", "text/plain")
        if not self._local():
            return self._send(403, b"forbidden", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return self._json({"text": "плохой запрос"}, 400)
        if self.path in ("/api/history/review", "/api/history/report"):
            APP.last_seen = time.monotonic()
            if not isinstance(data, dict) or not isinstance(data.get("name"), str) or not data["name"].strip():
                return self._json({"text": "Выбери снимок."}, 400)
            if self.path.endswith("/review"):
                return self._json({"text": srv.snapshot_review(data["name"], str(data.get("before", "")))})
            try:
                path = srv._report_file(str(data.get("findings", "")), "Лист диагностики", "", "", data["name"])
            except (ValueError, OSError) as exc:
                return self._json({"text": str(exc)}, 400)
            return self._json({"url": "/reports/" + path.name})
        if self.path == "/api/quit":
            self._json({"text": "Газик Диагност закрыт. Адаптер отпущен."})
            if APP.stop is not None:
                threading.Thread(target=APP.stop, daemon=True).start()
            return
        if self.path == "/api/run":
            action = str(data.get("action", ""))
            params = {k: str(v) for k, v in (data.get("params") or {}).items()}
            started = time.monotonic()
            try:
                text = APP.run(action, params)
            except Exception as exc:                      # окно не должно падать
                text = f"ОШИБКА: {exc}"
            return self._json({"text": text, "seconds": round(time.monotonic() - started, 1),
                               "state": APP.state()})
        self._send(404, b"not found", "text/plain")


def make_server(port: int = PORT, observe_only: bool = False) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((HOST, port), Handler)
    httpd.observe_only = observe_only
    httpd.daemon_threads = True

    def stop() -> None:
        try:
            srv.session.detach()
        finally:
            httpd.shutdown()

    APP.stop = stop
    return httpd


def _watchdog(httpd: ThreadingHTTPServer) -> None:
    while True:
        time.sleep(30)
        if time.monotonic() - APP.last_seen > IDLE_EXIT:
            if APP.stop is not None:
                APP.stop()
            return


def main() -> None:
    try:
        _main()
    except Exception:                       # окно без консоли: причину пишем в файл
        import traceback
        log = HOME / "logs" / "gui_error.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(traceback.format_exc(), encoding="utf-8")
        raise


def _main() -> None:
    srv.session.activity.source = "Ручное окно"
    from .jobs import ON_STATE
    ON_STATE.append(srv.session.publish_state)
    observing = "--observe" in sys.argv
    port = 8767 if observing else PORT
    url = f"http://{HOST}:{port}/{'observe' if observing else 'monitor'}"
    try:
        httpd = make_server(port, observe_only=observing)
    except OSError:
        webbrowser.open(url)          # окно уже запущено - просто показать его
        return
    threading.Thread(target=_watchdog, args=(httpd,), daemon=True).start()
    if "--no-browser" not in sys.argv:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    finally:
        srv.session.detach()


PAGE = r"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Газик Диагност</title>
<link rel="icon" href="/icon.ico">
<style>
  :root {
    --bg: #0f1216; --panel: #171c22; --panel2: #1e252d; --line: #2a333d;
    --text: #e8edf2; --muted: #8a96a3; --accent: #ff8a1f; --accent2: #ffb366;
    --ok: #3ccf7a; --bad: #ff5b4f; --warn: #ffcc4d;
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--text);
         font: 16px/1.45 "Segoe UI", system-ui, -apple-system, sans-serif; }
  .wrap { max-width: 1040px; margin: 0 auto; padding: 18px 22px 40px; }
  header { display: flex; align-items: center; gap: 14px; margin-bottom: 18px; }
  h1 { font-size: 24px; margin: 0; letter-spacing: .3px; }
  .ver { color: var(--muted); font-size: 13px; }
  .grow { flex: 1; }
  .pill { display: flex; align-items: center; gap: 8px; padding: 8px 14px; border-radius: 999px;
          background: var(--panel); border: 1px solid var(--line); font-size: 14px; max-width: 520px; }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--muted); flex: none; }
  .dot.on { background: var(--ok); box-shadow: 0 0 8px var(--ok); }
  .pill span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 16px;
          padding: 16px 18px; margin-bottom: 16px; }
  .row { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; }
  label.lbl { color: var(--muted); font-size: 14px; }
  select, input[type=text], textarea {
    background: var(--panel2); color: var(--text); border: 1px solid var(--line);
    border-radius: 10px; padding: 10px 12px; font: inherit; }
  select { min-width: 300px; }
  textarea { width: 100%; min-height: 70px; resize: vertical; }
  .check { display: flex; align-items: center; gap: 8px; cursor: pointer; user-select: none; }
  .check input { width: 18px; height: 18px; accent-color: var(--accent); }
  button { font: inherit; cursor: pointer; border-radius: 10px; border: 1px solid var(--line);
           background: var(--panel2); color: var(--text); padding: 10px 16px; }
  button:hover:not(:disabled) { border-color: var(--accent); }
  button:disabled { opacity: .45; cursor: default; }
  button.main { background: var(--accent); color: #1a1205; border-color: var(--accent); font-weight: 600; }
  button.link { background: none; border: none; color: var(--muted); padding: 6px; }
  .tiles { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 16px; }
  .tile { text-align: left; padding: 16px; border-radius: 16px; min-height: 92px;
          background: var(--panel); display: flex; gap: 14px; align-items: flex-start; }
  .tile b { display: block; font-size: 17px; margin-bottom: 2px; }
  .tile small { color: var(--muted); font-size: 13px; }
  .tile .ic { font-size: 26px; line-height: 1; width: 32px; text-align: center; }
  .tile.danger b { color: var(--bad); }
  .drawer { display: none; } .drawer.open { display: block; }
  .out { background: #0b0e11; border: 1px solid var(--line); border-radius: 16px; padding: 0; }
  .outhead { display: flex; align-items: center; gap: 10px; padding: 10px 16px;
             border-bottom: 1px solid var(--line); color: var(--muted); font-size: 14px; }
  pre { margin: 0; padding: 16px; white-space: pre-wrap; word-break: break-word;
        font: 15px/1.5 Consolas, "Cascadia Mono", monospace; min-height: 160px; }
  .code { color: var(--accent2); font-weight: 600; }
  .bad { color: var(--bad); font-weight: 600; }
  .good { color: var(--ok); }
  .spin { width: 16px; height: 16px; border: 2px solid var(--line); border-top-color: var(--accent);
          border-radius: 50%; animation: r .8s linear infinite; display: none; }
  .busy .spin { display: inline-block; }
  @keyframes r { to { transform: rotate(360deg); } }
  dialog { background: var(--panel); color: var(--text); border: 1px solid var(--line);
           border-radius: 16px; padding: 20px; width: min(520px, 92vw); }
  dialog::backdrop { background: rgba(0,0,0,.6); }
  dialog h3 { margin: 0 0 10px; color: var(--bad); }
  dialog .row { margin-top: 12px; }
  .hint { color: var(--muted); font-size: 13px; margin-top: 8px; }
  @media (max-width: 760px) { .tiles { grid-template-columns: 1fr 1fr; } select { min-width: 0; width: 100%; } }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <a href="/monitor" title="Монитор ИИ"><img src="/icon.svg" alt="Монитор ИИ" width="48" height="48"></a>
    <div><h1>Газик Диагност</h1><div class="ver" id="ver"></div></div>
    <div class="grow"></div>
    <div class="pill"><div class="dot" id="dot"></div><span id="conn">Не подключено</span></div>
    <a href="/monitor" style="color:var(--accent2)">Монитор ИИ</a>
    <a href="/history" style="color:var(--accent2)">Архив</a>
    <button class="link" id="quit" title="Закрыть программу и отпустить адаптер">Выход</button>
  </header>

  <div class="card">
    <div class="row">
      <label class="lbl" for="adapter">Адаптер</label>
      <select id="adapter"></select>
      <button class="link" id="refresh" title="Искать адаптеры заново">↻ обновить</button>
      <div class="grow"></div>
      <button class="main" id="connect">Подключить</button>
      <button id="disconnect">Отключить</button>
    </div>
    <div class="row" style="margin-top:10px">
      <label class="check"><input type="checkbox" id="oldvag"> старый VW / Skoda / Audi (примерно 2004–2012):
        другой протокол, нужен J2534</label>
    </div>
    <div class="row" style="margin-top:12px">
      <label class="lbl" for="brand">Марка</label>
      <select id="brand"></select>
      <span class="hint" style="margin:0">определится сама по VIN после «Проверить машину»</span>
    </div>
  </div>

  <div class="tiles">
    <button class="tile" data-act="check"><span class="ic">🔍</span><span><b>Проверить машину</b>
      <small>VIN, лампа Check, ошибки двигателя</small></span></button>
    <button class="tile" data-act="dtcs"><span class="ic">⚠️</span><span><b>Ошибки всех блоков</b>
      <small>двигатель, ABS, подушки, кузов… (до минуты)</small></span></button>
    <button class="tile" id="diagBtn"><span class="ic">🧠</span><span><b>Найти причину</b>
      <small>коды + живые данные → причина и план</small></span></button>
    <button class="tile" id="liveBtn"><span class="ic">📈</span><span><b>Датчики</b>
      <small>сейчас или запись в файл для Excel</small></span></button>
    <button class="tile" data-act="modules"><span class="ic">🧩</span><span><b>Блоки машины</b>
      <small>кто есть на борту и их номера</small></span></button>
    <button class="tile danger" id="clearBtn"><span class="ic">🧹</span><span><b>Стереть ошибки</b>
      <small>только после ремонта, с подтверждением</small></span></button>
  </div>

  <div class="card drawer" id="diag">
    <div class="lbl" style="margin-bottom:8px">Что беспокоит (можно пусто): например «троит на холодную», «не тянет»</div>
    <textarea id="symptoms" placeholder="жалоба клиента"></textarea>
    <div class="row" style="margin-top:10px">
      <label class="check"><input type="radio" name="stage" value="idle" checked> прогретый холостой</label>
      <label class="check"><input type="radio" name="stage" value="2500"> держу 2500 об/мин</label>
      <label class="check"><input type="radio" name="stage" value="off"> двигатель заглушен</label>
      <div class="grow"></div>
      <button class="main" id="diagGo">Разобрать</button>
    </div>
  </div>

  <div class="card drawer" id="live">
    <div class="row">
      <button class="main" id="liveNow">Показать сейчас</button>
      <span class="lbl">или записать</span>
      <select id="liveSec" style="min-width:0">
        <option value="15">15 с</option><option value="30" selected>30 с</option>
        <option value="60">1 мин</option><option value="180">3 мин</option></select>
      <button id="liveRec">Записать в файл</button>
    </div>
    <div class="hint">Запись: обороты, температура, коррекции, лямбда и др. Файл открывается в Excel,
      внизу - мин / среднее / макс. Для сравнения запиши холостой и 2500 об/мин.</div>
  </div>

  <div class="out" id="outbox">
    <div class="outhead"><div class="spin"></div><span id="status">Результат</span>
      <div class="grow"></div><button class="link" id="copy">Копировать</button></div>
    <pre id="out">Подключи адаптер и нажми «Проверить машину».
Без машины можно попробовать эмулятор: выбери его в списке адаптеров.</pre>
  </div>
</div>

<dialog id="clearDlg">
  <h3>Стереть ошибки?</h3>
  <div>Стирай только после ремонта: вместе с кодами пропадёт стоп-кадр, а по OBD
  сбросится и готовность мониторов (техосмотр).</div>
  <div class="row"><label class="lbl" for="clearMod">Что стереть</label>
    <select id="clearMod"></select></div>
  <div class="row"><input type="text" id="clearWhy" style="width:100%"
    placeholder="почему стираем (попадёт в журнал)"></div>
  <div class="row" style="justify-content:flex-end">
    <button id="clearNo">Отмена</button><button class="main" id="clearYes" style="background:var(--bad);border-color:var(--bad);color:#fff">Стереть</button>
  </div>
</dialog>

<script>
const $ = (id) => document.getElementById(id);
let state = {}, adapters = [], busy = false;

function esc(s) { return s.replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])); }
function paint(text) {
  return esc(text)
    .replace(/\b([PCBU][0-9A-F]{4})\b/g, '<span class="code">$1</span>')
    .replace(/(ГОРИТ|ОШИБКА[^\n]*|НЕТ ОТВЕТА[^\n]*|НИЗКОЕ[^\n]*)/g, '<span class="bad">$1</span>')
    .replace(/(ошибок нет|не горит)/g, '<span class="good">$1</span>');
}
async function api(path, body) {
  const opt = body ? {method: 'POST', headers: {'Content-Type': 'application/json'},
                      body: JSON.stringify(body)} : {};
  const r = await fetch(path, opt);
  return r.json();
}
function showState(s) {
  state = s;
  $('ver').textContent = 'версия ' + s.version;
  $('dot').className = 'dot' + (s.connected ? ' on' : '');
  let t = s.connected ? s.text : 'Не подключено';
  if (s.connected && s.volts) t += ' · ' + s.volts.toFixed(1) + ' В';
  $('conn').textContent = t; $('conn').title = t;
  if (s.brand && $('brand').value !== s.brand) $('brand').value = s.brand;
  document.querySelectorAll('[data-act="check"],#diagBtn').forEach(b =>
    b.disabled = busy || !s.connected || s.old_vag);
  document.querySelectorAll('[data-act="dtcs"],[data-act="modules"],#clearBtn,#liveBtn,#liveNow,#liveRec').forEach(b =>
    b.disabled = busy || !s.connected);
  $('connect').disabled = busy; $('disconnect').disabled = busy || !s.connected;
}
async function loadAdapters() {
  adapters = await api('/api/adapters');
  const keep = $('adapter').value;
  $('adapter').innerHTML = adapters.map((a, i) =>
    `<option value="${i}" ${a.usable ? '' : 'disabled'}>${esc(a.label)}</option>`).join('');
  const real = adapters.findIndex(a => a.adapter !== 'sim' && a.usable);
  if (keep && adapters[keep]) $('adapter').value = keep;
  else if (real >= 0) $('adapter').value = real;
}
async function loadBrands() {
  const b = await api('/api/brands');
  $('brand').innerHTML = '<option value="">— не выбрана —</option>' +
    b.map(x => `<option value="${x.key}">${esc(x.title)}</option>`).join('');
}
async function run(action, params = {}, label = '') {
  if (busy) return;
  busy = true; showState(state);
  $('outbox').classList.add('busy');
  $('status').textContent = label || 'Работаю…';
  params.brand = params.brand || $('brand').value;
  try {
    const r = await api('/api/run', {action, params});
    $('out').innerHTML = paint(r.text);
    $('status').textContent = (label || 'Готово') + ' · ' + r.seconds + ' с';
    busy = false; showState(r.state);
  } catch (e) {
    $('out').textContent = 'Программа не отвечает. Запусти ярлык «Газик Диагност» заново.';
    $('status').textContent = 'Нет связи с программой';
    busy = false; showState(state);
  }
  $('outbox').classList.remove('busy');
}
document.querySelectorAll('[data-act]').forEach(b => b.onclick = () =>
  run(b.dataset.act, {}, b.querySelector('b').textContent));
$('connect').onclick = () => {
  const a = adapters[$('adapter').value];
  if (!a) return;
  run('connect', {adapter: a.adapter, port: a.port, old_vag: $('oldvag').checked ? '1' : ''}, 'Подключение');
};
$('disconnect').onclick = () => run('disconnect', {}, 'Отключение');
$('refresh').onclick = loadAdapters;
$('diagBtn').onclick = () => { $('live').classList.remove('open'); $('diag').classList.toggle('open'); };
$('liveBtn').onclick = () => { $('diag').classList.remove('open'); $('live').classList.toggle('open'); };
$('liveNow').onclick = () => run('live', {}, 'Датчики');
$('liveRec').onclick = () => run('record', {seconds: $('liveSec').value},
  'Запись ' + $('liveSec').selectedOptions[0].text + ' - держи режим');
$('diagGo').onclick = () => run('diagnose', {symptoms: $('symptoms').value,
  stage: document.querySelector('input[name=stage]:checked').value}, 'Поиск причины');
$('clearBtn').onclick = async () => {
  const brand = $('brand').value;
  const mods = brand ? await api('/api/modules/' + brand) : [];
  const obd = state.old_vag ? [] : [{key: 'obd', name: 'Двигатель и все по OBD-II (общий сброс)'}];
  $('clearMod').innerHTML = obd.concat(mods).map(m =>
    `<option value="${m.key}">${esc(m.name)}</option>`).join('');
  $('clearDlg').showModal();
};
$('clearNo').onclick = () => $('clearDlg').close();
$('clearYes').onclick = () => {
  $('clearDlg').close();
  run('clear', {module: $('clearMod').value, reason: $('clearWhy').value}, 'Стирание ошибок');
};
$('copy').onclick = () => navigator.clipboard.writeText($('out').innerText);
$('quit').onclick = async () => {
  if (!confirm('Закрыть Газик Диагност и отпустить адаптер?')) return;
  await api('/api/quit', {});
  document.body.innerHTML = '<div class="wrap"><h1>Газик Диагност закрыт</h1><p class="hint">Открыть снова — ярлык на рабочем столе.</p></div>';
};
(async () => {
  await loadBrands(); await loadAdapters();
  showState(await api('/api/state'));
  setInterval(async () => { if (!busy) { try { showState(await api('/api/state')); } catch (e) {} } }, 5000);
})();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
