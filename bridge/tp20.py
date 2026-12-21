"""VW TP2.0 + KWP2000: как говорят блоки VW/Skoda/Audi/Seat примерно 2004-2012 годов.

Транспорт поверх сырого CAN (формат по описанию jazdw.net/tp20; проверен на
записи обмена в tests/test_smoke.py):
  установка канала:  тестер -> 0x200:  [адрес блока, C0, 00, 10, 00, 03, 01]
                     блок -> 0x200+адрес: [00, D0, rx_lo, rx_hi, tx_lo, tx_hi, 01]
                     тестер дальше слушает rx (обычно 0x300), передаёт на tx (0x740...)
  параметры канала:  A0 0F 8A FF 32 FF  ->  A1 <блок> <T1> <T2> <T3> <T4>
  данные: первый байт = вид (старшие 4 бита) | номер пакета (младшие 4 бита)
     0x0 ждать подтверждения, будут ещё   0x1 ждать подтверждения, последний
     0x2 без подтверждения, будут ещё     0x3 без подтверждения, последний
     0xB подтверждение (готов к следующему), 0x9 подтверждение (не готов)
     в первом пакете сообщения после байта вида - 2 байта длины
  проверка канала A3 -> A1 ..., разрыв A8.
Поверх канала - KWP2000; первым делом, как любой тестер VAG, открываем
диагностическую сессию 10 89 (ничего в машине не меняет).
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Tuple

from . import dtc_text
from .safety import Risk, classify
from .transports.base import Transport, TransportError
from .uds import dtc2_to_sae

Frame = Tuple[int, bytes]

SETUP_ID = 0x200
TESTER_RX = 0x300           # где тестер просит блок отвечать
PARAMS = b"\xA0\x0F\x8A\xFF\x32\xFF"
KWP_SESSION = b"\x10\x89"
CHANNEL_REPLY = b"\xA1" + PARAMS[1:]
# Audi A6 3.0 TDI, 03.12.2026: после обрыва блок молчал на открытие канала 2-3 с, потом отвечал.
REOPEN_PAUSES = (0.3, 1.0, 2.0)

_pause = time.sleep


class Tp20Error(TransportError):
    pass


class Tp20Silent(Tp20Error):
    """Блок с таким адресом не отозвался на открытие канала: его просто нет."""


class Tp20Link:
    """Один канал TP2.0 с одним блоком."""

    def __init__(self, send_frame: Callable[[int, bytes], None],
                 recv_frame: Callable[[float], Optional[Frame]], dest: int) -> None:
        self._send = send_frame
        self._recv = recv_frame
        self.dest = dest
        self.rx = 0
        self.tx = 0
        self.block = 15
        self.seq_tx = 0
        self.alive = False
        self.last_io = 0.0
        self._pending: Deque[bytes] = deque()

    # -- низкий уровень ------------------------------------------------------------
    def _wait(self, match: Callable[[int, bytes], bool], timeout: float) -> Optional[bytes]:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            frame = self._recv(min(left, 0.05))
            if frame is None:
                continue
            can_id, data = frame
            if self.alive and can_id == self.rx and data[:1] == b"\xA3":
                self._send(self.tx, CHANNEL_REPLY)      # блок проверяет канал: без ответа он его закроет
                continue
            if match(can_id, data):
                return data
            if self.alive and can_id == self.rx and data[:1] == b"\xA8":
                self.alive = False
                raise Tp20Error("блок закрыл канал TP2.0")
            if self.alive and can_id == self.rx and data and data[0] >> 4 <= 0x3:
                self._pending.append(data)      # данные блока, пришедшие раньше времени

    def _next_rx(self, deadline: float) -> Optional[bytes]:
        if self._pending:
            return self._pending.popleft()
        return self._wait(lambda cid, d: cid == self.rx and bool(d), deadline - time.monotonic())

    # -- канал ----------------------------------------------------------------------
    def open(self, timeout: float = 1.0) -> None:
        self._pending.clear()
        self._send(SETUP_ID, bytes([self.dest, 0xC0, 0x00, 0x10,
                                    TESTER_RX & 0xFF, (TESTER_RX >> 8) & 0x07, 0x01]))
        resp = self._wait(lambda cid, d: cid == SETUP_ID + self.dest and len(d) >= 6
                          and d[1] == 0xD0, timeout)
        if resp is None:
            raise Tp20Silent(f"блок 0x{self.dest:02X} не открыл канал TP2.0 (молчит)")
        self.rx = resp[2] | ((resp[3] & 0x07) << 8)
        self.tx = resp[4] | ((resp[5] & 0x07) << 8)
        self._send(self.tx, PARAMS)
        params = self._wait(lambda cid, d: cid == self.rx and d[:1] == b"\xA1", timeout)
        if params is None:
            self._send(self.tx, b"\xA8")        # освободить канал у блока, иначе он держит его до своего таймаута
            raise Tp20Error(f"блок 0x{self.dest:02X} не принял параметры канала")
        self.block = params[1] if len(params) > 1 and params[1] else 15
        self.seq_tx = 0
        self.alive = True
        self.last_io = time.monotonic()

    def test(self, timeout: float = 0.5) -> bool:
        """Проверка канала (A3): жив ли он ещё."""
        if not self.alive:
            return False
        self._send(self.tx, b"\xA3")
        try:
            ok = self._wait(lambda cid, d: cid == self.rx and d[:1] == b"\xA1", timeout) is not None
        except Tp20Error:                       # вместо ответа блок закрыл канал
            ok = False
        self.alive = ok
        if ok:
            self.last_io = time.monotonic()
        return ok

    def close(self) -> None:
        if self.alive:
            try:
                self._send(self.tx, b"\xA8")
            except TransportError:
                pass
        self.alive = False

    # -- сообщения -------------------------------------------------------------------
    def send_message(self, payload: bytes, timeout: float = 1.0) -> None:
        if not self.alive:
            raise Tp20Error("канал TP2.0 закрыт")
        if not payload or len(payload) > 0xFFFF:
            raise Tp20Error("недопустимая длина сообщения")
        data = bytes([len(payload) >> 8, len(payload) & 0xFF]) + payload
        chunks = [data[i:i + 7] for i in range(0, len(data), 7)]
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            block_end = (i + 1) % self.block == 0
            op = 0x10 if last else (0x00 if block_end else 0x20)
            self._send(self.tx, bytes([op | self.seq_tx]) + chunk)
            self.seq_tx = (self.seq_tx + 1) & 0x0F
            if last or block_end:
                self._wait_ack(timeout)
        self.last_io = time.monotonic()

    def _wait_ack(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while True:
            ack = self._wait(lambda cid, d: cid == self.rx and bool(d)
                             and d[0] >> 4 in (0xB, 0x9) and (d[0] & 0x0F) == self.seq_tx,
                             deadline - time.monotonic())
            if ack is None:
                self.alive = False
                raise Tp20Error("блок не подтвердил приём (канал TP2.0 оборвался)")
            if ack[0] >> 4 == 0xB:
                return
            deadline = max(deadline, time.monotonic() + 0.5)   # «не готов» - ждём ещё

    def recv_message(self, timeout: float) -> Optional[bytes]:
        deadline = time.monotonic() + timeout
        buf: Optional[bytearray] = None
        total = 0
        while True:
            data = self._next_rx(deadline)
            if data is None:
                if buf is not None:
                    raise Tp20Error("ответ блока оборвался на середине")
                return None
            kind = data[0] >> 4
            if data[0] == 0xA8:
                self.alive = False
                raise Tp20Error("блок закрыл канал TP2.0")
            if kind > 0x3:
                continue                         # подтверждения и служебные пакеты
            body = data[1:]
            if buf is None:
                if len(body) < 2:
                    continue
                total = (body[0] << 8) | body[1]
                buf = bytearray(body[2:])
            else:
                buf.extend(body)
            if kind in (0x0, 0x1):
                self._send(self.tx, bytes([0xB0 | ((data[0] + 1) & 0x0F)]))
            if kind in (0x1, 0x3) or len(buf) >= total:
                self.last_io = time.monotonic()
                return bytes(buf[:total])


class RawCan:
    """То, что нужно TP2.0 от адаптера: слать и принимать сырые CAN-кадры."""

    def open(self) -> None: ...
    def close(self) -> None: ...
    def send_frame(self, can_id: int, data: bytes) -> None: ...
    def recv_frame(self, timeout: float) -> Optional[Frame]: ...
    def describe(self) -> str: return "сырой CAN"
    def voltage(self) -> Optional[float]: return None


class Tp20Transport(Transport):
    """Адаптер в режиме TP2.0: request(адрес блока, 0, запрос KWP).

    Адрес блока - логический адрес VAG (01 двигатель, 03 ABS, 17 приборка...).
    Каналы открываются по требованию; если канал умер между командами (люди
    думают дольше, чем блок ждёт), он открывается заново вместе с сессией 10 89.
    Чтение переживает и обрыв посреди обмена: мост ждёт, открывает канал и повторяет
    запрос. Команды, которые меняют машину, после обрыва не повторяются: блок мог их
    уже выполнить.
    """
    kind = "tp20"
    supports_capture = False
    supports_long_requests = True

    def __init__(self, raw: RawCan, idle_check: float = 1.5) -> None:
        super().__init__()
        self.raw = raw
        self.idle_check = idle_check
        self.links: Dict[int, Tp20Link] = {}
        self._current: Optional[Tp20Link] = None
        self._lock = threading.RLock()
        self._answered: set = set()           # эти блоки в текущем подключении уже отвечали
        self._fresh = True                    # после переподключения блок может ещё держать старый канал
        self.recovered = 0

    def open(self) -> None:
        self.raw.open()
        self._answered.clear()
        self._fresh = True

    def close(self) -> None:
        with self._lock:
            for link in self.links.values():
                link.close()
            self.links.clear()
            self.raw.close()

    def describe(self) -> str:
        return f"{self.raw.describe()}, режим VW TP2.0 / KWP2000 (VAG ~2004-2012)"

    def voltage(self) -> Optional[float]:
        return self.raw.voltage()

    def _link(self, dest: int, timeout: float = 1.0) -> Tp20Link:
        if not 0 < dest < 0x100:
            raise Tp20Error(f"в режиме TP2.0 блок задаётся адресом VAG (01..FF), а не 0x{dest:X}")
        for other in self.links.values():      # как VCDS: один открытый канал за раз
            if other.dest != dest and other.alive:
                other.close()
        link = self.links.get(dest)
        if link is None:
            link = Tp20Link(self.raw.send_frame, self.raw.recv_frame, dest)
            self.links[dest] = link
        if link.alive and time.monotonic() - link.last_io >= self.idle_check and not link.test():
            link.alive = False
        if not link.alive:
            link.open(min(max(timeout * 0.5, 0.12), 1.0))   # есть ли блок - видно сразу
            link.send_message(KWP_SESSION)
            resp = link.recv_message(2.0)
            if resp is None or resp[:1] != b"\x50":
                raise Tp20Error(f"блок 0x{dest:02X} не открыл диагностическую сессию "
                                f"(ответ {resp.hex(' ').upper() if resp else 'нет'})")
        return link

    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        with self._lock:
            self._current = self._link(tx_id, timeout)
            try:
                self._current.send_message(payload, timeout)
            except Tp20Error:
                # блок мог закрыть канал между проверкой и запросом - открыть заново и повторить раз
                self._current.alive = False
                self._current = self._link(tx_id, timeout)
                self._current.send_message(payload, timeout)

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        with self._lock:
            if self._current is None:
                return None
            return self._current.recv_message(timeout)

    def request(self, tx_id: int, rx_id: int, payload: bytes,
                timeout: float = 1.0, pending_timeout: float = 8.0) -> bytes:
        fresh, self._fresh = self._fresh, False
        try:
            resp = super().request(tx_id, rx_id, payload, timeout, pending_timeout)
        except Tp20Error as exc:
            if classify(payload)[0] is not Risk.READ:
                raise
            if tx_id in self._answered:
                pauses = REOPEN_PAUSES
            elif fresh and 0 < tx_id < 0x100:
                pauses = REOPEN_PAUSES[1:2]
            else:
                raise                          # блока нет: перебор адресов не задерживаем
            resp = self._read_again(exc, pauses, tx_id, rx_id, payload, timeout, pending_timeout)
        self._answered.add(tx_id)
        return resp

    def _read_again(self, error: Tp20Error, pauses: Tuple[float, ...], tx_id: int, *args) -> bytes:
        for pause in pauses:
            _pause(pause)
            with self._lock:
                link = self.links.get(tx_id)
                if link is not None:
                    link.close()
            try:
                resp = super().request(tx_id, *args)
            except Tp20Error as exc:
                error = exc
                continue
            self.recovered += 1
            return resp
        self._answered.discard(tx_id)          # блок пропал: следующие запросы не ждут по полному кругу
        raise error

    def request_functional(self, tx_id: int, payload: bytes,
                           timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        raise TransportError("в режиме TP2.0 общий OBD-II недоступен: для него подключись "
                             "в обычном режиме (connect без protocol='tp20')")


# --- KWP2000 по-фольксвагеновски ---------------------------------------------------
IDENT = b"\x1A\x9B"
READ_DTCS = b"\x18\x02\xFF\x00"
READ_POWERTRAIN_DTCS = b"\x18\x00\xFF\x00"  # Audi 3.0 V6 TDI ASB и 09L
CLEAR_DTCS = b"\x14\xFF\x00"


def decode_ident(resp: bytes) -> str:
    """Ответ 5A 9B ...: номер детали, версия, название - печатные куски через ' | '."""
    body = resp[2:] if resp[:2] == b"\x5A\x9B" else resp
    parts, cur = [], bytearray()
    for b in body:
        if 0x20 <= b < 0x7F:
            cur.append(b)
            continue
        if len(cur.strip()) >= 3:
            parts.append(cur.decode("ascii").strip())
        cur = bytearray()
    if len(cur.strip()) >= 3:
        parts.append(cur.decode("ascii").strip())
    return " | ".join(parts) or body.hex(" ").upper()


def obd_of_vag(value: int) -> Optional[str]:
    """Код VAG -> код OBD, где он есть (16555 -> P0171)."""
    if 16384 <= value < 17384:
        return f"P{value - 16384:04d}"
    if 17408 <= value < 18408:
        return f"P{value - 16408:04d}"
    return None


def vag_code_text(value: int) -> str:
    """Код VAG (5 цифр, как в VCDS) и, где он есть, код OBD.

    16384..17383 - P0000..P0999 (16555 = P0171, 16684 = P0300, 16804 = P0420);
    17408..18407 - P1000..P1999 (17965 = P1557, 17978 = P1570, 18010 = P1602).
    """
    text = f"{value:05d}"
    if 16384 <= value < 17384:
        text += f" (= P{value - 16384:04d})"
    elif 17408 <= value < 18408:
        text += f" (= P{value - 16408:04d})"
    return text


def decode_dtcs(resp: bytes, *, packed_sae: bool = False) -> List[str]:
    """Ответ 58 <число> (старший, младший, статус)*."""
    if len(resp) < 2 or resp[0] != 0x58:
        return []
    out = []
    body = resp[2:]
    for i in range(0, len(body) - 2, 3):
        code = (body[i] << 8) | body[i + 1]
        if code == 0xFFFF:
            continue                             # так некоторые блоки пишут «ошибок нет»
        obd = dtc2_to_sae(body[i], body[i + 1]) if packed_sae else obd_of_vag(code)
        shown = obd if packed_sae else vag_code_text(code)
        line = f"{shown}, статус 0x{body[i + 2]:02X}"
        if obd and dtc_text.known(obd):
            line += f" - {dtc_text.describe(obd)}"
        out.append(line)
    return out


# ---------------- группы измерений VAG (KWP 21 GG -> 61 GG [тип a b] x n) ----------------
# Формулы по типу значения - из открытой таблицы KWP1281 Measuring Block Value Formulas
# (gist mnaberez/453fb349a9a46283ac4f789181b792ac); в KWP2000 по TP2.0 ответ устроен так же.
def _s(text: str):
    return lambda a, b: text


def _signed(b: int) -> int:
    return b - 256 if b > 128 else b


GROUP_FORMULAS = {
    1: (lambda a, b: 0.2 * a * b, "об/мин"),
    2: (lambda a, b: a * 0.002 * b, "%"),
    3: (lambda a, b: a * 0.002 * b, "°"),
    4: (lambda a, b: (b - 127) * 0.01 * a, "° (+ после ВМТ)"),
    5: (lambda a, b: 0.1 * a * b - 10 * a, "°C"),
    6: (lambda a, b: 0.001 * a * b, "В"),
    7: (lambda a, b: 0.01 * a * b, "км/ч"),
    8: (lambda a, b: 0.1 * a * b, ""),
    9: (lambda a, b: (b - 127) * 0.02 * a, "°"),
    10: (lambda a, b: "ХОЛОДНЫЙ" if b == 0 else "ПРОГРЕТ", ""),
    11: (lambda a, b: 0.0001 * a * (b - 128) + 1, ""),
    12: (lambda a, b: 0.001 * a * b, "Ом"),
    13: (lambda a, b: (b - 127) * 0.001 * a, "мм"),
    14: (lambda a, b: 0.005 * a * b, "бар"),
    15: (lambda a, b: 0.01 * a * b, "мс"),
    16: (lambda a, b: format(b & a, "08b"), "биты"),
    17: (lambda a, b: chr(a) + chr(b), ""),
    18: (lambda a, b: 0.04 * a * b, "мбар"),
    19: (lambda a, b: a * b * 0.01, "л"),
    20: (lambda a, b: a * (b - 128) / 128, "%"),
    21: (lambda a, b: 0.001 * a * b, "В"),
    22: (lambda a, b: 0.001 * a * b, "мс"),
    23: (lambda a, b: b / 256 * a, "%"),
    24: (lambda a, b: 0.001 * a * b, "А"),
    25: (lambda a, b: (b * 256 + a) / 182, "г/с"),
    26: (lambda a, b: b - a, "°C"),
    27: (lambda a, b: (128 - b) * 0.01 * a, "° (+ после ВМТ)"),
    28: (lambda a, b: b - a, ""),
    31: (lambda a, b: b / 2560 * a, "°C"),
    32: (lambda a, b: _signed(b), ""),
    33: (lambda a, b: 100 * b / a if a else 100 * b, "%"),
    34: (lambda a, b: (b - 128) * 0.01 * a, "кВт"),
    35: (lambda a, b: 0.01 * a * b, "л/ч"),
    36: (lambda a, b: b * 10 + a * 2560, "км"),
    38: (lambda a, b: (b - 128) * 0.001 * a, "°"),
    39: (lambda a, b: b / 256 * a, "мг/ход"),
    40: (lambda a, b: b * 0.1 + 25.5 * a - 400, "А"),
    41: (lambda a, b: b + a * 255, "А·ч"),
    42: (lambda a, b: b * 0.1 + 25.5 * a - 400, "кВт"),
    43: (lambda a, b: b * 0.1 + 25.5 * a, "В"),
    45: (lambda a, b: 0.1 * a * b / 100, ""),
    51: (lambda a, b: (b - 128) / 255 * a, "мг/ход"),
    52: (lambda a, b: b * 0.02 * a - a, "Нм"),
    53: (lambda a, b: (b - 128) * 1.4222 + 0.006 * a, "г/с"),
    54: (lambda a, b: a * 256 + b, ""),
    55: (lambda a, b: a * b / 200, "с"),
    56: (lambda a, b: a * 256 + b, "WSC"),
    57: (lambda a, b: a * 256 + b + 65536, "WSC"),
    59: (lambda a, b: (a * 256 + b) / 32768, ""),
    60: (lambda a, b: (a * 256 + b) * 0.01, "с"),
    61: (lambda a, b: (b - 128) / a if a else b - 128, ""),
    62: (lambda a, b: 0.256 * a * b, "с"),
    64: (lambda a, b: a + b, "Ом"),
    65: (lambda a, b: 0.01 * a * (b - 127), "мм"),
    66: (lambda a, b: a * b / 511.12, "В"),
    67: (lambda a, b: 640 * a + b * 2.5, "°"),
    68: (lambda a, b: (256 * a + b) / 7.365, "°/с"),
    69: (lambda a, b: (256 * a + b) * 0.3254, "бар"),
    70: (lambda a, b: (256 * a + b) * 0.192, "м/с²"),
}


def group_request(group: int) -> bytes:
    return bytes([0x21, group & 0xFF])


def decode_group(resp: bytes) -> List[Tuple[object, str]]:
    """61 GG [тип a b]... -> [(значение, единица)]. Неизвестный тип - сырые байты."""
    out: List[Tuple[object, str]] = []
    body = resp[2:] if resp[:1] == b"\x61" else b""
    for i in range(0, len(body) - 2, 3):
        kind, a, b = body[i], body[i + 1], body[i + 2]
        formula = GROUP_FORMULAS.get(kind)
        if formula is None:
            out.append((f"[{kind:02X} {a:02X} {b:02X}]", "сырое"))
            continue
        try:
            value = formula[0](a, b)
        except (ZeroDivisionError, ValueError):
            value = f"[{kind:02X} {a:02X} {b:02X}]"
        if isinstance(value, float):
            value = round(value, 3)
        out.append((value, formula[1]))
    return out


def format_group(group: int, resp: bytes) -> str:
    vals = decode_group(resp)
    if not vals:
        return f"группа {group:03d}: пусто"
    parts = [f"{v:g} {u}".rstrip() if isinstance(v, (int, float)) else f"{v} {u}".rstrip()
             for v, u in vals]
    return f"группа {group:03d}: " + " | ".join(parts)
