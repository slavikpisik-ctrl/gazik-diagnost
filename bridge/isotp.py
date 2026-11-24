"""ISO 15765-2 (ISO-TP) для классического CAN.

Здесь три вещи:
  * build_frames  - разрезать сообщение на CAN-кадры;
  * IsoTpLink     - активный обмен (отправка/приём с flow control) поверх
                    "сырого" CAN: используется эмулятором и адаптерами,
                    которые сами ISO-TP не умеют;
  * Reassembler   - пассивная сборка сообщений из записанного потока кадров
                    (для разбора того, что делал чужой сканер).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

PAD_DEFAULT = 0x55          # чем добиваем кадр до 8 байт (так делают тестеры VAG)
MAX_LEN = 4095              # предел классического ISO-TP (12-битная длина)

Frame = Tuple[int, bytes]   # (CAN ID, данные)


class IsoTpError(Exception):
    """Ошибка транспортного уровня ISO-TP."""


def _pad(data: bytes, pad: Optional[int]) -> bytes:
    if pad is None or len(data) >= 8:
        return data
    return data + bytes([pad]) * (8 - len(data))


def build_frames(payload: bytes, pad: Optional[int] = PAD_DEFAULT,
                 ext: Optional[int] = None) -> List[bytes]:
    """Разрезать сообщение на кадры: один SF или FF + CF...

    ext - расширенная адресация ISO-TP (BMW): первый байт каждого кадра - адрес получателя,
    на данные остаётся на байт меньше.
    """
    n = len(payload)
    if n == 0:
        raise IsoTpError("пустое сообщение")
    if n > MAX_LEN:
        raise IsoTpError(f"сообщение {n} байт длиннее предела ISO-TP ({MAX_LEN})")
    head = b"" if ext is None else bytes([ext])
    room = 8 - len(head)                    # байт в кадре вместе с PCI
    if n <= room - 1:
        return [_pad(head + bytes([n]) + payload, pad)]
    first = room - 2
    frames = [head + bytes([0x10 | (n >> 8), n & 0xFF]) + payload[:first]]
    pos, sn = first, 1
    while pos < n:
        frames.append(_pad(head + bytes([0x20 | sn]) + payload[pos:pos + room - 1], pad))
        pos += room - 1
        sn = (sn + 1) & 0x0F
    return frames


def stmin_to_seconds(stmin: int) -> float:
    """Перевести байт STmin из flow control в секунды."""
    if stmin <= 0x7F:
        return stmin / 1000.0
    if 0xF1 <= stmin <= 0xF9:
        return (stmin - 0xF0) / 10000.0
    return 0.127  # зарезервированные значения: берём максимум, как требует стандарт


class IsoTpLink:
    """Активный ISO-TP обмен между тестером (мы) и одним блоком."""

    def __init__(
        self,
        send_frame: Callable[[int, bytes], None],
        recv_frame: Callable[[float], Optional[Frame]],
        tx_id: int,
        rx_id: int,
        pad: Optional[int] = PAD_DEFAULT,
        fc_timeout: float = 1.0,
        cf_timeout: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        tx_ext: Optional[int] = None,
        rx_ext: Optional[int] = None,
    ) -> None:
        self._send = send_frame
        self._recv = recv_frame
        self.tx_id = tx_id
        self.rx_id = rx_id
        self.pad = pad
        # расширенная адресация (BMW): свой адрес-байт в начале кадра в каждую сторону
        self.tx_ext = tx_ext
        self.rx_ext = rx_ext
        self.fc_timeout = fc_timeout
        self.cf_timeout = cf_timeout
        self._sleep = sleep

    # -- приём одного кадра только от нашего блока ---------------------------
    def _recv_own(self, timeout: float) -> Optional[bytes]:
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            frame = self._recv(max(left, 0.0))
            if frame is None:
                return None
            can_id, data = frame
            if can_id == self.rx_id and data:
                if self.rx_ext is None:
                    return data
                if len(data) > 1 and data[0] == self.rx_ext:
                    return data[1:]
            if left <= 0:
                return None

    # -- отправка -------------------------------------------------------------
    def send_message(self, payload: bytes) -> None:
        frames = build_frames(payload, self.pad, self.tx_ext)
        self._send(self.tx_id, frames[0])
        if len(frames) == 1:
            return
        idx = 1
        while idx < len(frames):
            fc = self._wait_flow_control()
            block, gap = fc
            sent_in_block = 0
            while idx < len(frames):
                if gap:
                    self._sleep(gap)
                self._send(self.tx_id, frames[idx])
                idx += 1
                sent_in_block += 1
                if block and sent_in_block >= block:
                    break  # ждём следующий flow control

    def _wait_flow_control(self) -> Tuple[int, float]:
        waits = 0
        while True:
            data = self._recv_own(self.fc_timeout)
            if data is None:
                raise IsoTpError("блок не прислал flow control на длинный запрос")
            if data[0] >> 4 != 0x3:
                continue  # не FC - пропускаем
            status = data[0] & 0x0F
            if status == 0:
                block = data[1] if len(data) > 1 else 0
                stmin = data[2] if len(data) > 2 else 0
                return block, stmin_to_seconds(stmin)
            if status == 1:
                waits += 1
                if waits > 20:
                    raise IsoTpError("блок слишком долго просит подождать (FC wait)")
                continue
            raise IsoTpError("блок отказался принять длинный запрос (FC overflow)")

    # -- приём ----------------------------------------------------------------
    def recv_message(self, timeout: float) -> Optional[bytes]:
        """Принять одно полное сообщение или вернуть None по таймауту."""
        deadline = time.monotonic() + timeout
        while True:
            data = self._recv_own(max(deadline - time.monotonic(), 0.0))
            if data is None:
                return None
            kind = data[0] >> 4
            if kind == 0x0:                      # single frame
                length = data[0] & 0x0F
                if length == 0 or length > len(data) - 1:
                    continue                     # мусор или CAN FD - пропускаем
                return bytes(data[1:1 + length])
            if kind == 0x1:                      # first frame
                if len(data) < 3:
                    continue
                total = ((data[0] & 0x0F) << 8) | data[1]
                if total < (8 if self.rx_ext is None else 7):   # с адрес-байтом в SF влезает 6
                    continue
                buf = bytearray(data[2:8])
                head = b"" if self.tx_ext is None else bytes([self.tx_ext])
                self._send(self.tx_id, _pad(head + b"\x30\x00\x00", self.pad))
                expect = 1
                while len(buf) < total:
                    cf = self._recv_own(self.cf_timeout)
                    if cf is None:
                        raise IsoTpError(
                            f"обрыв длинного ответа: получено {len(buf)} из {total} байт")
                    if cf[0] >> 4 != 0x2:
                        continue
                    if (cf[0] & 0x0F) != expect:
                        raise IsoTpError("сбой нумерации кадров в длинном ответе")
                    buf.extend(cf[1:8])
                    expect = (expect + 1) & 0x0F
                return bytes(buf[:total])
            # CF/FC без начала сообщения - игнорируем


@dataclass
class Message:
    """Полное сообщение, собранное из записи шины."""
    ts: float
    can_id: int
    payload: bytes
    complete: bool = True


class Reassembler:
    """Пассивная сборка ISO-TP сообщений из потока кадров (по каждому CAN ID)."""

    def __init__(self) -> None:
        self._state: Dict[int, dict] = {}

    def feed(self, ts: float, can_id: int, data: bytes) -> Optional[Message]:
        if not data:
            return None
        kind = data[0] >> 4
        if kind == 0x0:
            length = data[0] & 0x0F
            self._state.pop(can_id, None)
            if length == 0 or length > len(data) - 1:
                return None
            return Message(ts, can_id, bytes(data[1:1 + length]))
        if kind == 0x1:
            if len(data) < 3:
                return None
            total = ((data[0] & 0x0F) << 8) | data[1]
            if total < 7:                       # 7 - бывает при расширенной адресации (BMW)
                return None
            self._state[can_id] = {
                "ts": ts, "total": total, "buf": bytearray(data[2:8]), "expect": 1}
            return None
        if kind == 0x2:
            st = self._state.get(can_id)
            if st is None:
                return None
            if (data[0] & 0x0F) != st["expect"]:
                self._state.pop(can_id, None)   # потеряли кадр - сообщение бракуем
                return None
            st["buf"].extend(data[1:8])
            st["expect"] = (st["expect"] + 1) & 0x0F
            if len(st["buf"]) >= st["total"]:
                self._state.pop(can_id, None)
                return Message(st["ts"], can_id, bytes(st["buf"][:st["total"]]))
            return None
        return None  # 0x3 flow control и прочее

    def pending(self) -> List[Message]:
        """Недособранные сообщения (обрыв записи)."""
        return [Message(st["ts"], cid, bytes(st["buf"]), complete=False)
                for cid, st in self._state.items()]
