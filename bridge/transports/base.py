"""Общий интерфейс адаптера.

Любой адаптер умеет главное: отправить блоку запрос и вернуть полный ответ
(request), а также задать общий OBD-вопрос всем блокам сразу
(request_functional). Запись шины (capture) умеют не все.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Dict, List, Optional, Set, Tuple

from ..isotp import IsoTpError, IsoTpLink, Reassembler, build_frames, PAD_DEFAULT
from ..uds import is_response_to

Frame = Tuple[int, bytes]
FrameSink = Callable[[float, int, bytes], None]     # (время, CAN ID, данные)


class TransportError(Exception):
    """Сбой связи с адаптером или машиной."""


class NoResponse(TransportError):
    """Блок не ответил за отведённое время."""


class Transport:
    kind = "base"
    is_can = True                    # False: K-line/J1850 через ELM327 (только общий OBD)
    supports_capture = False         # умеет ли писать сырую шину
    supports_long_requests = True    # умеет ли запросы длиннее 7 байт

    def __init__(self) -> None:
        self.journal: Optional[Callable[[dict], None]] = None
        self.journal_mute = False        # не писать в журнал (служебные напоминания)
        self.pad: Optional[int] = PAD_DEFAULT
        # расширенная адресация ISO-TP (BMW): (запрос, ответ) -> адрес блока в первом байте кадра.
        # Ответ блока несёт в первом байте адрес тестера = младший байт адреса запроса (6F1 -> F1).
        self.ext_addr: Dict[Tuple[int, int], int] = {}
        # адреса тестера, с которых вся связь с 6xx - расширенная (BMW: 6F1 -> 6xx, адрес = xx)
        self.ext_testers: Set[int] = set()
        # крючки удержания сессий (keepalive.py): до запроса и после ответа
        self.before_request: Optional[Callable[[int, int], None]] = None
        self.observer: Optional[Callable[[int, int, bytes, bytes], None]] = None

    # -- жизненный цикл ------------------------------------------------------
    def open(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def describe(self) -> str:
        return self.kind

    def voltage(self) -> Optional[float]:
        """Напряжение бортсети, если адаптер умеет его мерить."""
        return None

    # -- низкий уровень: реализуют наследники --------------------------------
    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        raise NotImplementedError

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        raise NotImplementedError

    def ext_for(self, tx_id: int, rx_id: int) -> Optional[int]:
        """Адрес блока для расширенной адресации ISO-TP или None (обычная адресация)."""
        ext = self.ext_addr.get((tx_id, rx_id))
        if ext is None and tx_id in self.ext_testers and 0x600 <= rx_id <= 0x6FF:
            ext = rx_id & 0xFF
        return ext

    def probe_ext(self, tester_tx: int, targets: List[int],
                  timeout: float = 0.05) -> Dict[int, List[int]]:
        """Поиск блоков с расширенной адресацией (BMW): {адрес блока: [ID ответа]}."""
        raise TransportError("этот адаптер не умеет искать блоки с расширенной адресацией (BMW)")

    # -- запрос/ответ ---------------------------------------------------------
    def request(self, tx_id: int, rx_id: int, payload: bytes,
                timeout: float = 1.0, pending_timeout: float = 8.0) -> bytes:
        """Запрос одному блоку. Сам пережидает ответ 'подождите' (NRC 0x78)."""
        if self.before_request is not None:
            self.before_request(tx_id, rx_id)
        record = {"t": time.time(), "kind": "request", "tx": f"{tx_id:X}",
                  "rx": f"{rx_id:X}", "req": payload.hex().upper()}
        try:
            self._send(tx_id, rx_id, payload, timeout)
            deadline = time.monotonic() + timeout
            waited = False
            while True:
                left = deadline - time.monotonic()
                resp = self._recv(rx_id, max(left, 0.0))
                if resp is None:
                    if waited:
                        raise NoResponse("блок попросил подождать и так и не ответил")
                    raise NoResponse("нет ответа от блока")
                if not is_response_to(payload, resp):
                    if left <= 0:
                        raise NoResponse("нет ответа от блока")
                    continue                      # чужой или запоздавший ответ
                if len(resp) >= 3 and resp[0] == 0x7F and resp[2] == 0x78:
                    waited = True
                    deadline = time.monotonic() + pending_timeout
                    continue
                record["resp"] = resp.hex().upper()
                if self.observer is not None:
                    self.observer(tx_id, rx_id, payload, resp)
                return resp
        except TransportError as exc:
            record["error"] = str(exc)
            raise
        finally:
            if not self.journal_mute:
                self._log(record)

    def probe(self, tx_ids: List[int], timeout: float = 0.05) -> Dict[int, List[int]]:
        """Поиск блоков без словаря: кто отвечает на 3E 00 по каждому адресу запроса."""
        raise TransportError("этот адаптер не умеет искать блоки без словаря")

    def request_functional(self, tx_id: int, payload: bytes,
                           timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        """Общий запрос (OBD 0x7DF): ответы всех откликнувшихся блоков."""
        raise NotImplementedError

    # -- запись шины -----------------------------------------------------------
    def capture(self, stop: threading.Event, on_frame: FrameSink) -> None:
        raise TransportError("этот адаптер не умеет записывать шину: нужен J2534")

    # -- сырая шина: слушать и слать кадры как есть ------------------------------
    def listen(self, seconds: float, on_frame: FrameSink, ids: Optional[List[int]] = None) -> str:
        """Слушать всю шину seconds секунд (ids - только эти ID). Вернёт замечание или ''."""
        wanted = set(ids) if ids else None
        stop = threading.Event()
        timer = threading.Timer(seconds, stop.set)

        def sink(ts: float, can_id: int, data: bytes) -> None:
            if wanted is None or can_id in wanted:
                on_frame(ts, can_id, data)
        timer.start()
        try:
            self.capture(stop, sink)
        finally:
            timer.cancel()
        return ""

    def send_raw(self, frames: List[Tuple[int, bytes]], period: float,
                 listen_after: float) -> List[Tuple[float, int, bytes]]:
        """Отправить кадры как есть (без ISO-TP), между ними пауза period, после последнего
        слушать listen_after секунд. Вернёт всё, что пришло за это время."""
        raise TransportError("этот адаптер не умеет отправлять сырые кадры CAN")

    def _log(self, record: dict) -> None:
        if self.journal is not None:
            try:
                self.journal(record)
            except Exception:
                pass                              # журнал не должен ронять обмен


PROBE = b"\x3E\x00"          # «тестер на связи»: ничего не меняет, отвечает любой живой блок


def probe_reply(data: bytes) -> bool:
    """Одиночный кадр ISO-TP с ответом на 3E: 7E (да; у GM GMLAN - один байт 7E)
    или 7F 3E (отказ - но блок есть)."""
    if len(data) < 2 or data[0] >> 4 != 0 or not 1 <= (data[0] & 0x0F) <= 7:
        return False
    if data[1] == 0x7E:
        return True
    return len(data) >= 3 and (data[0] & 0x0F) >= 3 and data[1] == 0x7F and data[2] == 0x3E


class RawCanTransport(Transport):
    """Адаптер, который отдаёт сырые CAN-кадры: ISO-TP делаем сами."""

    def probe(self, tx_ids: List[int], timeout: float = 0.05) -> Dict[int, List[int]]:
        """Кто отвечает на 3E 00 по каждому адресу запроса: {запрос: [ответившие ID]}."""
        found: Dict[int, List[int]] = {}
        frame = bytes([len(PROBE)]) + PROBE
        frame += bytes([self.pad if self.pad is not None else 0x00]) * (8 - len(frame))
        for tx in tx_ids:
            self.send_frame(tx, frame)
            deadline = time.monotonic() + timeout
            while True:
                got = self.recv_frame(max(0.0, deadline - time.monotonic()))
                if got is None:
                    if time.monotonic() >= deadline:
                        break
                    continue
                can_id, data = got
                if can_id != tx and probe_reply(data):
                    found.setdefault(tx, [])
                    if can_id not in found[tx]:
                        found[tx].append(can_id)
        return found

    def __init__(self) -> None:
        super().__init__()
        self._links: Dict[Tuple[int, int], IsoTpLink] = {}
        self._tx_for_rx: Dict[int, int] = {}

    def send_frame(self, can_id: int, data: bytes) -> None:
        raise NotImplementedError

    def recv_frame(self, timeout: float) -> Optional[Frame]:
        raise NotImplementedError

    def _link(self, tx_id: int, rx_id: int) -> IsoTpLink:
        ext = self.ext_for(tx_id, rx_id)
        key = (tx_id, rx_id, ext, self.pad)
        if key not in self._links:
            self._links[key] = IsoTpLink(self.send_frame, self.recv_frame,
                                         tx_id, rx_id, pad=self.pad, tx_ext=ext,
                                         rx_ext=None if ext is None else tx_id & 0xFF)
        return self._links[key]

    def send_raw(self, frames: List[Tuple[int, bytes]], period: float,
                 listen_after: float) -> List[Tuple[float, int, bytes]]:
        got: List[Tuple[float, int, bytes]] = []
        start = time.monotonic()
        for i, (can_id, data) in enumerate(frames):
            self.send_frame(can_id, data)
            end = time.monotonic() + (period if i < len(frames) - 1 else listen_after)
            while True:
                left = end - time.monotonic()
                frame = self.recv_frame(max(0.0, min(left, 0.05)))
                if frame is not None:
                    got.append((time.monotonic() - start, frame[0], frame[1]))
                elif left <= 0:
                    break
        return got

    def probe_ext(self, tester_tx: int, targets: List[int],
                  timeout: float = 0.05) -> Dict[int, List[int]]:
        found: Dict[int, List[int]] = {}
        me = tester_tx & 0xFF
        for target in targets:
            frame = bytes([target, len(PROBE)]) + PROBE
            frame += bytes([self.pad if self.pad is not None else 0x00]) * (8 - len(frame))
            self.send_frame(tester_tx, frame)
            deadline = time.monotonic() + timeout
            while True:
                got = self.recv_frame(max(0.0, deadline - time.monotonic()))
                if got is None:
                    if time.monotonic() >= deadline:
                        break
                    continue
                can_id, data = got
                if can_id != tester_tx and len(data) > 2 and data[0] == me and probe_reply(data[1:]):
                    found.setdefault(target, [])
                    if can_id not in found[target]:
                        found[target].append(can_id)
        return found

    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        self._tx_for_rx[rx_id] = tx_id
        try:
            self._link(tx_id, rx_id).send_message(payload)
        except IsoTpError as exc:
            raise TransportError(str(exc)) from None

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        tx_id = self._tx_for_rx.get(rx_id)
        if tx_id is None:
            return None
        try:
            return self._link(tx_id, rx_id).recv_message(timeout)
        except IsoTpError as exc:
            raise TransportError(str(exc)) from None

    @staticmethod
    def _flow_control_id(resp_id: int) -> int:
        """Куда слать flow control на длинный ответ при общем OBD-запросе."""
        if resp_id > 0x7FF:                       # 29 бит: 18DAF1xx -> 18DAxxF1
            return (resp_id & 0xFFFF0000) | ((resp_id & 0xFF) << 8) | ((resp_id >> 8) & 0xFF)
        return resp_id - 8                        # 11 бит: 7E8 -> 7E0

    def request_functional(self, tx_id: int, payload: bytes,
                           timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        frames = build_frames(payload, self.pad)
        if len(frames) != 1:
            raise TransportError("общий запрос должен помещаться в один кадр")
        record = {"t": time.time(), "kind": "functional", "tx": f"{tx_id:X}",
                  "req": payload.hex().upper()}
        out: List[Tuple[int, bytes]] = []
        try:
            self.send_frame(tx_id, frames[0])
            reasm = Reassembler()
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                frame = self.recv_frame(max(left, 0.0))
                if frame is None:
                    break
                can_id, data = frame
                if data and data[0] >> 4 == 0x1:
                    self.send_frame(self._flow_control_id(can_id), _fc_frame(self.pad))
                msg = reasm.feed(time.time(), can_id, data)
                if msg is not None:
                    out.append((can_id, msg.payload))
                if left <= 0:
                    break
            record["resp"] = [f"{cid:X}:{p.hex().upper()}" for cid, p in out]
            return out
        except TransportError as exc:
            record["error"] = str(exc)
            raise
        finally:
            self._log(record)

    def capture(self, stop: threading.Event, on_frame: FrameSink) -> None:
        start = time.monotonic()
        while not stop.is_set():
            frame = self.recv_frame(0.1)
            if frame is not None:
                on_frame(time.monotonic() - start, frame[0], frame[1])


def _fc_frame(pad: Optional[int]) -> bytes:
    body = b"\x30\x00\x00"
    if pad is None:
        return body
    return body + bytes([pad]) * 5
