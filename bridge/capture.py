"""Запись шины и её разбор: как "подсмотреть", что делает чужой сканер.

Файл записи - обычный текст, по кадру на строку:
    время_сек  ID  длина  байты...
Разбор собирает из кадров полные сообщения (ISO-TP и пассивно VW TP2.0),
находит пары "запрос сканера -> ответ блока" и подписывает их.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .brands import BrandTable
from .isotp import Reassembler
from .safety import Risk, classify
from .uds import NRC_RU, describe_request, hexs

FrameRec = Tuple[float, int, bytes]


# --- файл записи ---------------------------------------------------------------
class CaptureWriter:
    def __init__(self, path: Path, meta: Dict[str, str]) -> None:
        self.path = path
        self.count = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("w", encoding="utf-8")
        self._fh.write("# autodiag capture v1\n")
        for key, value in meta.items():
            self._fh.write(f"# {key}: {value}\n")

    def on_frame(self, ts: float, can_id: int, data: bytes) -> None:
        width = 8 if can_id > 0x7FF else 3
        self._fh.write(f"{ts:12.6f} {can_id:0{width}X} {len(data)} {hexs(data)}\n")
        self.count += 1

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.write(f"# frames: {self.count}\n")
            self._fh.close()


def load_capture(path: Path) -> Tuple[Dict[str, str], List[FrameRec]]:
    meta: Dict[str, str] = {}
    frames: List[FrameRec] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if ":" in line:
                key, value = line[1:].split(":", 1)
                meta[key.strip()] = value.strip()
            continue
        parts = line.split()
        try:
            ts, can_id, dlc = float(parts[0]), int(parts[1], 16), int(parts[2])
            data = bytes(int(b, 16) for b in parts[3:3 + dlc])
        except (ValueError, IndexError):
            continue
        frames.append((ts, can_id, data))
    return meta, frames


# --- результат разбора ----------------------------------------------------------
@dataclass
class Exchange:
    ts: float
    module: str
    tx: int
    rx: Optional[int]
    request: bytes
    response: Optional[bytes] = None
    waits: int = 0                      # сколько раз блок ответил "подождите"
    proto: str = "uds"
    ext: Optional[int] = None           # BMW: адрес блока при расширенной адресации

    @property
    def risk(self) -> Risk:
        return classify(self.request)[0]

    def result_text(self) -> str:
        if self.response is None:
            return "ответа нет"
        r = self.response
        if len(r) >= 3 and r[0] == 0x7F:
            return f"ОТКАЗ 0x{r[2]:02X} ({NRC_RU.get(r[2], 'неизвестный код')})"
        return "ок: " + hexs(r if len(r) <= 24 else r[:24]) + (" ..." if len(r) > 24 else "")

    def line(self) -> str:
        rx = f"{self.rx:03X}" if self.rx is not None else "???"
        wait = f" (ждали x{self.waits})" if self.waits else ""
        tag = " [TP2.0]" if self.proto == "tp20" else ""
        tx = f"{self.tx:03X}" if self.ext is None else f"{self.tx:03X}[{self.ext:02X}]"
        return (f"{self.ts:9.3f} с  {self.module} {tx}->{rx}{tag}  "
                f"{hexs(self.request)}  = {describe_request(self.request)}  ->  "
                f"{self.result_text()}{wait}")


@dataclass
class Decoded:
    exchanges: List[Exchange] = field(default_factory=list)
    frames: int = 0
    duration: float = 0.0
    unknown_ids: Dict[int, int] = field(default_factory=dict)
    tp20_channels: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)


def _is_reply(req: bytes, resp: bytes) -> bool:
    if not req or not resp:
        return False
    if resp[0] == 0x7F:
        return len(resp) >= 2 and resp[1] == req[0]
    return resp[0] == ((req[0] + 0x40) & 0xFF)


# --- VW TP2.0: пассивный разбор --------------------------------------------------
def _split_tp20(frames: List[FrameRec], table: Optional[BrandTable],
                decoded: Decoded) -> List[FrameRec]:
    """Вынуть обмен VW TP2.0 в decoded, вернуть остальные кадры."""
    setups = [f for f in frames
              if 0x201 <= f[1] <= 0x2FF and len(f[2]) >= 6 and f[2][1] == 0xD0]
    if not setups:
        return frames
    tester_ids: Dict[int, int] = {}       # ID, на котором передаёт сканер -> адрес блока
    ecu_ids: Dict[int, int] = {}          # ID, на котором передаёт блок   -> адрес блока
    for _, can_id, data in setups:
        dest = can_id - 0x200
        ecu_tx = (data[2] | (data[3] << 8)) & 0x7FF
        tester_tx = (data[4] | (data[5] << 8)) & 0x7FF
        ecu_ids[ecu_tx] = dest
        tester_ids[tester_tx] = dest
        name = (table.tp20.get(dest) if table else None) or "название неизвестно"
        decoded.tp20_channels.append(
            f"логический адрес 0x{dest:02X} ({name}): сканер {tester_tx:03X}, блок {ecu_tx:03X}")

    rest: List[FrameRec] = []
    state: Dict[int, dict] = {}
    open_req: Dict[int, Exchange] = {}
    for ts, can_id, data in frames:
        if 0x200 <= can_id <= 0x2FF:
            continue                                   # установка канала
        if can_id not in tester_ids and can_id not in ecu_ids:
            rest.append((ts, can_id, data))
            continue
        if not data:
            continue
        op = data[0] >> 4
        if op > 0x3:
            continue                                   # ACK и управляющие (A0/A1/A3/A8)
        st = state.get(can_id)
        if st is None:
            if len(data) < 3:
                continue
            st = {"ts": ts, "total": (data[1] << 8) | data[2], "buf": bytearray(data[3:])}
            state[can_id] = st
        else:
            st["buf"].extend(data[1:])
        if len(st["buf"]) < st["total"] and op in (0x0, 0x2):
            continue
        payload = bytes(st["buf"][:st["total"]])
        del state[can_id]
        if not payload:
            continue
        if can_id in tester_ids:
            dest = tester_ids[can_id]
            name = (table.tp20.get(dest) if table else None) or f"блок 0x{dest:02X}"
            rx = next((i for i, d in ecu_ids.items() if d == dest), None)
            ex = Exchange(st["ts"], name, can_id, rx, payload, proto="tp20")
            decoded.exchanges.append(ex)
            open_req[dest] = ex
        else:
            ex = open_req.get(ecu_ids[can_id])
            if ex is not None and _is_reply(ex.request, payload):
                if len(payload) >= 3 and payload[0] == 0x7F and payload[2] == 0x78:
                    ex.waits += 1
                else:
                    ex.response = payload
                    open_req.pop(ecu_ids[can_id], None)
    return rest


# --- основной разбор ---------------------------------------------------------------
# --- BMW: расширенная адресация ISO-TP ---------------------------------------------
EXT_BASE = 0x40000000          # служебные ID запросов к блоку xx: EXT_BASE + xx (вне CAN)


def _split_ext(frames: List[FrameRec], table: Optional[BrandTable],
               decoded: Decoded) -> Tuple[List[FrameRec], int, Dict[int, int]]:
    """Кадры тестера 6F1 с адресом блока первым байтом и ответы 6xx с F1 первым байтом
    переводим в обычные ISO-TP кадры: запрос - на служебный ID EXT_BASE + адрес блока,
    ответ - на свой ID без первого байта. Возвращает (кадры, тестер, {адрес: ID ответа})."""
    tester = 0x6F1
    if table is not None:
        tester = next((m.tx for m in table.modules if m.ext is not None), tester)
    if not any(cid == tester for _, cid, _ in frames):
        return frames, tester, {}
    me = tester & 0xFF
    out: List[FrameRec] = []
    targets: Dict[int, int] = {}
    for ts, cid, data in frames:
        if cid == tester and len(data) > 1:
            out.append((ts, EXT_BASE + data[0], data[1:]))
            targets.setdefault(data[0], 0x600 + data[0])
        elif 0x600 <= cid <= 0x6FF and len(data) > 1 and data[0] == me:
            out.append((ts, cid, data[1:]))
        else:
            out.append((ts, cid, data))
    if targets:
        decoded.notes.append(f"Найден обмен BMW (расширенная адресация, тестер {tester:03X}): "
                             f"блоки {', '.join(f'{t:02X}' for t in sorted(targets))}.")
    return out, tester, targets


def decode_frames(frames: List[FrameRec], table: Optional[BrandTable] = None) -> Decoded:
    decoded = Decoded(frames=len(frames))
    if not frames:
        return decoded
    frames = sorted(frames, key=lambda f: f[0])
    decoded.duration = frames[-1][0] - frames[0][0]
    frames = _split_tp20(frames, table, decoded)
    frames, tester, ext_targets = _split_ext(frames, table, decoded)

    # какие ID - запросы сканера, какие - ответы блоков
    req_ids: Dict[int, Tuple[str, Optional[int]]] = {0x7DF: ("все блоки (OBD)", None)}
    resp_ids: Dict[int, int] = {}
    if table is not None:
        for m in table.modules:
            if m.ext is not None:
                continue                             # BMW-блоки - ниже, по служебным ID
            req_ids[m.tx] = (m.name, m.rx)
            resp_ids[m.rx] = m.tx
    for target, rx in ext_targets.items():
        known = table.by_ext(target) if table is not None else None
        req_ids[EXT_BASE + target] = (known.name if known else f"блок BMW {target:02X}", rx)
        resp_ids[rx] = EXT_BASE + target
    for i in range(8):
        req_ids.setdefault(0x7E0 + i, (f"блок OBD №{i + 1}", 0x7E8 + i))
        resp_ids.setdefault(0x7E8 + i, 0x7E0 + i)

    reasm = Reassembler()
    messages = []
    for ts, can_id, data in frames:
        msg = reasm.feed(ts, can_id, data)
        if msg is not None:
            messages.append(msg)

    # ID вне словаря: ищем пары по смыслу (запрос S -> ответ S+0x40 в течение секунды)
    for i, msg in enumerate(messages):
        if msg.can_id in req_ids or msg.can_id in resp_ids:
            continue
        for later in messages[i + 1:i + 12]:
            if later.ts - msg.ts > 1.0:
                break
            if later.can_id != msg.can_id and later.can_id not in req_ids \
                    and _is_reply(msg.payload, later.payload):
                req_ids[msg.can_id] = (f"блок вне словаря {msg.can_id:03X}", later.can_id)
                resp_ids[later.can_id] = msg.can_id
                break

    open_req: Dict[int, Exchange] = {}            # по ID запроса
    for msg in messages:
        if msg.can_id in req_ids:
            name, rx = req_ids[msg.can_id]
            if msg.can_id >= EXT_BASE:
                ex = Exchange(msg.ts, name, tester, rx, msg.payload, ext=msg.can_id - EXT_BASE)
            else:
                ex = Exchange(msg.ts, name, msg.can_id, rx, msg.payload,
                              proto="obd" if msg.can_id == 0x7DF else "uds")
            decoded.exchanges.append(ex)
            open_req[msg.can_id] = ex
        elif msg.can_id in resp_ids:
            candidates = (open_req.get(resp_ids[msg.can_id]), open_req.get(0x7DF))
            ex = next((c for c in candidates
                       if c is not None and _is_reply(c.request, msg.payload)), None)
            if ex is None:
                continue
            if len(msg.payload) >= 3 and msg.payload[0] == 0x7F and msg.payload[2] == 0x78:
                ex.waits += 1
                continue
            if ex.response is None:
                ex.response = msg.payload
                if ex.rx is None:
                    ex.rx = msg.can_id
        else:
            decoded.unknown_ids[msg.can_id] = decoded.unknown_ids.get(msg.can_id, 0) + 1

    decoded.exchanges.sort(key=lambda e: e.ts)
    if any(e.request[0] == 0x27 for e in decoded.exchanges):
        decoded.notes.append(
            "В записи есть доступ по ключу (0x27): блок каждый раз даёт новое зерно, "
            "простой повтор записанных байтов НЕ сработает - нужен алгоритм ключа.")
    if decoded.tp20_channels:
        decoded.notes.append(
            "Найден обмен VW TP2.0 (старые VAG). Разобран пассивно; активная работа "
            "по TP2.0 в этой версии моста не реализована.")
    if reasm.pending():
        decoded.notes.append("Часть длинных сообщений оборвана (потеря кадров при записи).")
    return decoded


def render(decoded: Decoded, limit: int = 150, actions_only: bool = False) -> str:
    """Текст для агента: сводка + список обменов."""
    ex = decoded.exchanges
    out = [f"Кадров: {decoded.frames}, длительность {decoded.duration:.1f} с, "
           f"запросов сканера: {len(ex)}."]
    if decoded.tp20_channels:
        out.append("Каналы TP2.0: " + "; ".join(decoded.tp20_channels))
    per_module: Dict[str, int] = {}
    for e in ex:
        per_module[e.module] = per_module.get(e.module, 0) + 1
    if per_module:
        out.append("Обращения по блокам: " +
                   ", ".join(f"{k}: {v}" for k, v in sorted(per_module.items(), key=lambda kv: -kv[1])))

    actions = [e for e in ex if e.risk != Risk.READ]
    out.append("")
    if actions:
        out.append("ДЕЙСТВИЯ (всё, что меняет состояние, по порядку):")
        prev_ts = None
        for e in actions:
            gap = f"  (пауза {e.ts - prev_ts:.1f} с)" if prev_ts is not None and e.ts - prev_ts > 1.5 else ""
            out.append("  " + e.line() + gap)
            prev_ts = e.ts
    else:
        out.append("Действий, меняющих состояние, в записи нет: сканер только читал.")
    for note in decoded.notes:
        out.append("ВНИМАНИЕ: " + note)
    if decoded.unknown_ids:
        ids = ", ".join(f"{i:03X} x{n}" for i, n in sorted(decoded.unknown_ids.items())[:15])
        out.append(f"Сообщения на неизвестных адресах: {ids}")

    if not actions_only:
        out.append("")
        out.append("ПОЛНЫЙ ОБМЕН (без повторов 'я на связи'):")
        shown = 0
        skipped_tp = 0
        for e in ex:
            if e.request[:1] == b"\x3E":
                skipped_tp += 1
                continue
            if shown >= limit:
                out.append(f"  ... ещё {len(ex) - shown - skipped_tp} (увеличь limit)")
                break
            out.append("  " + e.line())
            shown += 1
        if skipped_tp:
            out.append(f"  (пропущено 'я на связи': {skipped_tp})")
    return "\n".join(out)


def capture_name(text: str) -> str:
    """Безопасное имя файла записи."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in text.strip())
    return safe.strip("_")[:60] or time.strftime("capture_%Y%m%d_%H%M%S")
