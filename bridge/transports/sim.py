"""Эмулятор автомобиля: чтобы пробовать и проверять всё без машины.

Два готовых "автомобиля":
  * demo  - выдуманная машина (марка sim) с выдуманным блоком стояночного
            тормоза: на ней показан полный цикл "подсмотрел у сканера ->
            записал процедуру -> выполнил сам";
  * audi  - блоки на настоящих адресах VAG (0x713/0x77D и т.д.), чтобы
            пробовать агента "Ауди". Сервисных процедур в нём нет нарочно:
            настоящие команды Audi берутся только из записей с машины.

Все номера процедур и параметров в эмуляторе ВЫДУМАНЫ и к реальным
автомобилям отношения не имеют.
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Callable, Deque, Dict, List, Optional, Set, Tuple

from ..isotp import IsoTpLink, build_frames
from .base import Frame, FrameSink, RawCanTransport

ECU_PAD = 0xAA
SIM_VIN = "XSIMCAR0000000001"
SIM_AUDI_VIN = "WAUZZZSIM00000001"
SIM_VW_VIN = "WVWZZZSIM00000001"

Routine = Callable[["SimEcu", int, bytes], bytes]


class SimEcu:
    """Один блок управления: отвечает на UDS и (если obd=True) на общий OBD."""

    def __init__(self, name: str, req_id: int, resp_id: int,
                 dids: Optional[Dict[int, bytes]] = None,
                 dtcs: Optional[List[Tuple[bytes, int]]] = None,
                 obd: bool = False, vin: Optional[str] = None,
                 obd_pids: Optional[Dict[int, bytes]] = None,
                 obd_stored: Optional[List[bytes]] = None,
                 obd_pending: Optional[List[bytes]] = None,
                 slow_clear: bool = False, s3: Optional[float] = None) -> None:
        self.name = name
        # s3: через сколько секунд тишины блок сам вернётся в обычную сессию
        # (как настоящий: обычно 5 с). None - никогда.
        self.s3 = s3
        self.last_seen = time.monotonic()
        self.slow_routines: Set[int] = set()     # отвечают 'подождите' (моторы крутятся)
        self.multi_did = 8                       # сколько DID блок отдаёт одним запросом 22 (1 - по одному)
        self.req_id = req_id
        self.resp_id = resp_id
        self.dids = dict(dids or {})
        self.dtcs = list(dtcs or [])
        self.obd = obd
        self.vin = vin
        self.obd_pids = dict(obd_pids or {})
        self.mode06: Dict[int, object] = {}      # MID -> записи режима 06 (без 46): bytes или функция -> bytes
        self.freeze: Dict[int, bytes] = {}       # стоп-кадр: PID -> данные (режим 02)
        self.freeze_code = b"\x00\x00"
        self.obd_stored = list(obd_stored or [])
        self.obd_pending = list(obd_pending or [])
        self.slow_clear = slow_clear
        self.routines: Dict[int, Routine] = {}
        self.locked_routines: Set[int] = set()
        self.writable: Set[int] = set()
        self.seed = b"\x12\x34\x56\x78"
        self.kwp_ident: Optional[bytes] = None   # ответ на Toyota KWP 1A 88 01 (если блок старый)
        self.obd_physical = True                 # отвечает ли на общий OBD адресно (7E0), а не только на 7DF
        self.calid: Optional[bytes] = None       # OBD 09 04 - номер калибровки
        self.cvn: Optional[bytes] = None         # OBD 09 06 - контрольная сумма калибровки (4 байта)
        self.session = 0x01
        self.unlocked = False
        self.muted = False
        self.obd_cleared = False                 # True - мониторы не готовы (коды недавно стёрты)
        self.requests_seen: List[bytes] = []
        # расширенная адресация ISO-TP (BMW): свой адрес в первом байте входящих кадров
        # и адрес тестера (F1) первым байтом в своих ответах
        self.ext: Optional[int] = None
        self.ext_reply: Optional[int] = None
        self._rx: Optional[dict] = None
        self._out: Deque[List[bytes]] = deque()
        self._ff_sent = False

    # -- транспорт (ISO-TP со стороны блока) ---------------------------------
    def on_frame(self, data: bytes, functional: bool) -> List[bytes]:
        if self.muted or not data:
            return []
        kind = data[0] >> 4
        emitted: List[bytes] = []
        if kind == 0x0:
            n = data[0] & 0x0F
            if n == 0 or n > len(data) - 1:
                return []
            self._enqueue(self.handle(bytes(data[1:1 + n]), functional))
        elif kind == 0x1 and not functional:
            total = ((data[0] & 0x0F) << 8) | data[1]
            self._rx = {"total": total, "buf": bytearray(data[2:8]), "expect": 1}
            head = b"" if self.ext_reply is None else bytes([self.ext_reply])
            emitted.append((head + b"\x30\x00\x00" + bytes([ECU_PAD]) * 5)[:8])
        elif kind == 0x2 and self._rx is not None:
            if (data[0] & 0x0F) == self._rx["expect"]:
                self._rx["buf"].extend(data[1:8])
                self._rx["expect"] = (self._rx["expect"] + 1) & 0x0F
                if len(self._rx["buf"]) >= self._rx["total"]:
                    payload = bytes(self._rx["buf"][:self._rx["total"]])
                    self._rx = None
                    self._enqueue(self.handle(payload, False))
            else:
                self._rx = None
        elif kind == 0x3:
            if self._ff_sent and self._out:
                frames = self._out.popleft()
                emitted.extend(frames[1:])
                self._ff_sent = False
        emitted.extend(self._pump())
        return emitted

    def _enqueue(self, responses: List[bytes]) -> None:
        for resp in responses:
            self._out.append(build_frames(resp, ECU_PAD, self.ext_reply))

    def _pump(self) -> List[bytes]:
        out: List[bytes] = []
        while self._out and not self._ff_sent:
            frames = self._out[0]
            out.append(frames[0])
            if len(frames) == 1:
                self._out.popleft()
            else:
                self._ff_sent = True            # ждём flow control от тестера
        return out

    # -- прикладной уровень ----------------------------------------------------
    def handle(self, req: bytes, functional: bool) -> List[bytes]:
        self.requests_seen.append(req)
        now = time.monotonic()
        if self.s3 is not None and self.session != 0x01 and now - self.last_seen > self.s3:
            self.session = 0x01                   # тестер молчал: сессия истекла
            self.unlocked = False
        self.last_seen = now
        sid = req[0]

        def neg(code: int) -> List[bytes]:
            return [] if functional else [bytes([0x7F, sid, code])]

        if sid == 0x06 and self.obd and len(req) >= 2 and self.mode06:
            mid = req[1]
            if mid % 0x20 == 0:                         # список поддержанных MID base+1..base+20
                mask = 0
                for m in self.mode06:
                    if mid < m <= mid + 0x20:
                        mask |= 1 << (31 - (m - mid - 1))
                    elif m > mid + 0x20:
                        mask |= 1                       # дальше тоже есть
                if mask == 0:
                    return neg(0x31)
                return [bytes([0x46, mid]) + mask.to_bytes(4, "big")]
            if mid in self.mode06:
                rec = self.mode06[mid]
                return [b"\x46" + (rec() if callable(rec) else rec)]
            return neg(0x31)
        if sid == 0x02 and self.obd and len(req) >= 3:
            if not self.freeze:
                return neg(0x12)
            pid = req[1]
            if pid == 0x02:
                return [bytes([0x42, 0x02, req[2]]) + self.freeze_code]
            if pid in self.freeze:
                return [bytes([0x42, pid, req[2]]) + self.freeze[pid]]
            return neg(0x12)
        if sid in (0x01, 0x03, 0x04, 0x07, 0x09, 0x0A):
            if not self.obd or (not functional and not self.obd_physical):
                return neg(0x11)                 # Changan UAES: общий OBD только общим запросом 7DF
            return self._obd(req, neg)
        if sid == 0x3E:
            if len(req) > 1 and req[1] & 0x80:
                return []
            return [b"\x7E\x00"]
        if functional:
            return []
        if req[:3] == b"\x1A\x88\x01" and self.kwp_ident is not None:
            return [b"\x5A\x88\x01" + self.kwp_ident]
        if sid == 0x10:
            if len(req) < 2:
                return neg(0x13)
            sub = req[1] & 0x7F
            if sub not in (0x01, 0x03):
                return neg(0x12)
            self.session = sub
            if sub == 0x01:
                self.unlocked = False
            return [bytes([0x50, sub, 0x00, 0x32, 0x01, 0xF4])]
        if sid == 0x22:
            if len(req) < 3 or (len(req) - 1) % 2 or (len(req) - 1) // 2 > self.multi_did:
                return neg(0x13)
            out = b"\x62"
            for i in range(1, len(req), 2):      # несколько DID: в ответе по порядку, неподдержанные пропущены
                did = (req[i] << 8) | req[i + 1]
                if did in self.dids:
                    val = self.dids[did]
                    out += req[i:i + 2] + (val() if callable(val) else val)
            if out == b"\x62":
                return neg(0x31)
            return [out]
        if sid == 0x19:
            if len(req) < 3 or req[1] != 0x02:
                return neg(0x12)
            body = b"".join(code + bytes([st]) for code, st in self.dtcs if st & req[2])
            return [bytes([0x59, 0x02, 0xFF]) + body]
        if sid == 0x14:
            if len(req) != 4:
                return neg(0x13)
            self.dtcs.clear()
            wait = [bytes([0x7F, 0x14, 0x78])] if self.slow_clear else []
            return wait + [b"\x54"]
        if sid == 0x27:
            if self.session != 0x03:
                return neg(0x7F)
            if len(req) < 2:
                return neg(0x13)
            if req[1] == 0x01:
                return [b"\x67\x01" + self.seed]
            if req[1] == 0x02:
                if req[2:] == bytes(b ^ 0xA5 for b in self.seed):
                    self.unlocked = True
                    return [b"\x67\x02"]
                return neg(0x35)
            return neg(0x12)
        if sid == 0x31:
            if len(req) < 4:
                return neg(0x13)
            rid = (req[2] << 8) | req[3]
            if rid not in self.routines:
                return neg(0x31)
            if self.session != 0x03:
                return neg(0x7F)
            if rid in self.locked_routines and not self.unlocked:
                return neg(0x33)
            status = self.routines[rid](self, req[1], req[4:])
            wait = [bytes([0x7F, 0x31, 0x78])] if rid in self.slow_routines else []
            return wait + [bytes([0x71, req[1], req[2], req[3]]) + status]
        if sid == 0x2E:
            if len(req) < 4:
                return neg(0x13)
            did = (req[1] << 8) | req[2]
            if did not in self.writable:
                return neg(0x31)
            if self.session != 0x03:
                return neg(0x7F)
            self.dids[did] = bytes(req[3:])
            return [bytes([0x6E, req[1], req[2]])]
        if sid == 0x11:
            self.session = 0x01
            self.unlocked = False
            return [bytes([0x51, req[1] if len(req) > 1 else 0x01])]
        return neg(0x11)

    def _obd(self, req: bytes, neg: Callable[[int], List[bytes]]) -> List[bytes]:
        mode = req[0]
        if mode == 0x01:
            if len(req) < 2:
                return neg(0x13)
            pid = req[1]
            if pid in (0x00, 0x20, 0x40, 0x60):
                known = set(self.obd_pids) | {0x01}
                bits = 0
                for p in known:
                    if pid < p <= pid + 0x20:
                        bits |= 1 << (pid + 0x20 - p)
                if any(p > pid + 0x20 for p in known):
                    bits |= 1
                if bits == 0:
                    return []
                return [bytes([0x41, pid]) + bits.to_bytes(4, "big")]
            if pid == 0x01:
                mil = 0x80 if self.obd_stored else 0x00
                mon = 0x77 if self.obd_cleared else 0x07   # 0x77: доступны и НЕ завершены
                return [bytes([0x41, 0x01, mil | len(self.obd_stored), mon, 0x00, 0x00])]
            if len(req) > 2:                     # несколько PID сразу (до 6, ISO 15765-4)
                body = b""
                for p in req[1:7]:
                    if p in self.obd_pids:
                        value = self.obd_pids[p]
                        body += bytes([p]) + (value() if callable(value) else value)
                return [b"\x41" + body] if body else []
            if pid in self.obd_pids:
                value = self.obd_pids[pid]
                if callable(value):
                    value = value()              # меняющийся сигнал (датчик кислорода)
                return [bytes([0x41, pid]) + value]
            return []
        if mode in (0x03, 0x07, 0x0A):
            codes = self.obd_pending if mode == 0x07 else self.obd_stored
            return [bytes([mode + 0x40, len(codes)]) + b"".join(codes)]
        if mode == 0x09:
            if len(req) >= 2 and req[1] == 0x02 and self.vin:
                return [b"\x49\x02\x01" + self.vin.encode("ascii")]
            if len(req) >= 2 and req[1] == 0x00 and self.vin:
                return [b"\x49\x00" + bytes([0x40 | (0x14 if self.calid else 0)]) + b"\x00\x00\x00"]
            if len(req) >= 2 and req[1] == 0x04 and self.calid:
                return [b"\x49\x04\x01" + self.calid[:16].ljust(16, b"\x00")]
            if len(req) >= 2 and req[1] == 0x06 and self.cvn:
                return [b"\x49\x06\x01" + self.cvn[:4]]
            return []
        if mode == 0x04:
            self.obd_stored.clear()
            self.obd_pending.clear()
            return [b"\x44"]
        return []


class SimCar:
    """Машина: набор блоков на одной шине + журнал всех кадров."""

    def __init__(self, ecus: List[SimEcu], brand: str = "sim") -> None:
        self.ecus = list(ecus)
        self.brand = brand
        self.fault = ""                       # какая неисправность наложена (apply_fault)
        self.bus_log: List[Tuple[float, int, bytes]] = []
        self.clock = 0.0
        self.brake_from: Optional[float] = None   # с какого момента нажат тормоз (для can_listen)
        self.volts: Optional[Callable[[], float]] = None   # напряжение бортсети по времени (battery_test)
        self._queue: Deque[Frame] = deque()

    def _log(self, can_id: int, data: bytes) -> None:
        self.clock += 0.002
        self.bus_log.append((self.clock, can_id, bytes(data)))

    # -- обычный обмен блоков между собой (всё выдумано, но похоже на правду) ----------
    def _pid_value(self, pid: int, default: bytes) -> bytes:
        eng = next((e for e in self.ecus if e.obd and e.obd_pids), None)
        value = eng.obd_pids.get(pid, default) if eng is not None else default
        return value() if callable(value) else value

    def broadcast(self, t0: float, t1: float) -> List[Tuple[float, int, bytes]]:
        """Кадры, которые блоки сами шлют по шине за время [t0, t1): обороты, тормоз,
        двери, скорость, температура. Счётчики в кадрах крутятся, как на настоящей машине."""
        out: List[Tuple[float, int, bytes]] = []
        for can_id, period in ((0x0C9, 0.02), (0x1A0, 0.02), (0x12D, 0.05), (0x3E9, 0.1), (0x4C1, 0.1)):
            k = int(t0 / period)
            if k * period < t0 - 1e-9:
                k += 1
            while k * period < t1 - 1e-9:
                t = k * period
                counter = k & 0x0F
                if can_id == 0x0C9:
                    rpm = self._pid_value(0x0C, b"\x0C\x80")
                    data = bytes([counter, rpm[0], rpm[1], 0x00, 0x00, 0x00, 0x00, (counter * 7) & 0xFF])
                elif can_id == 0x1A0:
                    pressed = self.brake_from is not None and t >= self.brake_from
                    data = bytes([0x01 if pressed else 0x00, 0x1E if pressed else 0x00,
                                  0, 0, 0, 0, 0, counter << 4])
                elif can_id == 0x12D:
                    data = bytes([0x00, 0x00, 0x00, counter])          # двери закрыты
                elif can_id == 0x3E9:
                    data = bytes([0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])   # стоим
                else:
                    ect = self._pid_value(0x05, b"\x82")
                    data = bytes([0x00, 0x00, ect[0], 0x00, 0x00, 0x00, 0x00, 0x00])
                out.append((t, can_id, data))
                k += 1
        out.sort(key=lambda f: f[0])
        return out

    def tester_frame(self, can_id: int, data: bytes) -> None:
        self._log(can_id, data)
        if can_id == 0x7DF:
            targets = [(e, True, bytes(data)) for e in self.ecus if e.obd]
        else:
            targets = []
            for e in self.ecus:
                if e.req_id != can_id:
                    continue
                if e.ext is None:
                    targets.append((e, False, bytes(data)))
                elif len(data) > 1 and data[0] == e.ext:      # BMW: кадр адресован этому блоку
                    targets.append((e, False, bytes(data[1:])))
        for ecu, functional, body in targets:
            for frame in ecu.on_frame(body, functional):
                self._log(ecu.resp_id, frame)
                self._queue.append((ecu.resp_id, frame))

    def pop_frame(self) -> Optional[Frame]:
        return self._queue.popleft() if self._queue else None

    def ecu(self, name: str) -> SimEcu:
        for e in self.ecus:
            if e.name == name:
                return e
        raise KeyError(name)


# --- выдуманные процедуры выдуманного стояночного тормоза ------------------------
EPB_STATE_DID = 0x0F10          # 00 = сведён (обычный режим), 01 = сервисный режим
EPB_RID_SERVICE_ON = 0x0F01
EPB_RID_SERVICE_OFF = 0x0F02
EPB_RID_CALIBRATE = 0x0F03      # требует доступа по ключу


def _epb_on(ecu: SimEcu, sub: int, params: bytes) -> bytes:
    if sub == 0x01:
        ecu.dids[EPB_STATE_DID] = b"\x01"
    return b"\x00"


def _epb_off(ecu: SimEcu, sub: int, params: bytes) -> bytes:
    if sub == 0x01:
        ecu.dids[EPB_STATE_DID] = b"\x00"
    return b"\x00"


def _epb_calibrate(ecu: SimEcu, sub: int, params: bytes) -> bytes:
    return b"\x00"


# --- выдуманная долгая процедура блока мотора (как регенерация сажевого): старт, потом
#     сканер спрашивает результат (31 03), пока блок не скажет «готово» ---------------------
DPF_RID_REGEN = 0x0F30
DPF_POLLS = 3                   # столько раз блок отвечает «идёт» (01), потом «готово» (00)
INJ_DIDS = (0x0300, 0x0301, 0x0302, 0x0303)     # выдуманные коды форсунок, 4 цилиндра


def _dpf_regen(ecu: SimEcu, sub: int, params: bytes) -> bytes:
    if sub == 0x01:
        ecu.dids[0x0F31] = bytes([DPF_POLLS])
        return b""
    if sub == 0x03:
        left = ecu.dids.get(0x0F31, b"\x00")[0]
        if left:
            ecu.dids[0x0F31] = bytes([left - 1])
            return b"\x01"
        return b"\x00"
    if sub == 0x02:
        ecu.dids[0x0F31] = b"\x00"
    return b""


def _engine(vin: str, part: bytes, name: bytes) -> SimEcu:
    ecu = _engine_ecu(vin, part, name)
    ecu.calid = b"SIMCAL0042"
    ecu.cvn = b"\x1A\x2B\x3C\x4D"
    ecu.dids[0xF18B] = b"\x20\x23\x11\x02"           # сделан 02.11.2023 (BCD)
    ecu.dids[0xF184] = b"\x17\x0B\x09\x00\x00\x00\x00"   # прошит на заводе 09.11.2023 (числами)
    return ecu


def _engine_ecu(vin: str, part: bytes, name: bytes) -> SimEcu:
    return SimEcu(
        "engine", 0x7E0, 0x7E8, obd=True, vin=vin, slow_clear=True,
        dids={0xF190: vin.encode("ascii"), 0xF187: part, 0xF189: b"0042",
              0xF191: b"H07", 0xF197: name},
        dtcs=[(b"\x01\x71\x00", 0x09), (b"\x03\x01\x00", 0x04)],
        obd_stored=[b"\x01\x71"], obd_pending=[b"\x03\x01"],
        obd_pids={0x04: b"\x3D", 0x05: b"\x82", 0x06: b"\x83", 0x07: b"\x7A",
                  0x0B: b"\x23", 0x0C: b"\x0C\x80", 0x0D: b"\x00", 0x0E: b"\x94",
                  0x0F: b"\x3C", 0x10: b"\x01\x2C", 0x11: b"\x26", 0x42: b"\x36\xB0",
                  0x03: b"\x02\x00", 0x1F: b"\x03\x84", 0x14: _switching_o2(),
                  0x30: b"\xFF", 0x31: b"\x27\x10", 0x4E: b"\xFF\xFF"},  # давно без сброса
    )


def _switching_o2():
    """Исправный узкополосный датчик: прыгает между ~0.1 и ~0.8 В."""
    import itertools
    values = itertools.cycle([b"\x14\x80", b"\xA0\x80", b"\x1E\x80", b"\x96\x80"])
    return lambda: next(values)


# Типовые неисправности для проверки разбора (значения выдуманы, но правдоподобны)
FAULTS = {
    "leak": {"stored": [b"\x01\x71"], "pids": {0x06: b"\x8D", 0x07: b"\x93", 0x0B: b"\x37"},
             "high": (b"\x82", b"\x84"),           # на 2500 коррекции почти в норме: +1.6 / +3.1
             # стоп-кадр: ХХ 780 об/мин, нагрузка 22 %, прогретый, коррекции +23 / +16
             "freeze": (b"\x01\x71", {0x0C: b"\x0C\x30", 0x04: b"\x38", 0x05: b"\x80",
                                        0x06: b"\x9D", 0x07: b"\x94", 0x0D: b"\x00"})},
    "pump": {"stored": [b"\x01\x71"], "pids": {0x06: b"\x84", 0x07: b"\x86"},
             "high": (b"\x8C", b"\x99"),           # с расходом беднеет: +9.4 / +19.5
             # бедно под нагрузкой: 3400 об/мин, 78 %, 95 км/ч - а на ХХ почти норма
             "freeze": (b"\x01\x71", {0x0C: b"\x35\x20", 0x04: b"\xC7", 0x05: b"\x82",
                                        0x06: b"\x9A", 0x07: b"\x99", 0x0D: b"\x5F"})},
    "lambda": {"stored": [b"\x01\x34"], "pids": {0x14: b"\x5A\xFF", 0x06: b"\x80", 0x07: b"\x80"}},
    "thermostat": {"stored": [b"\x01\x28"], "pids": {0x05: b"\x69"}},
    "charging": {"stored": [], "pids": {0x42: b"\x31\x38"}},
    # коды недавно стёрты: мало км и прогревов после сброса, мониторы не готовы (подбор б/у / чужой сервис)
    "cleared": {"stored": [], "pids": {0x30: b"\x01", 0x31: b"\x00\x05", 0x4E: b"\x00\x0A"}, "cleared": True},
    "weak_battery": {"stored": [], "pids": {}},           # АКБ потеряла ёмкость: проседает на пуске
    "overheat": {"stored": [], "pids": {0x05: b"\x8C"}},  # термостат не открывается: прогрев уходит за 110 °C
    "lazy_o2": {"stored": [b"\x01\x33"], "pids": {}},    # передняя лямбда вялая (P0133)
    "misfire": {"stored": [], "pending": [b"\x03\x00"], "pids": {}, "misfire": {3: (47, 31)},
                "misfire_rates": {3: (0.8, 2.0)}},        # пропусков в секунду: на ХХ, на 2500
    # P0420 и самопроверка катализатора в режиме 06 не прошла, остальные в норме
    "catalyst": {"stored": [b"\x04\x20"], "pids": {}, "misfire": {},
                 "mode06": [(0x01, 0x01, 0x0A, 0x0E66, 0x0000, 0xFFFF),   # лямбда 1: порог 0.45 В
                            (0x01, 0x05, 0x10, 72, 0, 300),               # время переключения 72 мс
                            (0x02, 0x07, 0x0A, 0x0333, 0x0000, 0x0CCD),   # задняя: мин. напряжение
                            (0x21, 0x80, 0x20, 0x00C0, 0x0000, 0x009A),   # катализатор 0.75 при пределе 0.6
                            (0x35, 0x80, 0x9C, 0xFF6A, 0xFE0C, 0x01F4),   # фазы -1.5° (-5...+5)
                            (0x3D, 0x80, 0x24, 0, 0, 0),                  # продувка: ещё не проверялась
                            (0x41, 0x81, 0x14, 4, 1, 10)]},               # подогрев лямбды 4 Ом
}


def _mode06_misfires(per_cyl: Dict[int, Tuple[int, int]], cylinders: int = 4) -> Dict[int, bytes]:
    out = {}
    for c in range(1, cylinders + 1):
        cur, ewma = per_cyl.get(c, (0, 0))
        mid = 0xA1 + c
        rec = b""
        for tid, val in ((0x0B, ewma), (0x0C, cur)):
            rec += bytes([mid, tid, 0x24]) + val.to_bytes(2, "big") + b"\x00\x00" + b"\xFF\xFF"
        out[mid] = rec
    return out


def apply_fault(car: "SimCar", fault: str) -> None:
    spec = FAULTS[fault]
    car.fault = fault
    eng = car.ecu("engine")
    eng.obd_stored = list(spec["stored"])
    eng.obd_pending = list(spec.get("pending", []))
    eng.obd_pids.update(spec["pids"])
    eng.obd_cleared = bool(spec.get("cleared"))
    if "misfire" in spec:
        eng.mode06 = _mode06_misfires(spec["misfire"])
    for mid, tid, unit, val, lo, hi in spec.get("mode06", []):
        rec = bytes([mid, tid, unit]) + b"".join(v.to_bytes(2, "big") for v in (val, lo, hi))
        eng.mode06[mid] = eng.mode06.get(mid, b"") + rec
    if "freeze" in spec:
        eng.freeze_code, eng.freeze = spec["freeze"][0], dict(spec["freeze"][1])


def demo_car() -> SimCar:
    """Выдуманная машина марки 'sim'."""
    engine = _engine(SIM_VIN, b"SIM-ENG-001", b"SIM ENGINE 1.6T")
    engine.routines[DPF_RID_REGEN] = _dpf_regen
    engine.dids.update({0x0110: b"\x0C\x80", 0x0111: b"\x82", 0x0112: b"\xA5\x3D", 0x0114: b"\x00"})
    for i, did in enumerate(INJ_DIDS):
        engine.dids[did] = bytes([0x11 * (i + 1)] * 3)
        engine.writable.add(did)
    gearbox = SimEcu("gearbox", 0x7E1, 0x7E9, obd=True, obd_pids={0x0D: b"\x00"},
                     dids={0xF187: b"SIM-TCU-001", 0xF189: b"0007", 0xF197: b"SIM GEARBOX"})
    brakes = SimEcu("brakes", 0x7B0, 0x7B8,
                    dids={0xF187: b"SIM-ABS-001", 0xF189: b"0101", 0xF197: b"SIM ABS ESP"},
                    dtcs=[(b"\x40\x35\x00", 0x08)])
    body = SimEcu("body", 0x7C0, 0x7C8,
                  dids={0xF187: b"SIM-BCM-001", 0xF189: b"0310", 0xF197: b"SIM BODY",
                        0x0A10: b"\x03"},
                  dtcs=[(b"\xC1\x00\x00", 0x09)])
    body.writable.add(0x0A10)
    epb = SimEcu("parking_brake", 0x7A0, 0x7A8, s3=5.0,
                 dids={0xF187: b"SIM-EPB-001", 0xF189: b"0020", 0xF197: b"SIM PARK BRAKE",
                       0xF18A: b"Bosch", 0xF192: b"0 265 956 123 AB",   # паспорт блока поставщика
                       EPB_STATE_DID: b"\x00"})
    epb.routines = {EPB_RID_SERVICE_ON: _epb_on, EPB_RID_SERVICE_OFF: _epb_off,
                    EPB_RID_CALIBRATE: _epb_calibrate}
    epb.slow_routines = {EPB_RID_SERVICE_ON, EPB_RID_SERVICE_OFF}
    epb.locked_routines = {EPB_RID_CALIBRATE}
    return SimCar([engine, gearbox, brakes, body, epb], brand="sim")


def audi_car(vin: str = SIM_AUDI_VIN, engine_name: bytes = b"SIM 2.0 TFSI") -> SimCar:
    """Блоки на настоящих адресах VAG; содержимое выдумано, процедур нет."""
    engine = _engine(vin, b"SIM906012A ", engine_name)

    def ecu(name: str, req: int, resp: int, part: bytes, system: bytes,
            dtcs: Optional[List[Tuple[bytes, int]]] = None) -> SimEcu:
        return SimEcu(name, req, resp, dtcs=dtcs,
                      dids={0xF187: part, 0xF189: b"0010", 0xF191: b"H03", 0xF197: system})

    return SimCar([
        engine,
        SimEcu("gearbox", 0x7E1, 0x7E9, obd=True, obd_pids={0x0D: b"\x00"},
               dids={0xF187: b"SIM927158B ", 0xF189: b"0003", 0xF197: b"SIM S-TRONIC"}),
        ecu("brakes", 0x713, 0x77D, b"SIM907379C ", b"SIM ESP",
            [(b"\x40\x35\x00", 0x08)]),
        ecu("airbag", 0x715, 0x77F, b"SIM959655D ", b"SIM AIRBAG"),
        ecu("dash", 0x714, 0x77E, b"SIM920790E ", b"SIM KOMBI"),
        ecu("gateway", 0x710, 0x77A, b"SIM907468F ", b"SIM GATEWAY",
            [(b"\xC1\x40\x00", 0x09)]),
        ecu("central", 0x70E, 0x778, b"SIM907063G ", b"SIM BCM1"),
        ecu("parking_brake", 0x752, 0x7BC, b"SIM907801H ", b"SIM EPB"),
    ], brand="vag")


def vw_car() -> SimCar:
    """VW на адресах VAG (та же электроника, что у Audi)."""
    return audi_car(SIM_VW_VIN, b"SIM 1.4 TSI")


SIM_KIA_VIN = "Z94SIMKIA00000001"


def kia_car() -> SimCar:
    """Блоки на адресах Hyundai/Kia; содержимое выдумано, процедур нет.
    Климат отвечает отказом на 22 F1 87, как блок на KWP2000."""
    engine = _engine(SIM_KIA_VIN, b"39110-2B000", b"SIM G4FG 1.6")

    def ecu(name, req, resp, part, system, dtcs=None):
        return SimEcu(name, req, resp, dtcs=dtcs,
                      dids={0xF187: part, 0xF189: b"0100", 0xF197: system})

    aircon = SimEcu("aircon", 0x7B3, 0x7BB)
    return SimCar([
        engine,
        SimEcu("gearbox", 0x7E1, 0x7E9, obd=True, obd_pids={0x0D: b"\x00"},
               dids={0xF187: b"95440-26000", 0xF189: b"0003", 0xF197: b"SIM 6AT"}),
        ecu("abs", 0x7D1, 0x7D9, b"58920-H5000", b"SIM ESC", [(b"\x40\x35\x00", 0x08)]),
        ecu("airbag", 0x7D2, 0x7DA, b"95910-H5000", b"SIM SRS"),
        ecu("eps", 0x7D4, 0x7DC, b"56300-H5000", b"SIM MDPS"),
        ecu("cluster", 0x7C6, 0x7CE, b"94003-H5000", b"SIM CLU"),
        ecu("bcm", 0x7A0, 0x7A8, b"95400-H5000", b"SIM BCM", [(b"\xD0\x01\x00", 0x09)]),
        aircon,
    ], brand="hyundai-kia")


SIM_TOYOTA_VIN = "JTDSIMTOYOTA00001"


def toyota_car() -> SimCar:
    """Toyota: двигатель на UDS, подушки и климат - старые, опознаются только KWP 1A 88 01.
    Номера выдуманы."""
    engine = _engine(SIM_TOYOTA_VIN, b"89661-SIM00", b"SIM 2AR-FE")
    airbag = SimEcu("airbag", 0x780, 0x788, dtcs=[(b"\x90\x01\x00", 0x09)])
    airbag.kwp_ident = b"\x01" + b"89170-SIM10\x00\x00\x00\x00\x00"
    aircon = SimEcu("aircon", 0x7C4, 0x7CC)
    aircon.kwp_ident = b"\x01" + b"88650-SIM20\x00\x00\x00\x00\x00"
    return SimCar([engine, airbag, aircon], brand="toyota")


SIM_LADA_VIN = "XTASIMLADA0000001"


def lada_car() -> SimCar:
    """Lada: двигатель на стандартном адресе, ещё два блока на адресах, которых нет в словаре
    (один отвечает с нестандартным смещением). Всё содержимое выдумано."""
    engine = _engine(SIM_LADA_VIN, b"21129-SIM0000", b"SIM M86")
    abs_ = SimEcu("abs", 0x7B1, 0x7B9, dids={0xF187: b"SIM-ABS-9.1"}, dtcs=[(b"\x40\x35\x00", 0x08)])
    body = SimEcu("body", 0x70A, 0x774)          # номер не отдаёт, отвечает со смещением +6A
    return SimCar([engine, abs_, body], brand="lada")


class SimKwpCanEcu(SimEcu):
    """Старый блок на KWP2000 поверх CAN (как у BMW E-серии): UDS 19 не знает,
    коды отдаёт по 18 02 FF FF, стирает 14 с группой из двух байт."""

    def handle(self, req: bytes, functional: bool) -> List[bytes]:
        if functional:
            return []
        sid = req[0]
        if sid == 0x19:
            return [b"\x7F\x19\x11"]
        if sid == 0x18:
            if req[1:4] != b"\x02\xFF\xFF":
                return [b"\x7F\x18\x12"]
            body = b"".join(code[:2] + bytes([0x24 if st & 0x08 else 0x04]) for code, st in self.dtcs)
            return [bytes([0x58, len(self.dtcs)]) + body]
        if sid == 0x14:
            if len(req) != 3:
                return [b"\x7F\x14\x13"]
            self.dtcs.clear()
            return [b"\x54\xFF\x00"]
        return super().handle(req, functional)


SIM_BMW_VIN = "WBASIMBMW00000001"


def _bmw(name: str, addr: int, cls=SimEcu, **kw) -> SimEcu:
    """Блок BMW: запрос на 6F1 с адресом блока первым байтом, ответ на 600+адрес с F1."""
    ecu = cls(name, 0x6F1, 0x600 + addr, **kw)
    ecu.ext, ecu.ext_reply = addr, 0xF1
    return ecu


BMW_RID_ADAPT_RESET = 0x0F20        # выдуманная процедура: сброс адаптаций DME
BMW_ADAPT_DID = 0x4A10              # выдуманный параметр: 01 - адаптации есть, 00 - сброшены


def _bmw_adapt_reset(ecu: "SimEcu", sub: int, data: bytes) -> bytes:
    ecu.dids[BMW_ADAPT_DID] = b"\x00"
    return b"\x00"


def bmw_car() -> SimCar:
    """BMW F-серии: OBD на обычных 7E0/7E8, свои блоки - по расширенной адресации.
    Коробка - старого типа (KWP2000 поверх CAN), как на E-серии. Всё содержимое выдумано."""
    obd = _engine(SIM_BMW_VIN, b"SIM-DME-OBD", b"SIM B48")
    obd.dtcs = []
    dme = _bmw("dme", 0x12, dids={0xF187: b"SIM-DME-8.6", BMW_ADAPT_DID: b"\x01"},
               dtcs=[(b"\x48\x0A\x14", 0x09), (b"\x2A\x82\x00", 0x08)])
    dme.routines = {BMW_RID_ADAPT_RESET: _bmw_adapt_reset}
    egs = _bmw("egs", 0x18, SimKwpCanEcu, dtcs=[(b"\x50\x20\x00", 0x08)])
    dsc = _bmw("dsc", 0x29, dids={0xF187: b"SIM-DSC-MK100"})
    kombi = _bmw("kombi", 0x60, dids={0xF187: "SIM-KOMBI-".encode() + b"X" * 14})   # длинный ответ
    return SimCar([obd, dme, egs, dsc, kombi], brand="bmw")


def drive_profile(car: "SimCar") -> None:
    """«Человек за рулём» по сценарию для теста смеси: холостой 15 с, плавно до 2500 за 3 с,
    держит 20 с, отпускает. Обороты, коррекции, ДМРВ, ДАД и нагрузка меняются по времени
    эмулятора (car.clock); коррекции на 2500 - из неисправности (FAULTS[...]["high"])."""
    eng = car.ecu("engine")
    t0 = car.clock
    base = {pid: eng.obd_pids.get(pid) for pid in (0x06, 0x07, 0x0B, 0x04)}
    idle = {pid: (v if isinstance(v, (bytes, bytearray)) else b"\x80")[0] for pid, v in base.items()}
    st_hi, lt_hi = FAULTS.get(getattr(car, "fault", ""), {}).get("high", (b"\x81", b"\x7E"))
    high = {0x06: st_hi[0], 0x07: lt_hi[0], 0x0B: 0x1E, 0x04: 0x30}

    def rpm() -> float:
        dt = car.clock - t0
        if dt < 15:
            return 800.0
        if dt < 18:
            return 800.0 + (dt - 15) / 3 * 1700
        return 2500.0 if dt < 38 else 800.0

    def share() -> float:                     # 0 - холостой, 1 - 2500
        return min(1.0, max(0.0, (rpm() - 800.0) / 1700))

    def byte(pid: int):
        return lambda: bytes([round(idle[pid] + (high[pid] - idle[pid]) * share())])

    eng.obd_pids[0x0C] = lambda: int(rpm() * 4).to_bytes(2, "big")
    eng.obd_pids[0x10] = lambda: int((3.0 + 6.5 * share()) * 100).to_bytes(2, "big")
    for pid in (0x06, 0x07, 0x0B, 0x04):
        eng.obd_pids[pid] = byte(pid)


VE_DISP = 1.6                    # объём выдуманного мотора, л


def ve_profile(car: "SimCar", fault: str = "") -> None:
    """«Заезд» для теста наполнения: 3 с ХХ, потом полный газ на 3-й передаче 1500 -> 6000 за 9 с,
    потом сброс. ДМРВ - от объёма 1,6 л и кривой наполнения; неисправности:
      'cat' - забит катализатор: к верху оборотов наполнение проваливается, коррекции в норме;
      'maf' - грязный ДМРВ: показывает 70 % воздуха, долгосрочная коррекция +20 %."""
    from ..ve import theoretical_gs
    eng = car.ecu("engine")
    t0 = car.clock

    def rpm() -> float:
        dt = car.clock - t0
        if dt < 3:
            return 2000.0
        if dt < 12:
            return 1500.0 + (dt - 3) / 9 * 4500
        return 2000.0

    def wot() -> bool:
        return 3 <= car.clock - t0 < 12

    def ve(r: float) -> float:
        base = 0.72 + 0.16 * max(0.0, 1 - abs(r - 3700) / 2200)
        if fault == "cat" and r > 3000:
            base -= (r - 3000) / 3000 * 0.35
        return base

    def maf() -> bytes:
        r = rpm()
        v = ve(r) if wot() else 0.35
        g = theoretical_gs(VE_DISP, r, 100.0, 25.0) * v * (0.7 if fault == "maf" else 1.0)
        return int(g * 100).to_bytes(2, "big")

    eng.obd_pids[0x0C] = lambda: int(rpm() * 4).to_bytes(2, "big")
    eng.obd_pids[0x10] = maf
    eng.obd_pids[0x11] = lambda: b"\xFA" if wot() else b"\x30"
    eng.obd_pids[0x04] = lambda: b"\xF5" if wot() else b"\x50"
    eng.obd_pids[0x0B] = lambda: b"\x61" if wot() else b"\x35"
    eng.obd_pids[0x0F] = b"\x41"                  # 25 °C
    eng.obd_pids[0x33] = b"\x64"                  # 100 кПа
    eng.obd_pids[0x06] = b"\x81"
    eng.obd_pids[0x07] = b"\x9A" if fault == "maf" else b"\x80"
    eng.obd_pids[0x43] = lambda: int(ve(rpm()) * 255 if wot() else 90).to_bytes(2, "big")


def diesel_profile(car: "SimCar", fault: str = "") -> None:
    """«Заезд» дизеля: 3 с холостой, потом педаль в пол на 3-й 1500 -> 3500 за 8 с, сброс.
    Блок отдаёт задание/факт рампы (6D), наддува (70), геометрии (71), EGR (69). Неисправности:
      'rail' - факт рампы отстаёт от задания на четверть под нагрузкой (фильтр, ТНВД);
      'boost' - наддув на 40 кПа ниже задания (утечка после турбины);
      'egr' - EGR приоткрыт на нагрузке (закис)."""
    eng = car.ecu("engine")
    t0 = car.clock

    def load() -> float:
        dt = car.clock - t0
        return 1.0 if 3 <= dt < 11 else 0.0

    def rpm() -> float:
        dt = car.clock - t0
        return 1500 + (dt - 3) / 8 * 2000 if load() else 780.0

    def u16(v: float) -> bytes:
        return int(max(0, v)).to_bytes(2, "big")

    def rail() -> bytes:
        cmd = 1300 if load() else 300                       # бар
        act = cmd * (0.75 if fault == "rail" and load() else 0.99)
        return b"\x03" + u16(cmd * 10) + u16(act * 10) + b"\x00" * 6   # кПа/10

    def boost() -> bytes:
        cmd = 230 if load() else 101                        # кПа абс.
        act = cmd - (40 if fault == "boost" and load() else 2)
        return b"\x03" + u16(cmd / 0.03125) + u16(act / 0.03125) + b"\x00" * 5

    def vgt() -> bytes:
        cmd = 75 if load() else 30
        return b"\x03" + bytes([round(cmd * 2.55), round(cmd * 2.55)]) + b"\x00\x00\x00"

    def egr() -> bytes:
        cmd = 0 if load() else 35
        act = 25 if fault == "egr" and load() else cmd
        return b"\x03" + bytes([round(cmd * 2.55), round(act * 2.55)]) + b"\x80\x00\x00\x00"

    eng.obd_pids[0x0C] = lambda: int(rpm() * 4).to_bytes(2, "big")
    eng.obd_pids[0x04] = lambda: b"\xF0" if load() else b"\x30"
    eng.obd_pids[0x49] = lambda: b"\xFF" if load() else b"\x00"
    eng.obd_pids[0x6D] = rail
    eng.obd_pids[0x70] = boost
    eng.obd_pids[0x71] = vgt
    eng.obd_pids[0x69] = egr


def hunt_profile(car: "SimCar") -> None:
    """«Человек» для param_hunt: обороты как в тесте смеси (ХХ - 2500 - ХХ), а у блока мотора -
    свои DID с теми же величинами в своём масштабе (как у настоящих блоков):
      0110 - обороты, слово, 0,25 об/мин на единицу; 0112 - [константа, нагрузка как PID 04];
      0114 - счётчик (меняется, но ни с чем не совпадает); 0111 - ОЖ +40 (на ХХ не меняется)."""
    drive_profile(car)
    eng = car.ecu("engine")
    tick = {"n": 0}

    def counter() -> bytes:
        tick["n"] = (tick["n"] + 37) % 256
        return bytes([tick["n"]])

    eng.dids[0x0110] = lambda: eng.obd_pids[0x0C]()
    eng.dids[0x0111] = lambda: bytes([eng.obd_pids[0x05][0]])
    eng.dids[0x0112] = lambda: b"\xA5" + eng.obd_pids[0x04]()
    eng.dids[0x0114] = counter


def misfire_profile(car: "SimCar") -> None:
    """«Человек» для misfire_test: тот же сценарий оборотов, что у теста смеси (ХХ 15 с, плавно
    до 2500 за 3 с, держит 20 с, отпускает), а счётчики пропусков режима 06 растут по времени
    эмулятора: FAULTS[...]["misfire_rates"] - пропусков в секунду на ХХ и на 2500 по цилиндрам."""
    drive_profile(car)
    spec = FAULTS.get(getattr(car, "fault", ""), {})
    rates = spec.get("misfire_rates", {})
    base = spec.get("misfire", {})
    eng = car.ecu("engine")
    t0 = car.clock

    def count(cyl: int) -> int:
        idle_r, high_r = rates.get(cyl, (0.0, 0.0))
        dt = car.clock - t0
        idle = min(dt, 15.0) + max(0.0, dt - 38.0)
        ramp = min(max(dt - 15.0, 0.0), 3.0)
        high = min(max(dt - 18.0, 0.0), 20.0)
        return base.get(cyl, (0, 0))[0] + int(idle_r * idle + (idle_r + high_r) / 2 * ramp + high_r * high)

    def record(cyl: int):
        mid = 0xA1 + cyl
        ewma = base.get(cyl, (0, 0))[1]
        return lambda: (bytes([mid, 0x0B, 0x24]) + ewma.to_bytes(2, "big") + b"\x00\x00\xFF\xFF"
                        + bytes([mid, 0x0C, 0x24]) + count(cyl).to_bytes(2, "big") + b"\x00\x00\xFF\xFF")

    for mid in list(eng.mode06):
        if 0xA2 <= mid <= 0xAD:
            eng.mode06[mid] = record(mid - 0xA1)


# как ведёт себя напряжение на пуске: покой, минимум на прокрутке, сколько крутит, ХХ, просадка под нагрузкой
STARTS = {
    "": {"rest": 12.52, "min": 10.3, "crank": 0.9, "run": 14.2, "sag": 0.25},
    "weak_battery": {"rest": 12.1, "min": 8.7, "crank": 1.8, "run": 14.3, "sag": 0.3},
    "charging": {"rest": 12.3, "min": 10.0, "crank": 1.0, "run": 12.4, "sag": 0.45},
}


def starter_profile(car: "SimCar", load_after: float = 0.0) -> None:
    """«Мастер» для battery_test: через 3 с заводит, мотор схватывает, после пуска (если
    load_after) включает фары, обогрев и вентилятор. Напряжение и обороты - по времени эмулятора."""
    spec = STARTS.get(car.fault, STARTS[""])
    t0 = car.clock
    crank_at = t0 + 3.0
    run_at = crank_at + spec["crank"]
    eng = car.ecu("engine")

    def volts() -> float:
        t = car.clock
        if t < crank_at:
            return spec["rest"] + 0.01 * ((int(t * 50) % 3) - 1)
        if t < run_at:                                   # бросок тока и пульсации по тактам сжатия
            k = t - crank_at
            return spec["min"] + 0.4 * min(1.0, k / 0.3) + 0.15 * (int(t * 40) % 2)
        v = spec["run"] + 0.02 * ((int(t * 30) % 3) - 1)
        if load_after and t >= run_at + load_after:
            v -= spec["sag"]
        return v

    def rpm() -> float:
        t = car.clock
        return 0.0 if t < crank_at else (220.0 if t < run_at else 820.0)

    car.volts = volts
    eng.obd_pids[0x0C] = lambda: int(rpm() * 4).to_bytes(2, "big")


# прогрев с холодного: старт, рост °C/мин, где открывается термостат (None - не открывается),
# полка застрявшего открытым и как быстро он к ней подходит (мин)
WARMUPS = {
    "": {"start": 15.0, "rate": 5.5, "open": 88.0},
    "thermostat": {"start": 15.0, "plateau": 65.0, "tau": 2.5},
    "overheat": {"start": 20.0, "rate": 6.0, "open": None},
}


def warmup_profile(car: "SimCar") -> None:
    """«Мастер» для warmup_test: мотор только что завели с холодного, стоит на ХХ. Температура
    ОЖ и масла, обороты (холодный ХХ выше) и топливная система - по времени эмулятора."""
    import math
    spec = WARMUPS.get(car.fault, WARMUPS[""])
    t0 = car.clock
    eng = car.ecu("engine")

    def ect() -> float:
        m = (car.clock - t0) / 60.0
        if "plateau" in spec:
            span = spec["plateau"] - spec["start"]
            return spec["plateau"] - span * math.exp(-m / spec["tau"])
        top = spec["open"]
        v = spec["start"] + spec["rate"] * m
        if top is None or v < top:
            return v
        k = (m - (top - spec["start"]) / spec["rate"]) * 60.0      # секунд после открытия
        if k < 30:
            return top - 4.0 * k / 30.0                              # провал: пошла холодная из радиатора
        return top - 1.5 + 1.5 * math.sin((k - 30) / 20.0)          # дальше держит 85-88

    def temp(v: float) -> bytes:
        return bytes([max(0, min(255, round(v) + 40))])

    def rpm() -> float:
        return 780.0 + 370.0 * min(1.0, max(0.0, (60.0 - ect()) / 45.0))

    eng.obd_pids[0x05] = lambda: temp(ect())
    eng.obd_pids[0x5C] = lambda: temp(spec["start"] + (ect() - spec["start"]) * 0.8)
    eng.obd_pids[0x46] = b"\x37"                                    # наружный воздух 15 °C
    eng.obd_pids[0x0C] = lambda: int(rpm() * 4).to_bytes(2, "big")
    eng.obd_pids[0x03] = lambda: b"\x01\x00" if car.clock - t0 < 50 else b"\x02\x00"


# лямбды для o2_test: передняя (ok / lazy / dead), задняя (ok - катализатор держит, mirror - не держит)
O2S = {"": ("ok", "ok"), "lambda": ("dead", "ok"), "catalyst": ("ok", "mirror"), "lazy_o2": ("lazy", "ok")}


def o2_profile(car: "SimCar") -> None:
    """«Мастер» для o2_test: 3 с ХХ, за 1 с до 2500, держит 10 с, потом 3 раза: сброс газа 3 с и
    снова 2500 на 3 с. Лямбды - инерционные звенья по времени эмулятора: передняя прыгает вокруг
    0.45 В (исправная - быстро и до краёв, вялая - медленно и не до краёв), на отсечке бедная, на
    возврате газа богатая; задняя за исправным катализатором ровная и на отсечке уходит в бедную
    через ~1 с, за мёртвым - повторяет переднюю."""
    import math
    front_kind, rear_kind = O2S.get(car.fault, O2S[""])
    t0 = car.clock
    eng = car.ecu("engine")
    lazy = front_kind == "lazy"

    def phase() -> Tuple[str, float]:
        dt = car.clock - t0
        if dt < 3:
            return "idle", dt
        if dt < 4:
            return "ramp", dt - 3
        if dt < 14:
            return "hold", dt - 4
        k = dt - 14
        if k < 18:
            w = k % 6
            return ("cut", w) if w < 3 else ("back", w - 3)
        return "idle", dt

    def rpm() -> float:
        ph, x = phase()
        if ph == "ramp":
            return 800.0 + 1700.0 * x
        if ph == "hold":
            return 2500.0
        if ph == "cut":
            return max(850.0, 2500.0 - 900.0 * x)
        if ph == "back":
            return min(2500.0, 850.0 + 3000.0 * x)
        return 800.0

    def tps() -> float:
        ph, _ = phase()
        return {"ramp": 15.0, "hold": 22.0, "back": 25.0}.get(ph, 0.0)

    def switching(hz: float, lo: float, hi: float) -> float:
        return hi if math.sin(2 * math.pi * hz * (car.clock - t0)) >= 0 else lo

    def front_target() -> float:
        ph, x = phase()
        lo, hi = (0.25, 0.65) if lazy else (0.08, 0.86)
        if ph == "cut":
            return 0.04 if x >= (1.6 if lazy else 0.2) else hi
        if ph == "back" and x < 0.6:
            return hi                                     # обогащение после отсечки
        return switching(0.5 if lazy else 1.4, lo, hi)

    def rear_target() -> float:
        ph, x = phase()
        if rear_kind == "mirror":
            return 0.75 if front_target() > 0.45 else 0.15
        if ph == "cut":
            return 0.08 if x >= 1.2 else 0.68             # кислород набрался в катализаторе
        if ph == "back" and x < 1.5:
            return 0.08
        return 0.68 + 0.02 * math.sin(car.clock * 3)

    def lag(target, tau: float):
        state = {"v": target(), "t": car.clock}

        def value() -> float:
            dt = max(0.0, car.clock - state["t"])
            state["v"] += (target() - state["v"]) * (1 - math.exp(-dt / tau)) if tau > 0 else 0
            state["t"] = car.clock
            return state["v"]
        return value

    front = lag(front_target, 0.4 if lazy else 0.04)
    rear = lag(rear_target, 0.1 if rear_kind == "mirror" else 0.3)

    def volts(fn, trim: int):
        return lambda: bytes([max(0, min(255, round(fn() * 200))), trim])

    eng.obd_pids[0x0C] = lambda: int(rpm() * 4).to_bytes(2, "big")
    eng.obd_pids[0x11] = lambda: bytes([round(tps() * 255 / 100)])
    eng.obd_pids[0x14] = volts(lambda: 0.45, 0xFF) if front_kind == "dead" else volts(front, 0x80)
    eng.obd_pids[0x15] = volts(rear, 0xFF)


def scanner_bmw_session(car: SimCar) -> None:
    """Сценарий: «чужой сканер» сбрасывает адаптации выдуманной DME по-BMW-шному
    (6F1 + адрес блока первым байтом, ответ с 612 и F1 первым байтом)."""
    def recv(timeout: float) -> Optional[Frame]:
        return car.pop_frame()

    def ask(target: int, payload: bytes, pause: float = 0.05) -> None:
        link = IsoTpLink(car.tester_frame, recv, 0x6F1, 0x600 + target, pad=0x00,
                         tx_ext=target, rx_ext=0xF1)
        link.send_message(payload)
        while link.recv_message(0.0) is not None:
            pass
        car.clock += pause

    ask(0x60, b"\x22\xF1\x87")                       # сканер читает приборку (длинный ответ)
    ask(0x12, b"\x22\xF1\x87")                       # и DME
    ask(0x12, b"\x10\x03")                           # расширенная сессия
    ask(0x12, b"\x22" + BMW_ADAPT_DID.to_bytes(2, "big"), pause=0.5)
    ask(0x12, b"\x31\x01" + BMW_RID_ADAPT_RESET.to_bytes(2, "big"), pause=2.0)
    ask(0x12, b"\x22" + BMW_ADAPT_DID.to_bytes(2, "big"))
    ask(0x29, b"\x10\x03")                           # заодно сессия в DSC - другой блок
    ask(0x12, b"\x10\x01")                           # обычная сессия


def scanner_epb_session(car: SimCar) -> None:
    """Сценарий: "чужой сканер" работает с выдуманным стояночным тормозом.

    Тормоз сведён - сканер разводит поршни (сервисный режим ВКЛ); разведён -
    сводит обратно. Нужен для показа обучения по записи шины.
    """
    epb = car.ecu("parking_brake")
    opening = epb.dids.get(EPB_STATE_DID, b"\x00") == b"\x00"
    rid = EPB_RID_SERVICE_ON if opening else EPB_RID_SERVICE_OFF

    def recv(timeout: float) -> Optional[Frame]:
        return car.pop_frame()

    def ask(tx: int, rx: int, payload: bytes, pause: float = 0.05) -> None:
        link = IsoTpLink(car.tester_frame, recv, tx, rx, pad=0x55)
        link.send_message(payload)
        while link.recv_message(0.0) is not None:
            pass
        car.clock += pause

    ask(0x7E0, 0x7E8, b"\x22\xF1\x90")                       # сканер читает VIN
    ask(0x7A0, 0x7A8, b"\x22\xF1\x87")                       # и что за блок
    ask(0x7A0, 0x7A8, b"\x10\x03")                           # расширенная сессия
    ask(0x7A0, 0x7A8, b"\x22\x0F\x10", pause=1.0)            # состояние тормоза
    ask(0x7A0, 0x7A8, b"\x31\x01" + rid.to_bytes(2, "big"), pause=3.0)  # моторы крутятся
    ask(0x7A0, 0x7A8, b"\x22\x0F\x10")                       # проверка
    for _ in range(2):                                       # сканер держит сессию
        ask(0x7A0, 0x7A8, b"\x3E\x00", pause=2.0)
    ask(0x7A0, 0x7A8, b"\x10\x01")                           # обычная сессия


class SimTransport(RawCanTransport):
    kind = "sim"
    supports_capture = True

    def __init__(self, car: Optional[SimCar] = None, profile: str = "demo") -> None:
        super().__init__()
        base, _, fault = profile.lower().partition(":")
        if fault and fault not in FAULTS and base in FAULTS:
            base, fault = "demo", base
        if base in FAULTS:
            base, fault = "demo", base
        if car is None:
            car = (vw_car() if base in ("vw", "volkswagen", "skoda") else
                   audi_car() if base in ("audi", "vag") else
                   kia_car() if base in ("kia", "hyundai", "hyundai-kia") else
                   toyota_car() if base in ("toyota", "lexus") else
                   lada_car() if base in ("lada", "vaz") else
                   bmw_car() if base in ("bmw", "mini") else demo_car())
            if fault:
                if fault not in FAULTS:
                    raise ValueError(f"нет такой неисправности эмулятора: {fault} "
                                     f"(есть: {', '.join(FAULTS)})")
                apply_fault(car, fault)
        self.car = car
        self.profile = profile

    def open(self) -> None:
        pass

    def describe(self) -> str:
        what = {"vag": "машина VAG", "hyundai-kia": "Kia на адресах Hyundai/Kia",
                "bmw": "BMW с расширенной адресацией"}.get(
            self.car.brand, "выдуманная машина")
        return f"ЭМУЛЯТОР ({what}), настоящей машины нет"

    def voltage(self) -> Optional[float]:
        return round(self.car.volts(), 2) if self.car.volts else 12.4

    def simulate_start(self, load_after: float = 0.0) -> None:
        starter_profile(self.car, load_after)

    def simulate_warmup(self) -> None:
        warmup_profile(self.car)

    def simulate_o2_driver(self) -> None:
        o2_profile(self.car)

    def send_frame(self, can_id: int, data: bytes) -> None:
        self.car.tester_frame(can_id, data)

    def recv_frame(self, timeout: float) -> Optional[Frame]:
        return self.car.pop_frame()

    # -- сырая шина в эмуляторе: время эмулятора, ждать по-настоящему не нужно -----------
    def listen(self, seconds: float, on_frame: FrameSink, ids: Optional[List[int]] = None) -> str:
        wanted = set(ids) if ids else None
        t0 = self.car.clock
        for ts, can_id, data in self.car.broadcast(t0, t0 + seconds):
            if wanted is None or can_id in wanted:
                on_frame(ts - t0, can_id, data)
        self.car.clock = t0 + seconds
        return ""

    def simulate_action(self, after: float) -> None:
        """«Человек» нажимает педаль тормоза через after секунд после начала прослушки и держит."""
        self.car.brake_from = self.car.clock + after

    def send_raw(self, frames: List[Tuple[int, bytes]], period: float,
                 listen_after: float) -> List[Tuple[float, int, bytes]]:
        got: List[Tuple[float, int, bytes]] = []
        t0 = self.car.clock
        for i, (can_id, data) in enumerate(frames):
            self.car.tester_frame(can_id, data)
            while True:
                frame = self.car.pop_frame()
                if frame is None:
                    break
                got.append((self.car.clock - t0, frame[0], frame[1]))
            if i < len(frames) - 1:
                self.car.clock += period
        for ts, can_id, data in self.car.broadcast(self.car.clock, self.car.clock + listen_after):
            got.append((ts - t0, can_id, data))
        self.car.clock += listen_after
        return got

    # время эмулятора для тестов, где человек что-то делает (тест смеси): не ждать по-настоящему
    def sim_clock(self) -> float:
        return self.car.clock

    def sim_sleep(self, seconds: float) -> None:
        self.car.clock += max(0.02, seconds)

    def simulate_driver(self) -> None:
        drive_profile(self.car)

    def simulate_misfire_driver(self) -> None:
        misfire_profile(self.car)

    def simulate_hunt_driver(self) -> None:
        hunt_profile(self.car)

    def simulate_ve_driver(self) -> None:
        ve_profile(self.car, getattr(self.car, "ve_fault", ""))

    def simulate_diesel_driver(self) -> None:
        diesel_profile(self.car, getattr(self.car, "diesel_fault", ""))

    def capture(self, stop: threading.Event, on_frame: FrameSink) -> None:
        mark, t0 = len(self.car.bus_log), self.car.clock
        if any(e.name == "parking_brake" and e.routines for e in self.car.ecus):
            scanner_epb_session(self.car)
        elif self.car.brand == "bmw":
            scanner_bmw_session(self.car)
        for ts, can_id, data in self.car.bus_log[mark:]:
            on_frame(ts - t0, can_id, data)
        stop.wait()


# ================== старые VAG: TP2.0 + KWP2000 (всё содержимое выдумано) ==================
SIM_OLD_VW_VIN = "WVWZZZ1KSIM000001"


class SimKwpEcu:
    """Блок на KWP2000 поверх TP2.0, как на VW/Skoda/Audi примерно 2004-2012."""

    def __init__(self, addr: int, ident: bytes, dtcs: Optional[List[int]] = None,
                 groups: Optional[Dict[int, bytes]] = None) -> None:
        self.addr = addr
        self.ident = ident
        self.dtcs = list(dtcs or [])
        self.groups = dict(groups or {})
        self.session = 0x00
        self.requests_seen: List[bytes] = []

    def handle(self, req: bytes) -> bytes:
        self.requests_seen.append(req)
        sid = req[0]
        if sid == 0x10:
            self.session = req[1] if len(req) > 1 else 0
            return bytes([0x50, self.session])
        if sid == 0x3E:
            return b"\x7E\x00"
        if self.session != 0x89:
            return bytes([0x7F, sid, 0x80])     # без сессии VAG-блок не разговаривает
        if req[:2] == b"\x1A\x9B":
            return b"\x5A\x9B" + self.ident
        if req[:2] == b"\x18\x02":
            body = b"".join(bytes([c >> 8, c & 0xFF, 0x60]) for c in self.dtcs)
            return bytes([0x58, len(self.dtcs)]) + body
        if req[:1] == b"\x14":
            self.dtcs.clear()
            return b"\x54\xFF\x00"
        if sid == 0x21 and len(req) >= 2:
            if req[1] not in self.groups:
                return b"\x7F\x21\x31"
            return bytes([0x61, req[1]]) + self.groups[req[1]]
        return bytes([0x7F, sid, 0x11])


class SimTp20Bus:
    """Шина со старыми VAG-блоками: отвечает по TP2.0 на сырые CAN-кадры тестера."""

    def __init__(self, ecus: List[SimKwpEcu]) -> None:
        self.ecus = {e.addr: e for e in ecus}
        self.out: Deque[Frame] = deque()
        self.channels: Dict[int, dict] = {}       # ID тестера -> состояние канала
        self.bus_log: List[Tuple[int, bytes]] = []
        self._next_tx = 0x740

    def _emit(self, can_id: int, data: bytes) -> None:
        self.bus_log.append((can_id, data))
        self.out.append((can_id, data))

    def tester_frame(self, can_id: int, data: bytes) -> None:
        self.bus_log.append((can_id, bytes(data)))
        if can_id == 0x200 and len(data) >= 7 and data[1] == 0xC0:
            ecu = self.ecus.get(data[0])
            if ecu is None:
                return                                  # такого блока нет - молчим
            ecu_tx = data[4] | ((data[5] & 0x07) << 8)
            tester_tx = self._next_tx
            self._next_tx += 1
            self.channels[tester_tx] = {"ecu": ecu, "rx": ecu_tx, "buf": None, "total": 0,
                                        "seq": 0, "block": 15}
            self._emit(0x200 + ecu.addr, bytes([0x00, 0xD0, ecu_tx & 0xFF, ecu_tx >> 8,
                                                tester_tx & 0xFF, tester_tx >> 8, 0x01]))
            return
        ch = self.channels.get(can_id)
        if ch is None or not data:
            return
        first = data[0]
        if first == 0xA0:
            ch["block"] = data[1] or 15
            self._emit(ch["rx"], b"\xA1\x0F\x8A\xFF\x4A\xFF")
            return
        if first == 0xA3:
            self._emit(ch["rx"], b"\xA1\x0F\x8A\xFF\x4A\xFF")
            return
        if first == 0xA8:
            del self.channels[can_id]
            return
        kind = first >> 4
        if kind > 0x3:
            return                                      # подтверждения тестера
        body = data[1:]
        if ch["buf"] is None:
            ch["total"] = (body[0] << 8) | body[1]
            ch["buf"] = bytearray(body[2:])
        else:
            ch["buf"].extend(body)
        if kind in (0x0, 0x1):
            self._emit(ch["rx"], bytes([0xB0 | ((first + 1) & 0x0F)]))
        if kind in (0x1, 0x3):
            req = bytes(ch["buf"][:ch["total"]])
            ch["buf"] = None
            self._reply(ch, ch["ecu"].handle(req))

    def _reply(self, ch: dict, resp: bytes) -> None:
        data = bytes([len(resp) >> 8, len(resp) & 0xFF]) + resp
        chunks = [data[i:i + 7] for i in range(0, len(data), 7)]
        for i, chunk in enumerate(chunks):
            last = i == len(chunks) - 1
            op = 0x10 if last else (0x00 if (i + 1) % ch["block"] == 0 else 0x20)
            self._emit(ch["rx"], bytes([op | ch["seq"]]) + chunk)
            ch["seq"] = (ch["seq"] + 1) & 0x0F


def old_vw_bus() -> SimTp20Bus:
    """Выдуманный VW ~2008 года: двигатель, ABS, приборка, подушки, стояночный тормоз."""
    return SimTp20Bus([
        SimKwpEcu(0x01, b"03C906056DP \x01\x06" + b"1.4l R4 TSI     H03 3010", [16555, 17978],
                  {0x01: bytes([1, 200, 20, 5, 10, 190, 20, 25, 148, 6, 140, 100]),   # 800 об/мин, 90 °C, 3.9 %, 14 В
                   0x02: bytes([1, 200, 20, 2, 100, 150, 15, 10, 25, 25, 44, 2]),     # 800, 30 %, 2.5 мс, 3.05 г/с
                   0x03: bytes([1, 200, 20, 25, 44, 2, 2, 50, 30, 3, 50, 120])}),
        SimKwpEcu(0x03, b"1K0907379AC \x01\x23" + b"ESP FRONT MK60EC1 H31 0101", [1130]),
        SimKwpEcu(0x17, b"1K0920873A  \x01\x10" + b"KOMBIINSTRUMENT VDO V07"),
        SimKwpEcu(0x15, b"1K0909605AB \x02\x04" + b"05 AIRBAG VW8     H06"),
        SimKwpEcu(0x53, b"3C0907801B  \x00\x05" + b"EPB 3C              0310"),
    ])


class SimRawCan:
    """Сырой CAN эмулятора для режима TP2.0."""

    def __init__(self, bus: SimTp20Bus) -> None:
        self.bus = bus

    def open(self) -> None:
        pass

    def close(self) -> None:
        pass

    def describe(self) -> str:
        return "ЭМУЛЯТОР (VW ~2008 на TP2.0), настоящей машины нет"

    def voltage(self) -> Optional[float]:
        return 12.4

    def send_frame(self, can_id: int, data: bytes) -> None:
        self.bus.tester_frame(can_id, data)

    def recv_frame(self, timeout: float) -> Optional[Frame]:
        if not self.bus.out:
            time.sleep(min(timeout, 0.002))       # как настоящий адаптер: подождать кадр
            return None
        return self.bus.out.popleft()


# ================== K-line (KWP2000 по ISO 14230): Лада «Январь» и т.п. (выдумано) ==================
class SimKLineEcu:
    """Блок на K-line: KWP2000 поверх общего OBD-II эмулятора двигателя."""

    def __init__(self, address: int, inner: "SimEcu", ident: bytes = b"",
                 lids: Optional[Dict[int, bytes]] = None) -> None:
        self.address, self.inner, self.ident = address, inner, ident
        self.lids = dict(lids or {})        # KWP 21 xx: блоки данных производителя
        self.awake = False

    def handle(self, req: bytes, functional: bool) -> List[bytes]:
        if not self.awake:
            return []
        sid = req[0]
        if functional:
            return self.inner.handle(req, True) if sid in (0x01, 0x03, 0x04, 0x07, 0x09) else []
        if sid == 0x10:
            return [bytes([0x50, req[1] if len(req) > 1 else 0x81])]
        if sid == 0x3E:
            return [b"\x7E" + req[1:2]]
        if req[:2] == b"\x1A\x80" and self.ident:
            return [b"\x5A\x80" + self.ident]
        if sid == 0x18:                                  # KWP: коды по статусу, 2 байта SAE + статус
            body = b"".join(raw[:2] + bytes([0xE0 if st & 0x08 else 0x20]) for raw, st in self.inner.dtcs)
            return [bytes([0x58, len(self.inner.dtcs)]) + body]
        if sid == 0x14:
            self.inner.dtcs.clear()
            return [b"\x54" + req[1:3]]
        if sid == 0x21 and len(req) == 2:
            data = self.lids.get(req[1])
            return [bytes([0x61, req[1]]) + data] if data is not None else [b"\x7F\x21\x12"]
        return self.inner.handle(req, False)


class SimKLineBus:
    """Шина K-line для фейкового J2534: инициализация, адресация, эхо не нужно."""

    def __init__(self, ecus: List[SimKLineEcu]) -> None:
        self.ecus = {e.address: e for e in ecus}
        self.out: Deque[bytes] = deque()
        self.log: List[bytes] = []

    def fast_init(self, frame: bytes) -> bytes:
        target, functional = frame[1], frame[0] & 0xC0 == 0xC0
        woke = [e for e in self.ecus.values() if functional or e.address == target]
        for e in woke:
            e.awake = True
        if not woke:
            return b""
        e = woke[0]
        return bytes([0x83, 0xF1, e.address, 0xC1, 0xEF, 0x8F])

    def five_baud_init(self, address: int) -> bytes:
        woke = [e for e in self.ecus.values() if address == 0x33 or e.address == address]
        for e in woke:
            e.awake = True
        return b"\x08\x08" if woke else b""

    def write(self, frame: bytes) -> None:
        self.log.append(frame)
        if frame[:1] == b"\x68":                          # ISO 9141: 68 6A F1 + данные
            for e in self.ecus.values():
                for resp in e.handle(frame[3:], True):
                    self.out.append(bytes([0x48, 0x6B, e.address]) + resp)
            return
        fmt = frame[0]
        length, head = fmt & 0x3F, 3
        if length == 0:
            length, head = frame[3], 4
        payload = frame[head:head + length]
        functional = fmt & 0xC0 == 0xC0
        for e in self.ecus.values():
            if not functional and e.address != frame[1]:
                continue
            for resp in e.handle(payload, functional):
                hdr = bytes([0x80 | len(resp), 0xF1, e.address]) if len(resp) <= 0x3F else \
                    bytes([0x80, 0xF1, e.address, len(resp)])
                self.out.append(hdr + resp + b"\x00")       # последний байт - «контрольная сумма»


SIM_LADA_KLINE_VIN = "XTA21124050000001"


def lada_kline_bus() -> SimKLineBus:
    engine = _engine(SIM_LADA_KLINE_VIN, b"21124-SIM-JAN", b"SIM January 7.2")
    lids = {0x30: b"\x02\xF0", 0x39: b"\x06\xE5", 0x2F: b"\x00\x00\x00\xC7\x03\x84\x10\x81",
            0x2E: bytes(14) + b"\xA8\x01\x03\x98"}
    return SimKLineBus([SimKLineEcu(0x10, engine, ident=b"21124-1411020-SIM", lids=lids)])


class SimKLineApi:
    """Адаптер J2534 для K-line поверх SimKLineBus (эмулятор)."""

    def __init__(self, bus) -> None:
        self.bus = bus
        self.protocols: List[int] = []

    def open(self) -> int:
        return 1

    def close(self, device: int) -> None:
        pass

    def read_version(self, device: int) -> Tuple[str, str, str]:
        return "FW 1.0", "DLL 1.0", "04.04"

    def read_vbatt(self, device: int) -> int:
        return 12600

    def connect(self, device: int, protocol: int, flags: int, baud: int) -> int:
        self.protocols.append(protocol)
        return 7 + len(self.protocols)

    def disconnect(self, channel: int) -> None:
        pass

    def start_filter(self, channel, ftype, mask, pattern, flow) -> int:
        return 1

    def fast_init(self, channel: int, msg):
        from .j2534 import PtMsg as _PtMsg
        return _PtMsg(msg.protocol, self.bus.fast_init(msg.data))

    def five_baud_init(self, channel: int, address: int) -> bytes:
        return self.bus.five_baud_init(address)

    def set_config(self, channel: int, params) -> None:
        self.config = list(params)

    def write_msgs(self, channel: int, msgs, timeout_ms: int) -> None:
        for m in msgs:
            self.bus.write(m.data)

    def read_msgs(self, channel: int, max_msgs: int, timeout_ms: int):
        from .j2534 import PtMsg as _PtMsg
        out = []
        while self.bus.out and len(out) < max_msgs:
            out.append(_PtMsg(4, self.bus.out.popleft()))
        if not out:
            time.sleep(min(timeout_ms, 20) / 1000)
        return out


# ================== J1850 VPW / PWM (старые американцы, выдумано) ==================
SIM_J1850_VIN = "1G1SIM0J18500001"


class SimJ1850Api(SimKLineApi):
    """Адаптер J2534 для J1850: заголовки 68/61 6A F1 (общий) и 6C/C4 xx F1 (блоку), CRC в конце."""

    def __init__(self, mode: str = "vpw") -> None:
        engine = _engine(SIM_J1850_VIN + "7", b"SIM-PCM-1850", b"SIM PCM J1850")
        super().__init__(SimKLineBus([SimKLineEcu(0x10, engine, ident=b"SIM-PCM-1850")]))
        self.mode = mode
        self.funct: List[int] = []
        self.node = None
        self.out: Deque = deque()
        self.sent: List[bytes] = []

    def set_config(self, channel: int, params) -> None:
        for p, v in params:
            if p == 0x04:
                self.node = v

    def funct_table(self, channel: int, addrs) -> None:
        self.funct += list(addrs)

    def write_msgs(self, channel: int, msgs, timeout_ms: int) -> None:
        func_head, resp_head, phys_head = (0x68, 0x48, 0x6C) if self.mode == "vpw" else (0x61, 0x41, 0xC4)
        for m in msgs:
            frame = bytes(m.data)
            self.sent.append(frame)
            for e in self.bus.ecus.values():
                e.awake = True
            if frame[0] == func_head and frame[1] == 0x6A:
                if self.mode == "pwm" and 0x6B not in self.funct:
                    continue                         # без таблицы адаптер PWM ответы тестеру не отдаст
                for e in self.bus.ecus.values():
                    for resp in e.handle(frame[3:], True):
                        self.out.append(bytes([resp_head, 0x6B, e.address]) + resp)
            elif frame[0] == phys_head:
                e = self.bus.ecus.get(frame[1])
                if e is not None:
                    for resp in e.handle(frame[3:], False):
                        self.out.append(bytes([phys_head, 0xF1, e.address]) + resp)

    def read_msgs(self, channel: int, max_msgs: int, timeout_ms: int):
        from .j2534 import PtMsg as _PtMsg
        out = []
        while self.out and len(out) < max_msgs:
            data = self.out.popleft()
            out.append(_PtMsg(1 if self.mode == "vpw" else 2, data + b"\xAA", extra=len(data)))   # + «CRC»
        if not out:
            time.sleep(min(timeout_ms, 20) / 1000)
        return out
