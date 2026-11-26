"""Эмулятор DoIP-шлюза (ISO 13400-2) для проверки моста без машины.

Поднимает на 127.0.0.1 TCP-сервер (и UDP для поиска) на свободном порту. За шлюзом - блоки
выдуманной машины из эмулятора CAN (SimCar): логический адрес блока = его адрес запроса CAN
(7E0 и т.д.), отвечает он адресом ответа (7E8), как в словарях марок. Неизвестный адрес -
отказ 0x8003 «нет блока»; функциональный адрес E400 - общий OBD-запрос всем."""
from __future__ import annotations

import socket
import struct
import threading
from typing import List, Optional

from . import doip
from .sim import SimCar, demo_car

SIM_VIN = "SIMDOIP0000000001"


class SimDoipGateway:
    def __init__(self, car: Optional[SimCar] = None, require_activation_type: Optional[int] = None,
                 alive_check: bool = True, routing_code: int = 0x10) -> None:
        self.car = car or demo_car()
        self.addr = 0x1010
        self.routing_code = routing_code
        self.require_activation_type = require_activation_type
        self.alive_check = alive_check
        self.alive_replies = 0
        self.log: List[tuple] = []
        self.tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.tcp.bind(("127.0.0.1", 0))
        self.tcp.listen(2)
        self.port = self.tcp.getsockname()[1]
        self.udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.udp.bind(("127.0.0.1", self.port))
        self.stop = threading.Event()
        threading.Thread(target=self._serve_tcp, daemon=True).start()
        threading.Thread(target=self._serve_udp, daemon=True).start()

    def close(self) -> None:
        self.stop.set()
        for s in (self.tcp, self.udp):
            try:
                s.close()
            except OSError:
                pass

    def announce(self) -> bytes:
        body = SIM_VIN.encode() + struct.pack(">H", self.addr) + bytes(6) + bytes(6) + b"\x00"
        return doip.header(doip.T_ANNOUNCE, body)

    def _serve_udp(self) -> None:
        self.udp.settimeout(0.2)
        while not self.stop.is_set():
            try:
                data, peer = self.udp.recvfrom(4096)
            except (socket.timeout, OSError):
                continue
            try:
                _, ptype, _ = doip.parse_header(data)
            except Exception:                     # noqa: BLE001
                continue
            if ptype == doip.T_VIR:
                self.udp.sendto(self.announce(), peer)

    def _serve_tcp(self) -> None:
        self.tcp.settimeout(0.2)
        while not self.stop.is_set():
            try:
                conn, _ = self.tcp.accept()
            except (socket.timeout, OSError):
                continue
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _ecu(self, ta: int):
        return next((e for e in self.car.ecus if e.req_id == ta), None)

    def _client(self, conn: socket.socket) -> None:
        buf = b""
        active = False
        tester = 0
        conn.settimeout(0.2)

        def send(ptype: int, body: bytes) -> None:
            conn.sendall(doip.header(ptype, body))

        while not self.stop.is_set():
            try:
                chunk = conn.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while len(buf) >= 8:
                _, ptype, length = doip.parse_header(buf)
                if len(buf) < 8 + length:
                    break
                body, buf = buf[8:8 + length], buf[8 + length:]
                self.log.append((ptype, body))
                if ptype == doip.T_ROUTING_REQ:
                    tester, atype = struct.unpack(">HB", body[:3])
                    code = self.routing_code
                    if self.require_activation_type is not None and atype != self.require_activation_type:
                        code = 0x06
                    send(doip.T_ROUTING_RESP, struct.pack(">HHB", tester, self.addr, code) + bytes(4))
                    active = code == 0x10
                    if active and self.alive_check:
                        send(doip.T_ALIVE_REQ, b"")              # шлюз проверяет, жив ли тестер
                elif ptype == doip.T_ALIVE_RESP:
                    self.alive_replies += 1
                elif ptype == doip.T_DIAG:
                    sa, ta = struct.unpack(">HH", body[:4])
                    data = body[4:]
                    if not active or sa != tester:
                        send(doip.T_DIAG_NACK, struct.pack(">HHB", ta, sa, 0x02))
                        continue
                    if ta == doip.FUNCTIONAL:
                        send(doip.T_DIAG_ACK, struct.pack(">HHB", ta, sa, 0x00))
                        for e in self.car.ecus:
                            if getattr(e, "obd", False):
                                for resp in e.handle(data, True):
                                    send(doip.T_DIAG, struct.pack(">HH", e.resp_id, sa) + resp)
                        continue
                    ecu = self._ecu(ta)
                    if ecu is None:
                        send(doip.T_DIAG_NACK, struct.pack(">HHB", ta, sa, 0x03))
                        continue
                    send(doip.T_DIAG_ACK, struct.pack(">HHB", ta, sa, 0x00))
                    for resp in ecu.handle(data, False):
                        send(doip.T_DIAG, struct.pack(">HH", ecu.resp_id, sa) + resp)
        try:
            conn.close()
        except OSError:
            pass
