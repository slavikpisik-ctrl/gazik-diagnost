"""Адаптер ELM327 (USB / Bluetooth через COM-порт; Bluetooth LE - через ble.py).

Что умеет в этой версии:
  * общий OBD-II на любом протоколе, который найдёт сам ELM (CAN, K-line, J1850);
  * UDS-запросы конкретным блокам по CAN (11-битные адреса), запрос до 7 байт.
Чего не умеет: длинные запросы, запись шины, VW TP2.0. Для этого нужен J2534.

Дешёвые клоны часто не умеют управлять flow control (команды AT FC ...).
Тогда длинные ответы от блоков с "нестандартными" адресами (как у VAG) не
дойдут - транспорт скажет об этом прямо.
"""
from __future__ import annotations

import math
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Tuple

from ..isotp import Reassembler
from .base import PROBE, NoResponse, Transport, TransportError, probe_reply

ELM_ERRORS = {
    "UNABLE TO CONNECT": "машина не отвечает (зажигание включено? адаптер в разъёме?)",
    "CAN ERROR": "ошибка CAN-шины (нет связи с машиной или не та скорость)",
    "BUS ERROR": "ошибка шины",
    "BUS BUSY": "шина занята",
    "FB ERROR": "ошибка линии связи адаптера",
    "DATA ERROR": "искажённые данные от машины",
    "BUFFER FULL": "переполнение буфера адаптера",
    "RX ERROR": "ошибка приёма",
    "LV RESET": "адаптер перезагрузился из-за просадки питания",
    "ACT ALERT": "адаптер засыпает из-за бездействия",
    "STOPPED": "обмен прерван",
    "ERR": "внутренняя ошибка адаптера",
}
BAUDRATES = (38400, 115200, 9600, 57600, 230400)


def _pyserial_factory(port: str, baudrate: int):
    try:
        import serial  # type: ignore
    except ImportError:
        raise TransportError(
            "не установлен пакет pyserial: запусти установку заново (setup)") from None
    try:
        return serial.Serial(port=port, baudrate=baudrate, timeout=0.05, write_timeout=2)
    except Exception as exc:  # serial.SerialException и т.п.
        raise TransportError(f"не открыть порт {port}: {exc}") from None


def list_serial_ports() -> List[dict]:
    """COM-порты компьютера (кандидаты на ELM327)."""
    try:
        from serial.tools import list_ports  # type: ignore
    except ImportError:
        return []
    return [{"port": p.device, "description": p.description or ""}
            for p in list_ports.comports()]


class Elm327Transport(Transport):
    kind = "elm327"
    supports_capture = False
    supports_long_requests = False

    def __init__(self, port: str, baudrate: int = 0,
                 serial_factory: Optional[Callable[[str, int], object]] = None,
                 protocol: str = "auto") -> None:
        super().__init__()
        self.port = port
        self.baudrate = baudrate
        self.protocol_wish = protocol
        self._factory = serial_factory or _pyserial_factory
        self._ser = None
        self.version = ""
        self.protocol_num = 0
        self.protocol_name = ""
        self.fc_supported = True
        self._pair: Optional[Tuple[int, int, Optional[int]]] = None
        self._functional = False
        self._cea: Optional[int] = None            # включена ли расширенная адресация (ATCEA)
        self._st = -1
        self._orig_11bit = True
        self._queue: Deque[Tuple[int, bytes]] = deque()

    # -- низкоуровневый обмен с адаптером -------------------------------------
    def _write(self, text: str) -> None:
        assert self._ser is not None
        if hasattr(self._ser, "reset_input_buffer"):
            self._ser.reset_input_buffer()
        self._ser.write((text + "\r").encode("ascii"))

    def _read_until_prompt(self, timeout: float) -> Optional[str]:
        assert self._ser is not None
        deadline = time.monotonic() + timeout
        buf = bytearray()
        while time.monotonic() < deadline:
            chunk = self._ser.read(256)
            if chunk:
                buf.extend(chunk)
                if b">" in buf:
                    return buf.split(b">")[0].decode("ascii", "ignore")
        return None

    def _cmd(self, text: str, timeout: float = 1.5) -> List[str]:
        """Отправить команду, вернуть строки ответа (без эха и пустых)."""
        if self._ser is None:
            raise TransportError("адаптер ELM327 не подключён")
        self._write(text)
        raw = self._read_until_prompt(timeout)
        if raw is None:
            raise TransportError(f"ELM327 не ответил на '{text}' за {timeout:.1f} с")
        lines = [ln.strip() for ln in raw.replace("\n", "\r").split("\r")]
        return [ln for ln in lines if ln and ln.upper() != text.upper()]

    def _at(self, text: str, timeout: float = 1.5) -> str:
        lines = self._cmd(text, timeout)
        answer = lines[-1] if lines else ""
        if answer == "?":
            raise TransportError(f"адаптер не знает команду {text}")
        return answer

    # -- открытие ----------------------------------------------------------------
    def open(self) -> None:
        last_error = "порт не открылся"
        for baud in ([self.baudrate] if self.baudrate else BAUDRATES):
            try:
                self._ser = self._factory(self.port, baud)
            except Exception as exc:               # занят, не существует, драйвер BT отвалился
                last_error = str(exc)
                break                              # скорость тут ни при чём
            try:
                self._write("ATI")
                if self._read_until_prompt(1.5) is not None:
                    self.baudrate = baud
                    self.port = getattr(self._ser, "label", None) or self.port   # BLE: адрес и имя
                    break
            except Exception as exc:
                last_error = str(exc)
            self._close_port()
            last_error = "на порту нет ответа ELM327"
        if self._ser is None:
            raise TransportError(f"ELM327 на {self.port}: {last_error}")
        try:
            self._cmd("ATZ", timeout=4.0)
            self._at("ATE0")
            self._at("ATL0")
            self._at("ATS1")
            self._at("ATH1")
            self._at("ATAT0")
            self.version = self._at("ATI")
            self._select_protocol()
        except TransportError:
            self._close_port()
            raise

    def reinit(self) -> None:
        """После провала питания (просадка на пуске) ELM327 сбрасывается в заводские настройки:
        вернуть наши, не переоткрывая порт."""
        self._pair = None
        self._functional = False
        self._cea = None
        self._st = -1
        self._cmd("ATZ", timeout=4.0)
        for cmd in ("ATE0", "ATL0", "ATS1", "ATH1", "ATAT0"):
            self._at(cmd)
        self._select_protocol()

    def _select_protocol(self) -> None:
        wish = self.protocol_wish.lower()
        fixed = {"can500": "6", "can500x": "7", "can250": "8", "can250x": "9"}
        if wish in fixed:
            self._at("ATSP" + fixed[wish])
        else:
            self._at("ATSP0")
        # Первый запрос заставляет ELM найти протокол; на K-line это до 10 секунд.
        # При жёстко заданном CAN молчание на OBD не ошибка (электромобили).
        lines = self._cmd("0100", timeout=15.0)
        self._raise_on_error(lines, allow_no_data=wish in fixed)
        number = self._at("ATDPN").upper().lstrip("A")
        try:
            self.protocol_num = int(number[:1], 16)
        except ValueError:
            raise TransportError(f"ELM327 не назвал протокол: '{number}'") from None
        try:
            self.protocol_name = self._at("ATDP")
        except TransportError:
            self.protocol_name = f"протокол {self.protocol_num}"
        self.is_can = self.protocol_num in (6, 7, 8, 9, 0xB, 0xC)
        self._orig_11bit = self.protocol_num in (6, 8)   # машина отвечала по OBD на 11 битах
        if not self.is_can:
            self._at("ATH0")                      # на K-line/J1850 заголовки только мешают
        self._functional = False
        self._pair = None

    def _close_port(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
        self._ser = None

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._cmd("ATPC", timeout=1.0)     # закрыть протокол
            except TransportError:
                pass
        self._close_port()

    def describe(self) -> str:
        fc = "" if self.fc_supported else ", flow control не поддерживается (клон)"
        return (f"ELM327 на {self.port} ({self.version or 'версия неизвестна'}), "
                f"{self.protocol_name}{fc}")

    def voltage(self) -> Optional[float]:
        try:
            answer = self._at("ATRV")
        except TransportError:
            return None
        digits = "".join(ch for ch in answer if ch.isdigit() or ch == ".")
        try:
            return float(digits)
        except ValueError:
            return None

    # -- разбор ответа -------------------------------------------------------------
    @staticmethod
    def _raise_on_error(lines: List[str], allow_no_data: bool = True) -> None:
        for line in lines:
            upper = line.upper()
            if upper == "?":
                raise TransportError("ELM327 не понял запрос")
            if "NO DATA" in upper:
                if not allow_no_data:
                    raise TransportError(
                        "машина не ответила на первый OBD-запрос (зажигание включено?)")
                continue
            for key, text in ELM_ERRORS.items():
                if key in upper:
                    raise TransportError(f"ELM327: {text} [{line}]")

    def _frames(self, lines: List[str]) -> List[Tuple[int, bytes]]:
        """Строки вида '77D 10 14 62 F1 87 ...' -> (CAN ID, данные кадра)."""
        ext = self.protocol_num in (7, 9)
        out: List[Tuple[int, bytes]] = []
        for line in lines:
            tokens = line.replace("<", " ").split()
            try:
                if ext:
                    if len(tokens) < 5 or any(len(t) != 2 for t in tokens):
                        continue
                    can_id = int("".join(tokens[:4]), 16)
                    data = bytes(int(t, 16) for t in tokens[4:])
                else:
                    if len(tokens) < 2 or len(tokens[0]) != 3:
                        continue
                    if any(len(t) != 2 for t in tokens[1:]):
                        continue
                    can_id = int(tokens[0], 16)
                    data = bytes(int(t, 16) for t in tokens[1:])
            except ValueError:
                continue                           # служебная строка (SEARCHING... и т.п.)
            out.append((can_id, data))
        return out

    def _set_timeout(self, seconds: float) -> None:
        value = min(max(math.ceil(seconds * 1000 / 4), 1), 255)
        if value != self._st:
            self._at(f"ATST{value:02X}")
            self._st = value

    def _set_cea(self, ext: Optional[int]) -> None:
        """Расширенная адресация ISO-TP (BMW): ELM327 сам ставит адрес блока первым байтом."""
        if ext == self._cea:
            return
        try:
            self._at("ATCEA" if ext is None else f"ATCEA{ext:02X}")
        except TransportError:
            if ext is None:
                raise
            raise TransportError("этот ELM327 не умеет расширенную адресацию (команда ATCEA, BMW): "
                                 "нужен ELM327 v1.4 и новее или J2534") from None
        self._cea = ext

    def _set_pair(self, tx_id: int, rx_id: int) -> None:
        ext = self.ext_for(tx_id, rx_id)
        if self._pair == (tx_id, rx_id, ext) and not self._functional:
            return
        if tx_id > 0x7FF or rx_id > 0x7FF:
            if ext is not None:
                raise TransportError("расширенная адресация бывает только на 11-битных адресах")
            self._use_29bit(True)
            self._at(f"ATCP{(tx_id >> 24) & 0x1F:02X}")
            self._at(f"ATSH{tx_id & 0xFFFFFF:06X}")
            self._at(f"ATCRA{rx_id:08X}")
            fc_head = f"{tx_id:08X}"
        else:
            self._use_29bit(False)
            self._at(f"ATSH{tx_id:03X}")
            self._at(f"ATCRA{rx_id:03X}")
            fc_head = f"{tx_id:03X}"
        self._set_cea(ext)
        if self.fc_supported:
            try:
                self._at(f"ATFCSH{fc_head}")
                # flow control на длинный ответ: при расширенной адресации - с адресом блока
                self._at("ATFCSD300000" if ext is None else f"ATFCSD{ext:02X}300000")
                self._at("ATFCSM1")
            except TransportError:
                self.fc_supported = False          # клон: длинные ответы могут не дойти
        self._pair = (tx_id, rx_id, ext)
        self._functional = False

    def _use_29bit(self, on: bool) -> None:
        """Переключить ELM327 между 11- и 29-битным CAN той же скорости (Honda и др.)."""
        if not self.is_can:
            raise TransportError("машина не на CAN: блоки через ELM327 недоступны")
        is29 = self.protocol_num in (7, 9)
        if on == is29:
            return
        pair = {6: 7, 7: 6, 8: 9, 9: 8}.get(self.protocol_num)
        if pair is None:
            raise TransportError(f"ELM327: протокол {self.protocol_num} не переключить на 29 бит")
        self._at(f"ATSP{pair:X}")
        self.protocol_num = pair
        self._pair = None
        self._functional = False

    def _set_functional(self, tx_id: int) -> None:
        if self._functional:
            return
        if self.is_can and tx_id <= 0x7FF and self.protocol_num in (7, 9) and self._orig_11bit:
            self._use_29bit(False)
        if self.is_can:
            self._set_cea(None)
            self._at(f"ATSH{tx_id:03X}" if tx_id <= 0x7FF else f"ATSH{tx_id & 0xFFFFFF:06X}")
            self._at("ATAR")
            if self.fc_supported:
                try:
                    self._at("ATFCSM0")
                except TransportError:
                    self.fc_supported = False
        self._functional = True
        self._pair = None

    # -- интерфейс Transport ---------------------------------------------------------
    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        if not self.is_can:
            raise TransportError(
                "машина на K-line/J1850: через ELM327 доступен только общий OBD-II, "
                "для работы с блоками нужен J2534")
        ext = self.ext_for(tx_id, rx_id)
        room = 7 if ext is None else 6
        if len(payload) > room:
            raise TransportError(f"ELM327 не умеет запросы длиннее {room} байт: нужен J2534")
        self._set_pair(tx_id, rx_id)
        self._set_timeout(timeout)
        lines = self._cmd(payload.hex().upper(), timeout=timeout + 2.5)
        self._raise_on_error(lines)
        self._queue.clear()
        reasm = Reassembler()
        got_first_frame = False
        me = tx_id & 0xFF
        for can_id, data in self._frames(lines):
            if can_id != rx_id:
                continue
            if ext is not None:                    # первый байт - адрес тестера (F1)
                if len(data) < 2 or data[0] != me:
                    continue
                data = data[1:]
            if data and data[0] >> 4 == 0x1:
                got_first_frame = True
            msg = reasm.feed(0.0, can_id, data)
            if msg is not None:
                self._queue.append((can_id, msg.payload))
        if got_first_frame and not self._queue:
            hint = ("этот ELM327 не умеет flow control (клон)" if not self.fc_supported
                    else "длинный ответ оборвался")
            raise TransportError(f"{hint}: длинные ответы блока не получить, нужен J2534")

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        while self._queue:
            can_id, payload = self._queue.popleft()
            if can_id == rx_id:
                return payload
        return None

    def probe(self, tx_ids: List[int], timeout: float = 0.05) -> Dict[int, List[int]]:
        """Поиск блоков: шлём 3E 00 на каждый адрес и принимаем ответы с любого 0x7xx."""
        from .base import PROBE, probe_reply
        if not self.is_can:
            raise TransportError("поиск блоков возможен только по CAN")
        found: Dict[int, List[int]] = {}
        self._pair = None
        self._functional = False

        def ask(tx: int) -> None:
            lines = self._cmd(PROBE.hex().upper(), timeout=timeout + 1.5)
            for can_id, data in self._frames(lines):
                if can_id != tx and probe_reply(data):
                    found.setdefault(tx, [])
                    if can_id not in found[tx]:
                        found[tx].append(can_id)

        short = [tx for tx in tx_ids if tx <= 0x7FF]
        wide = [tx for tx in tx_ids if tx > 0x7FF]
        try:
            self._set_cea(None)
            self._set_timeout(timeout)
            if short:
                self._use_29bit(False)
                self._at("ATCF400")
                self._at("ATCM400")                   # слышим 0x400-0x7FF (PSA - 6xx, Jeep - 4xx)
                for tx in short:
                    self._at(f"ATSH{tx:03X}")
                    ask(tx)
            if wide:                                  # 29 бит, нормальная фиксированная адресация
                self._use_29bit(True)
                self._at("ATCF18DAF100")
                self._at("ATCM1FFFFF00")              # слышим 18DAF1xx - ответы тестеру F1
                prio = None
                for tx in wide:
                    if (tx >> 24) & 0x1F != prio:
                        prio = (tx >> 24) & 0x1F
                        self._at(f"ATCP{prio:02X}")
                    self._at(f"ATSH{tx & 0xFFFFFF:06X}")
                    ask(tx)
        finally:
            self._pair = None                          # следующий запрос заново выставит фильтр
            self._functional = False
            for cmd in ("ATCRA", "ATAR"):              # сброс маски и фильтра приёма
                try:
                    self._at(cmd)
                except TransportError:
                    pass
            if wide and self._orig_11bit:
                try:
                    self._use_29bit(False)
                except TransportError:
                    pass
        return found

    def probe_ext(self, tester_tx: int, targets: List[int],
                  timeout: float = 0.05) -> Dict[int, List[int]]:
        """BMW: запрос с адреса тестера (6F1), адрес блока - первым байтом (ATCEA), ответы 6xx."""
        if not self.is_can:
            raise TransportError("машина не на CAN: поиск блоков через ELM327 недоступен")
        found: Dict[int, List[int]] = {}
        self._pair = None
        self._functional = False
        me = tester_tx & 0xFF
        try:
            self._use_29bit(False)
            self._set_timeout(timeout)
            self._at(f"ATSH{tester_tx:03X}")
            self._at("ATCF600")
            self._at("ATCM700")                       # слышим 0x600-0x6FF
            for target in targets:
                self._set_cea(target)
                lines = self._cmd(PROBE.hex().upper(), timeout=timeout + 1.5)
                for can_id, data in self._frames(lines):
                    if can_id != tester_tx and len(data) > 2 and data[0] == me and probe_reply(data[1:]):
                        found.setdefault(target, [])
                        if can_id not in found[target]:
                            found[target].append(can_id)
        finally:
            self._pair = None
            self._functional = False
            for cmd in ("ATCEA", "ATCRA", "ATAR"):
                try:
                    self._at(cmd)
                except TransportError:
                    pass
            self._cea = None
        return found

    # -- сырая шина ------------------------------------------------------------------
    def listen(self, seconds: float, on_frame, ids: Optional[List[int]] = None) -> str:
        """Слушать шину режимом ATMA. ELM327 слышит кадры только своего вида адресов
        (11 или 29 бит - как у найденного протокола) и захлёбывается на плотной шине."""
        if not self.is_can:
            raise TransportError("через ELM327 шину можно слушать только на CAN")
        wanted = set(ids) if ids else None
        self._pair = None
        self._functional = False
        overflow = False
        try:
            self._set_cea(None)
            short = sorted(i for i in (ids or []) if i <= 0x7FF)
            if len(short) == 1:
                self._at(f"ATCRA{short[0]:03X}")
            elif short:                                # общая маска: пропускает все нужные ID
                spread = 0
                for i in short[1:]:
                    spread |= i ^ short[0]
                self._at(f"ATCF{short[0]:03X}")
                self._at(f"ATCM{~spread & 0x7FF:03X}")
            else:
                self._at("ATCRA")                      # без фильтра - слышим всё
            self._write("ATMA")
            start = time.monotonic()
            buf = b""
            while time.monotonic() - start < seconds:
                chunk = self._ser.read(256)
                if not chunk:
                    time.sleep(0.005)
                    continue
                buf += chunk
                parts = buf.replace(b"\n", b"\r").split(b"\r")
                buf = parts.pop()
                for raw in parts:
                    line = raw.decode("ascii", "ignore").strip()
                    if not line:
                        continue
                    if "BUFFER FULL" in line.upper():
                        overflow = True
                        continue
                    for can_id, data in self._frames([line]):
                        if wanted is None or can_id in wanted:
                            on_frame(time.monotonic() - start, can_id, data)
            self._ser.write(b"\r")                    # любой символ останавливает ATMA
            self._read_until_prompt(2.0)
        finally:
            self._pair = None
            for cmd in ("ATCRA", "ATAR"):
                try:
                    self._at(cmd)
                except TransportError:
                    pass
        if overflow:
            return ("ELM327 не успевал за шиной (BUFFER FULL): часть кадров потеряна - "
                    "сузь ids или возьми J2534")
        return ""

    def send_raw(self, frames: List[Tuple[int, bytes]], period: float,
                 listen_after: float) -> List[Tuple[float, int, bytes]]:
        """Кадр как есть (ATCAF0 - без служебного байта ISO-TP) и всё, что пришло в ответ."""
        if not self.is_can:
            raise TransportError("через ELM327 сырые кадры можно слать только на CAN")
        got: List[Tuple[float, int, bytes]] = []
        self._pair = None
        self._functional = False
        wide_used = False
        start = time.monotonic()
        try:
            self._set_cea(None)
            self._at("ATCAF0")
            self._at("ATCRA")
            self._at("ATCF000")
            self._at("ATCM000")                         # слышим любые ID
            self._set_timeout(max(0.05, min(listen_after, 1.0)))
            head = None
            for i, (can_id, data) in enumerate(frames):
                if can_id != head:
                    if can_id > 0x7FF:
                        self._use_29bit(True)
                        wide_used = True
                        self._at(f"ATCP{(can_id >> 24) & 0x1F:02X}")
                        self._at(f"ATSH{can_id & 0xFFFFFF:06X}")
                    else:
                        self._use_29bit(False)
                        self._at(f"ATSH{can_id:03X}")
                    head = can_id
                lines = self._cmd(data.hex().upper(), timeout=listen_after + 2.5)
                for cid, d in self._frames(lines):
                    got.append((time.monotonic() - start, cid, d))
                if i < len(frames) - 1:
                    time.sleep(period)
        finally:
            self._pair = None
            for cmd in ("ATCAF1", "ATCRA", "ATAR"):
                try:
                    self._at(cmd)
                except TransportError:
                    pass
            if wide_used and self._orig_11bit:
                try:
                    self._use_29bit(False)
                except TransportError:
                    pass
        return got

    def request_functional(self, tx_id: int, payload: bytes,
                           timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        record = {"t": time.time(), "kind": "functional", "tx": f"{tx_id:X}",
                  "req": payload.hex().upper()}
        try:
            self._set_functional(tx_id)
            self._set_timeout(timeout)
            lines = self._cmd(payload.hex().upper(), timeout=timeout + 6.0)
            self._raise_on_error(lines)
            out: List[Tuple[int, bytes]] = []
            if self.is_can:
                reasm = Reassembler()
                for can_id, data in self._frames(lines):
                    msg = reasm.feed(0.0, can_id, data)
                    if msg is not None:
                        out.append((can_id, msg.payload))
            else:
                for line in lines:                 # без заголовков: строка = одно сообщение
                    tokens = line.split()
                    try:
                        data = bytes(int(t, 16) for t in tokens if len(t) == 2)
                    except ValueError:
                        continue
                    if data and len(data) == len(tokens):
                        out.append((0, data))
            record["resp"] = [f"{cid:X}:{p.hex().upper()}" for cid, p in out]
            return out
        except TransportError as exc:
            record["error"] = str(exc)
            raise
        finally:
            self._log(record)
