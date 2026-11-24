"""Эмуляторы железа для тестов: микросхема ELM327 и DLL J2534.

Оба стоят поверх SimCar, поэтому тесты гоняют настоящий код транспортов
от команды до разбора ответа - без адаптера и без машины.
"""
from __future__ import annotations

import struct
import threading
import time
from collections import deque
from typing import Deque, Dict, List, Optional, Tuple

from bridge.isotp import IsoTpLink, Reassembler, build_frames
from bridge.transports.j2534 import (CAN, CAN_ID_BOTH, ERR_INVALID_FLAGS, ISO15765,
                                     ISO15765_ADDR_TYPE, RX_START_OF_MESSAGE, RX_TX_INDICATION,
                                     J2534Error, PtMsg)
from bridge.transports.sim import SimCar


# =============================== ELM327 ==========================================
class FakeElm:
    """Ведёт себя как ELM327 на COM-порту (write/read), внутри - SimCar."""

    def __init__(self, car: SimCar, fc_supported: bool = True, protocol: int = 6,
                 version: str = "ELM327 v1.5", supports_cea: bool = True) -> None:
        self.car = car
        self.fc_supported = fc_supported
        self.supports_cea = supports_cea
        self.protocol = protocol            # 6 = CAN 11/500, 3 = ISO 9141-2 (K-line)
        self.version = version
        self.commands: List[str] = []
        self.closed = False
        self._out = bytearray()
        self._reset()

    def _reset(self) -> None:
        self.echo, self.headers, self.spaces = True, False, True
        self.sh, self.cra, self.fcsh, self.fcsm = 0x7DF, None, None, 0
        self.cf, self.cm = None, None
        self.cea: Optional[int] = None          # ATCEA: расширенная адресация (BMW)
        self.fcsd: Optional[bytes] = None
        self.caf = True                          # ATCAF0: кадр как есть, без байта ISO-TP
        self.monitoring = False                  # идёт ATMA
        self.atma_window = 2.0                   # сколько секунд шины выдаёт ATMA в эмуляторе
        self.auto = True
        self.searched = False

    # -- интерфейс pyserial ----------------------------------------------------
    def write(self, data: bytes) -> int:
        text = data.decode("ascii").strip("\r")
        if self.monitoring:                           # любой символ останавливает ATMA
            self.monitoring = False
            self._out.extend(b"STOPPED\r\r>")
            return len(data)
        self.commands.append(text)
        if text.upper().replace(" ", "") == "ATMA":   # слушать шину: строки идут без приглашения '>'
            self.monitoring = True
            lines = []
            t0 = self.car.clock
            for _, can_id, frame in self.car.broadcast(t0, t0 + self.atma_window):
                if self._monitored(can_id):
                    lines.append(self._line(can_id, frame))
            self.car.clock = t0 + self.atma_window
            self._out.extend(("\r".join(lines) + "\r").encode("ascii"))
            return len(data)
        answer = self._handle(text.upper().replace(" ", ""))
        echo = text + "\r" if self.echo_was else ""
        self._out.extend((echo + answer + "\r\r>").encode("ascii"))
        return len(data)

    def read(self, size: int = 1) -> bytes:
        chunk = bytes(self._out[:size])
        del self._out[:size]
        return chunk

    def reset_input_buffer(self) -> None:
        self._out.clear()

    def close(self) -> None:
        self.closed = True

    # -- команды -----------------------------------------------------------------
    def _handle(self, cmd: str) -> str:
        self.echo_was = self.echo
        if cmd == "ATZ":
            self._reset()
            self.echo_was = True
            return "\r" + self.version
        if cmd == "ATI":
            return self.version
        if cmd in ("ATE0", "ATE1"):
            self.echo = cmd.endswith("1")
            return "OK"
        if cmd in ("ATH0", "ATH1"):
            self.headers = cmd.endswith("1")
            return "OK"
        if cmd in ("ATS0", "ATS1"):
            self.spaces = cmd.endswith("1")
            return "OK"
        if cmd.startswith(("ATL", "ATAT", "ATST", "ATPC")):
            return "OK"
        if cmd.startswith("ATSP"):
            self.auto = cmd[4:] in ("0", "00")
            if cmd[4:] in ("6", "7", "8", "9"):
                self.protocol = int(cmd[4:])
            return "OK"
        if cmd.startswith("ATCP"):
            self.cp = int(cmd[4:], 16)
            return "OK"
        if cmd == "ATDPN":
            return ("A" if self.auto else "") + f"{self.protocol:X}"
        if cmd == "ATDP":
            name = "ISO 15765-4 (CAN 11/500)" if self.protocol == 6 else "ISO 9141-2"
            return ("AUTO, " if self.auto else "") + name
        if cmd == "ATRV":
            volts = getattr(self.car, "volts", None)
            return f"{volts():.1f}V" if volts else "12.3V"
        if cmd.startswith("ATSH"):
            self.sh = int(cmd[4:], 16)
            if len(cmd[4:]) == 6:                      # 29 бит: приоритет задаёт ATCP
                self.sh |= getattr(self, "cp", 0x18) << 24
            return "OK"
        if cmd.startswith("ATCRA"):
            self.cra = int(cmd[5:], 16) if cmd[5:] else None
            self.cf = self.cm = None
            return "OK"
        if cmd.startswith("ATCF"):
            self.cf = int(cmd[4:], 16)
            return "OK"
        if cmd.startswith("ATCM"):
            self.cm = int(cmd[4:], 16)
            return "OK"
        if cmd == "ATAR":
            self.cra = None
            return "OK"
        if cmd in ("ATCAF0", "ATCAF1"):
            self.caf = cmd.endswith("1")
            return "OK"
        if cmd.startswith("ATCEA"):
            if not self.supports_cea:
                return "?"
            self.cea = int(cmd[5:], 16) if cmd[5:] else None
            return "OK"
        if cmd.startswith("ATFC"):
            if not self.fc_supported:
                return "?"
            if cmd.startswith("ATFCSH"):
                self.fcsh = int(cmd[6:], 16)
            elif cmd.startswith("ATFCSD"):
                self.fcsd = bytes.fromhex(cmd[6:])
            elif cmd.startswith("ATFCSM"):
                self.fcsm = int(cmd[6:])
            return "OK"
        if cmd.startswith("AT"):
            return "?"
        try:
            payload = bytes.fromhex(cmd)
        except ValueError:
            return "?"
        prefix = ""
        if self.auto and not self.searched:
            self.searched = True
            prefix = "SEARCHING...\r"
        body = self._can(payload) if self.protocol in (6, 7, 8, 9) else self._kline(payload)
        return prefix + body

    def _wanted(self, can_id: int) -> bool:
        if self.cm is not None and self.cf is not None:
            return (can_id & self.cm) == (self.cf & self.cm)
        return can_id == self.cra if self.cra is not None else 0x7E8 <= can_id <= 0x7EF

    def _monitored(self, can_id: int) -> bool:
        """ATMA слушает всё, если фильтр приёма не задан (в отличие от ответов на запрос)."""
        if self.cm is not None and self.cf is not None:
            return (can_id & self.cm) == (self.cf & self.cm)
        return can_id == self.cra if self.cra is not None else True

    def _line(self, can_id: int, data: bytes) -> str:
        sep = " " if self.spaces else ""
        if self.protocol in (7, 9):
            idtxt = sep.join(f"{b:02X}" for b in can_id.to_bytes(4, "big"))
        else:
            idtxt = f"{can_id:03X}"
        return f"{idtxt}{sep}" + sep.join(f"{b:02X}" for b in data)

    def _can(self, payload: bytes) -> str:
        head = b"" if self.cea is None else bytes([self.cea])
        if not self.caf:                              # ATCAF0: кадр уходит как есть
            if not 1 <= len(payload) <= 8:
                return "?"
            self.car.tester_frame(self.sh, payload)
        else:
            if len(payload) > 7 - len(head):
                return "?"
            frame = head + bytes([len(payload)]) + payload
            self.car.tester_frame(self.sh, frame + b"\x00" * (8 - len(frame)))
        lines = []
        while True:
            frame = self.car.pop_frame()
            if frame is None:
                break
            can_id, data = frame
            if not self._wanted(can_id):
                continue
            pci = data[len(head)] if len(data) > len(head) else 0
            if self.caf and pci >> 4 == 0x1:
                target = self.fcsh if (self.fcsm == 1 and self.fcsh is not None) else can_id - 8
                if self.protocol in (7, 9) and not (self.fcsm == 1 and self.fcsh is not None):
                    target = (can_id & 0xFFFF0000) | ((can_id & 0xFF) << 8) | 0xF1
                if self.fcsm == 1 and self.fcsd is not None:
                    fc = self.fcsd
                else:
                    fc = head + b"\x30\x00\x00"
                self.car.tester_frame(target, fc + b"\x00" * (8 - len(fc)))
            lines.append(self._line(can_id, data))
        return "\r".join(lines) if lines else "NO DATA"

    def _kline(self, payload: bytes) -> str:
        """K-line: заголовков нет, каждая строка - отдельное сообщение блока."""
        ecu = next(e for e in self.car.ecus if e.obd and e.vin)
        answers = ecu.handle(payload, functional=True)
        lines: List[bytes] = []
        for a in answers:
            if a[:2] == b"\x49\x02":                         # VIN идёт пятью сообщениями
                vin = b"\x00\x00\x00" + a[3:]
                lines += [bytes([0x49, 0x02, i + 1]) + vin[i * 4:i * 4 + 4] for i in range(5)]
            elif a[0] in (0x43, 0x47, 0x4A):                 # без счётчика, по 3 кода
                codes = a[2:] + b"\x00" * 6
                lines.append(bytes([a[0]]) + codes[:6])
            else:
                lines.append(a)
        if not lines:
            return "NO DATA"
        return "\r".join(" ".join(f"{b:02X}" for b in ln) for ln in lines)


# =============================== J2534 ===========================================
class FakeJ2534Api:
    """Те же методы, что у J2534Api, но вместо DLL - SimCar."""

    def __init__(self, car: SimCar, reject_can_id_both: bool = False) -> None:
        self.car = car
        self.reject_can_id_both = reject_can_id_both
        self.channels: Dict[int, dict] = {}
        self.stopped_filters: List[int] = []
        self.capture_frames: List[Tuple[int, int, bytes]] = []   # (мкс, id, данные)
        self.capture_done = threading.Event()
        self.closed = False
        self._next = 1

    def _id(self) -> int:
        self._next += 1
        return self._next

    def open(self) -> int:
        return 1

    def close(self, device: int) -> None:
        self.closed = True

    def read_version(self, device: int) -> Tuple[str, str, str]:
        return "FW 1.0", "DLL 1.0", "04.04"

    def read_vbatt(self, device: int) -> int:
        return 12350

    def connect(self, device: int, protocol: int, flags: int, baud: int) -> int:
        if protocol == CAN and flags & CAN_ID_BOTH and self.reject_can_id_both:
            raise J2534Error(ERR_INVALID_FLAGS, "подключение к шине")
        chan = self._id()
        self.channels[chan] = {"protocol": protocol, "filters": {}, "rx": deque(),
                               "script": deque(self.capture_frames)}
        return chan

    def disconnect(self, channel: int) -> None:
        self.channels.pop(channel, None)

    def clear_rx(self, channel: int) -> None:
        self.channels[channel]["rx"].clear()

    def start_filter(self, channel: int, ftype: int, mask: PtMsg, pattern: PtMsg,
                     flow: Optional[PtMsg]) -> int:
        fid = self._id()
        self.channels[channel]["filters"][fid] = (ftype, mask, pattern, flow)
        return fid

    def stop_filter(self, channel: int, filter_id: int) -> None:
        self.channels[channel]["filters"].pop(filter_id, None)
        self.stopped_filters.append(filter_id)

    def write_msgs(self, channel: int, msgs: List[PtMsg], timeout_ms: int) -> None:
        ch = self.channels[channel]
        if ch["protocol"] == CAN:                     # сырой CAN: кадр как есть, ответы - в очередь
            for msg in msgs:
                self.car.tester_frame(struct.unpack(">I", msg.data[:4])[0], msg.data[4:])
                while True:
                    frame = self.car.pop_frame()
                    if frame is None:
                        break
                    ch["rx"].append(PtMsg(CAN, struct.pack(">I", frame[0]) + frame[1]))
            return
        assert ch["protocol"] == ISO15765
        # фильтры flow control: ID ответа -> (ID запроса, адрес-байт в ответах, адрес-байт в FC)
        pairs: Dict[int, Tuple[int, Optional[int], Optional[int]]] = {}
        for f in ch["filters"].values():
            if f[3] is None:
                continue
            pat, flow = f[2].data, f[3].data
            pairs[struct.unpack(">I", pat[:4])[0]] = (struct.unpack(">I", flow[:4])[0],
                                                       pat[4] if len(pat) > 4 else None,
                                                       flow[4] if len(flow) > 4 else None)
        for msg in msgs:
            can_id = struct.unpack(">I", msg.data[:4])[0]
            ext = msg.data[4] if msg.tx_flags & ISO15765_ADDR_TYPE else None
            payload = msg.data[4:] if ext is None else msg.data[5:]
            if len(payload) > (7 if ext is None else 6):
                rx = next((r for r, v in pairs.items() if v[0] == can_id and v[2] == ext), None)
                if rx is None:
                    raise J2534Error(0x17, "передача")
                link = IsoTpLink(self.car.tester_frame, lambda t: self.car.pop_frame(),
                                 can_id, rx, pad=0x55, tx_ext=ext, rx_ext=pairs[rx][1])
                link.send_message(payload)
            else:
                self.car.tester_frame(can_id, build_frames(payload, 0x55, ext)[0])
            ch["rx"].append(PtMsg(ISO15765, struct.pack(">I", can_id),
                                  rx_status=RX_TX_INDICATION))
            reasm = Reassembler()
            while True:
                frame = self.car.pop_frame()
                if frame is None:
                    break
                rid, data = frame
                if rid not in pairs:
                    continue                                   # нет фильтра - адаптер не слышит
                tx, rx_ext, fc_ext = pairs[rid]
                if rx_ext is not None:                         # BMW: первый байт - адрес тестера
                    if len(data) < 2 or data[0] != rx_ext:
                        continue
                    data = data[1:]
                if data[0] >> 4 == 0x1:
                    ch["rx"].append(PtMsg(ISO15765, struct.pack(">I", rid),
                                          rx_status=RX_START_OF_MESSAGE))
                    fc = (b"" if fc_ext is None else bytes([fc_ext])) + b"\x30\x00\x00"
                    self.car.tester_frame(tx, fc + b"\x55" * (8 - len(fc)))
                done = reasm.feed(0.0, rid, data)
                if done is not None:
                    head = struct.pack(">I", rid) + (b"" if rx_ext is None else bytes([rx_ext]))
                    ch["rx"].append(PtMsg(ISO15765, head + done.payload,
                                          rx_status=0 if rx_ext is None else ISO15765_ADDR_TYPE))

    def read_msgs(self, channel: int, max_msgs: int, timeout_ms: int) -> List[PtMsg]:
        ch = self.channels[channel]
        out: List[PtMsg] = []
        if ch["protocol"] == CAN:
            while ch["script"] and len(out) < max_msgs:
                us, can_id, data = ch["script"].popleft()
                out.append(PtMsg(CAN, struct.pack(">I", can_id) + data, timestamp=us))
            while ch["rx"] and len(out) < max_msgs:
                out.append(ch["rx"].popleft())
            if not ch["script"]:
                self.capture_done.set()
            if not out:
                time.sleep(0.005)
            return out
        queue: Deque[PtMsg] = ch["rx"]
        while queue and len(out) < max_msgs:
            out.append(queue.popleft())
        if not out:
            time.sleep(min(timeout_ms, 20) / 1000.0)
        return out



from bridge.transports.sim import SimKLineApi as FakeKLineApi  # noqa: E402,F401
