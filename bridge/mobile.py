"""Локальный приёмник снимков ScanX. Запуск: python -m bridge.mobile [--tailscale]."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import mobile_obd

ROOT = Path(__file__).resolve().parent
FILES = {
    "/": (ROOT / "phone/index.html", "text/html; charset=utf-8"),
    "/mobile.css": (ROOT / "phone/mobile.css", "text/css; charset=utf-8"),
    "/mobile.js": (ROOT / "phone/mobile.js", "text/javascript; charset=utf-8"),
    "/scanx.js": (ROOT / "phone/scanx.js", "text/javascript; charset=utf-8"),
    "/icon.svg": (ROOT.parent / "docs/icon.svg", "image/svg+xml"),
}
MAX_BODY = 48 * 1024


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *args):
        pass  # В том числе при ошибке не записываем запрос или адрес телефона.

    def _send(self, status, payload, mime="application/json; charset=utf-8"):
        if not isinstance(payload, bytes):
            payload = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path not in FILES:
            return self._send(404, {})
        file, mime = FILES[self.path]
        self._send(200, file.read_bytes(), mime)

    def do_POST(self):
        if self.path not in ("/check", "/demo", "/scan"):
            return self._send(404, {})
        auth = self.headers.get("Authorization", "")
        if not auth.isascii() or not secrets.compare_digest(auth, "Bearer " + self.server.key):
            return self._send(401, {"error": "Проверь код в окне на ноутбуке."})
        if self.headers.get_content_type() != "application/json" or "Transfer-Encoding" in self.headers:
            return self._send(415, {"error": "Ожидается JSON."})
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            size = -1
        if not 0 < size <= MAX_BODY:
            return self._send(413, {"error": "Проверь размер снимка."})
        try:
            packet = json.loads(self.rfile.read(size).decode("utf-8"))
        except (ValueError, RecursionError):
            return self._send(400, {"error": "Не удалось прочитать снимок."})
        if self.path == "/check":
            return self._send(200, {"ready": True})
        if self.path == "/demo":
            packet = mobile_obd.demo_packet()
        try:
            report = mobile_obd.analyze(packet)
        except ValueError as err:
            return self._send(422, {"error": str(err)})
        self._send(200, report)


class Receiver(ThreadingHTTPServer):
    def __init__(self, port=0):
        self.key = secrets.token_hex(8)
        super().__init__(("127.0.0.1", port), Handler)


def serve_private(url):
    # Не перезаписываем существующий сервис и не меняем настройки Funnel.
    cli = shutil.which("tailscale") or str(Path(os.environ.get("ProgramFiles", "C:/Program Files"))
                                         / "Tailscale/tailscale.exe")
    try:
        status = subprocess.check_output([cli, "serve", "status", "--json"], timeout=10)
        config = json.loads(status) or {}
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SystemExit("Проверь, что Tailscale установлен, запущен и подключён на ноутбуке.") from None
    if "8443" in (config.get("TCP") or {}) or any((config.get("AllowFunnel") or {}).values()):
        raise SystemExit("В Tailscale уже занят порт 8443 или включён Funnel. Настройки не менялись.")
    print("Открой адрес https://…:8443 из вывода Tailscale в Bluefy. Окно оставь открытым.", flush=True)
    # Без --bg: при завершении команды Tailscale снимает временный маршрут.
    return subprocess.call([cli, "serve", "--https=8443", url])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tailscale", action="store_true", help="Временный HTTPS в личной сети Tailscale")
    parser.add_argument("--port", type=int, default=8768, help="Порт только на 127.0.0.1")
    args = parser.parse_args()
    with Receiver(args.port) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        print(f"Газик • ScanX   |   На ноутбуке: {url}\nКод до закрытия окна: {server.key}\n"
              "Только чтение OBD-II. Остановить: Ctrl+C.", flush=True)
        if args.tailscale:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                raise SystemExit(serve_private(url))
            finally:
                server.shutdown()
        else:
            server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
