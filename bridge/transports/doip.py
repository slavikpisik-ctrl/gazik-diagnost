"""DoIP (ISO 13400-2): диагностика по Ethernet через разъём OBD (машины примерно с 2019:
BMW G-серии, VW MEB/MQB-evo, Volvo SPA, многие китайцы и электромобили).

Кабель ENET/DoIP: пары 3-11 / 12-13 (или 1-9 / 12-13) и линия активации - пин 8 (+5 В или
перемычка на 16 через резистор, как в кабеле BMW ENET). Ноутбук получает адрес сам
(DHCP машины или 169.254.x.x). Дальше:
  1) поиск: Vehicle Identification Request по UDP 13400 (широковещательно) -> объявление машины:
     VIN, логический адрес шлюза;
  2) TCP 13400 к шлюзу и активация маршрута (0x0005 -> 0x0006, код 0x10 - можно);
  3) UDS поверх TCP: Diagnostic Message 0x8001 (адрес тестера -> адрес блока), шлюз
     подтверждает 0x8002 (или отказывает 0x8003 - нет такого блока и т.п.), ответ блока - 0x8001.
Адрес блока в мосту - пара 'TA:SA' (как пара CAN-адресов), например '0010:0010'.
Только транспорт: всё, что можно и нельзя слать, решает мост выше (те же правила, что на CAN)."""
from __future__ import annotations

import socket
import struct
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Tuple

from .base import NoResponse, Transport, TransportError

PORT = 13400
VERSION = 0x02                 # ISO 13400-2:2012; 0x03 (2019) шлюзы тоже понимают в заголовке
VIR_VERSION = 0xFF             # для поиска допускается «любая версия»
TESTER = 0x0E80                # адрес тестера (внешний тестер: 0x0E00-0x0FFF)
FUNCTIONAL = 0xE400            # общий (функциональный) адрес для OBD-запросов

T_NACK = 0x0000
T_VIR = 0x0001
T_ANNOUNCE = 0x0004
T_ROUTING_REQ = 0x0005
T_ROUTING_RESP = 0x0006
T_ALIVE_REQ = 0x0007
T_ALIVE_RESP = 0x0008
T_DIAG = 0x8001
T_DIAG_ACK = 0x8002
T_DIAG_NACK = 0x8003

ROUTING_CODES = {
    0x00: "неизвестный адрес тестера", 0x01: "все соединения шлюза заняты",
    0x02: "адрес тестера уже занят другим соединением", 0x03: "этот адрес уже активен на другом соединении",
    0x04: "нужна авторизация (защищённый доступ производителя)", 0x05: "шлюз отклонил подтверждение",
    0x06: "такой тип активации не поддерживается", 0x07: "нужно TLS-соединение (защищённый DoIP)",
    0x10: "маршрут активирован", 0x11: "нужно подтверждение (на машине)",
}
NACK_CODES = {
    0x02: "неверный адрес тестера", 0x03: "нет блока с таким адресом", 0x04: "сообщение слишком длинное",
    0x05: "у шлюза не хватает памяти", 0x06: "блок недоступен (спит или за шлюзом нет связи)",
    0x07: "неизвестная сеть", 0x08: "ошибка транспорта внутри машины",
}


def header(ptype: int, payload: bytes, version: int = VERSION) -> bytes:
    return struct.pack(">BBHI", version, version ^ 0xFF, ptype, len(payload)) + payload


def parse_header(data: bytes) -> Tuple[int, int, int]:
    """-> (версия, тип, длина). Ошибка - TransportError."""
    if len(data) < 8:
        raise TransportError("DoIP: короткий заголовок")
    ver, inv, ptype, length = struct.unpack(">BBHI", data[:8])
    if ver ^ 0xFF != inv:
        raise TransportError(f"DoIP: испорчен заголовок (версия {ver:02X}/{inv:02X})")
    return ver, ptype, length


def parse_announce(payload: bytes) -> Optional[dict]:
    """Объявление машины / ответ на поиск: VIN, адрес шлюза, EID, GID, что дальше."""
    if len(payload) < 32:
        return None
    vin = payload[:17].decode("ascii", "replace").strip("\x00 ")
    addr = struct.unpack(">H", payload[17:19])[0]
    return {"vin": vin, "addr": addr, "eid": payload[19:25].hex(":").upper(),
            "gid": payload[25:31].hex(":").upper(), "action": payload[31],
            "sync": payload[32] if len(payload) > 32 else None}


def discover(timeout: float = 1.5, targets: Tuple[str, ...] = ("255.255.255.255",),
             port: int = PORT) -> List[dict]:
    """Найти машины в сети: широковещательный запрос по UDP 13400. -> [{'ip', 'vin', 'addr', ...}]."""
    found: Dict[Tuple[str, int], dict] = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        msg = header(T_VIR, b"", VIR_VERSION)
        for target in targets:
            try:
                sock.sendto(msg, (target, port))
            except OSError:
                continue
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            sock.settimeout(max(0.01, deadline - time.monotonic()))
            try:
                data, (ip, _) = sock.recvfrom(4096)
            except socket.timeout:
                break
            except OSError:
                break
            try:
                _, ptype, length = parse_header(data)
            except TransportError:
                continue
            if ptype == T_ANNOUNCE and length == len(data) - 8:
                info = parse_announce(data[8:])
                if info:
                    info["ip"] = ip
                    found[(ip, info["addr"])] = info
    finally:
        sock.close()
    return list(found.values())


class DoipTransport(Transport):
    kind = "doip"
    is_can = True                    # OBD/UDS - те же сообщения, что по ISO 15765 (полные, с длиной)
    supports_capture = False         # сырой шины нет: только запрос-ответ через шлюз

    def __init__(self, host: str = "", port: int = PORT, tester: int = TESTER, activation: int = 0x00,
                 discover_fn: Callable[..., List[dict]] = discover,
                 connect_fn: Callable[[Tuple[str, int], float], socket.socket] = socket.create_connection) -> None:
        super().__init__()
        self.host, self.port, self.tester, self.activation = host.strip(), port, tester, activation
        self._discover, self._connect = discover_fn, connect_fn
        self.sock: Optional[socket.socket] = None
        self.buf = b""
        self.diag: Deque[Tuple[int, bytes]] = deque()        # (адрес блока, ответ)
        self.acks: Deque[Tuple[int, int, int]] = deque()     # (адрес, тип 8002/8003, код)
        self.ta_for_rx: Dict[int, int] = {}
        self.vin = ""
        self.entity = 0
        self.alive_answered = 0
        self.on_close: List[Callable[[], None]] = []

    # -- жизненный цикл ------------------------------------------------------
    def open(self) -> None:
        host = self.host
        if not host:
            cars = self._discover()
            if not cars:
                raise TransportError("DoIP: машина в сети не найдена. Кабель ENET/DoIP с линией активации "
                                     "(пин 8), зажигание включено, у сетевой карты ноутбука адрес получен "
                                     "(DHCP или 169.254.x.x)? Можно указать адрес: connect('doip', '169.254.x.x')")
            hosts = sorted({car["ip"] for car in cars})
            if len(hosts) > 1:
                raise TransportError("DoIP: найдено несколько шлюзов — " + ", ".join(hosts[:8]) +
                                     ". Укажи IP нужной машины в connect(adapter='doip', port='IP').")
            host = cars[0]["ip"]
            self.vin, self.entity = cars[0].get("vin", ""), cars[0].get("addr", 0)
        try:
            self.sock = self._connect((host, self.port), 3.0)
        except OSError as exc:
            raise TransportError(f"DoIP: не подключиться к {host}:{self.port} ({exc})") from None
        self.host = host
        self.sock.settimeout(0.2)
        payload = struct.pack(">HB", self.tester, self.activation) + b"\x00" * 4
        self._write(T_ROUTING_REQ, payload)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            msg = self._read(deadline - time.monotonic())
            if msg is None:
                continue
            ptype, body = msg
            if ptype == T_ROUTING_RESP and len(body) >= 5:
                code = body[4]
                self.entity = struct.unpack(">H", body[2:4])[0]
                if code != 0x10:
                    self.close()
                    raise TransportError(f"DoIP: шлюз не открыл маршрут - {ROUTING_CODES.get(code, f'код {code:02X}')}")
                return
            if ptype == T_NACK:
                self.close()
                raise TransportError(f"DoIP: шлюз отверг запрос (код {body[:1].hex()})")
        self.close()
        raise TransportError("DoIP: шлюз не ответил на активацию маршрута")

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        while self.on_close:
            try:
                self.on_close.pop()()
            except Exception:                  # noqa: BLE001 - закрытие не должно падать
                pass

    def describe(self) -> str:
        vin = f", VIN {self.vin}" if self.vin else ""
        return f"DoIP {self.host}:{self.port} (шлюз 0x{self.entity:04X}, тестер 0x{self.tester:04X}{vin})"

    # -- низкий уровень ----------------------------------------------------------
    def _write(self, ptype: int, payload: bytes) -> None:
        if self.sock is None:
            raise TransportError("DoIP: нет соединения")
        try:
            self.sock.sendall(header(ptype, payload))
        except OSError as exc:
            raise TransportError(f"DoIP: обрыв связи ({exc})") from None

    def _read(self, timeout: float) -> Optional[Tuple[int, bytes]]:
        """Одно сообщение DoIP или None за timeout. Проверку связи шлюза (alive check) отвечает сам."""
        if self.sock is None:
            raise TransportError("DoIP: нет соединения")
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if len(self.buf) >= 8:
                _, ptype, length = parse_header(self.buf)
                if length > 1 << 20:
                    raise TransportError("DoIP: слишком длинное сообщение")
                if len(self.buf) >= 8 + length:
                    body = self.buf[8:8 + length]
                    self.buf = self.buf[8 + length:]
                    if ptype == T_ALIVE_REQ:
                        self._write(T_ALIVE_RESP, struct.pack(">H", self.tester))
                        self.alive_answered += 1
                        continue
                    return ptype, body
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(min(left, 0.2))
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError as exc:
                raise TransportError(f"DoIP: обрыв связи ({exc})") from None
            if not chunk:
                raise TransportError("DoIP: шлюз закрыл соединение")
            self.buf += chunk

    def _pump(self, timeout: float) -> bool:
        msg = self._read(timeout)
        if msg is None:
            return False
        ptype, body = msg
        if ptype == T_DIAG and len(body) >= 4:
            sa = struct.unpack(">H", body[:2])[0]
            self.diag.append((sa, body[4:]))
        elif ptype in (T_DIAG_ACK, T_DIAG_NACK) and len(body) >= 5:
            sa = struct.unpack(">H", body[:2])[0]
            self.acks.append((sa, ptype, body[4]))
        return True

    def _wait_ack(self, ta: int, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            for item in list(self.acks):
                if item[0] == ta:
                    self.acks.remove(item)
                    if item[1] == T_DIAG_NACK:
                        raise NoResponse(f"DoIP: {NACK_CODES.get(item[2], f'отказ шлюза {item[2]:02X}')} "
                                         f"(адрес 0x{ta:04X})")
                    return
            left = deadline - time.monotonic()
            if left <= 0:
                raise NoResponse(f"DoIP: шлюз не подтвердил запрос к 0x{ta:04X}")
            self._pump(left)

    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        self.ta_for_rx[rx_id] = tx_id
        self._write(T_DIAG, struct.pack(">HH", self.tester, tx_id) + payload)
        self._wait_ack(tx_id, min(max(timeout, 0.5), 2.0))

    def _take(self, addrs: Tuple[int, ...]) -> Optional[bytes]:
        for item in list(self.diag):
            if item[0] in addrs:
                self.diag.remove(item)
                return item[1]
        return None

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        addrs = (rx_id, self.ta_for_rx.get(rx_id, rx_id))        # блок отвечает своим адресом
        deadline = time.monotonic() + timeout
        while True:
            got = self._take(addrs)
            if got is not None:
                return got
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self._pump(left)

    def request_functional(self, tx_id: int, payload: bytes, timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        """Общий запрос (OBD): на функциональный адрес DoIP, ответы всех блоков за timeout."""
        self.diag.clear()
        self._write(T_DIAG, struct.pack(">HH", self.tester, FUNCTIONAL) + payload)
        try:
            self._wait_ack(FUNCTIONAL, min(max(timeout, 0.5), 2.0))
        except NoResponse:
            return []
        out: List[Tuple[int, bytes]] = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._pump(deadline - time.monotonic())
            while self.diag:
                sa, data = self.diag.popleft()
                if not (len(data) >= 3 and data[0] == 0x7F and data[2] == 0x78):
                    out.append((sa, data))
        return out

    def probe(self, tx_ids: List[int], timeout: float = 0.05) -> Dict[int, List[int]]:
        """Кто есть за шлюзом: 3E 00 на каждый адрес. Нет блока - шлюз сразу отвечает отказом."""
        found: Dict[int, List[int]] = {}
        for ta in tx_ids:
            self.diag.clear()
            try:
                self._write(T_DIAG, struct.pack(">HH", self.tester, ta) + b"\x3E\x00")
                self._wait_ack(ta, 0.5)
            except NoResponse:
                continue
            deadline = time.monotonic() + max(timeout, 0.1)
            while time.monotonic() < deadline:
                if self.diag:
                    sa, data = self.diag.popleft()
                    if data[:1] == b"\x7E" or data[:2] == b"\x7F\x3E":
                        found.setdefault(ta, [])
                        if sa not in found[ta]:
                            found[ta].append(sa)
                        break
                    continue
                self._pump(deadline - time.monotonic())
        return found


# Где искать блоки за шлюзом DoIP (логические адреса), если словаря нет
PROBE_RANGES = [(0x0001, 0x00FF), (0x0700, 0x07FF), (0x1000, 0x10FF), (0x4000, 0x40FF)]
