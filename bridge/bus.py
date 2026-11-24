"""Сырая шина CAN: что блоки машины говорят друг другу, и где в кадрах нужный сигнал.

Самый низкий уровень, до которого достаёт адаптер в разъёме OBD: кадр = ID + до 8 байт.
Здесь только разбор уже пойманных кадров (опрос - в server.can_listen / can_send):
- summarize: по каждому ID - частота, длина, последние данные, какие байты меняются;
- diff: человек сделал ОДНО действие в момент mark (нажал тормоз, открыл дверь) -
  какие ID и байты поменялись после него, а до него стояли на месте. Счётчики и шум
  (байты, которые и до действия скакали) отсекаются.
"""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Dict, List, Optional, Sequence, Tuple

Frame = Tuple[float, int, bytes]          # (время от начала, с; CAN ID; данные)
SETTLE = 0.5                              # после отметки столько секунд не смотрим: человек тянется


def fmt_id(can_id: int) -> str:
    return f"{can_id:03X}" if can_id <= 0x7FF else f"{can_id:08X}"


def hexs(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


@dataclass
class IdStat:
    can_id: int
    count: int
    hz: float
    lengths: List[int]
    last: bytes
    varying: List[Tuple[int, int, int, int]]        # (байт, мин, макс, сколько разных)


def summarize(frames: Sequence[Frame], seconds: float) -> List[IdStat]:
    by_id: Dict[int, List[Frame]] = {}
    for fr in frames:
        by_id.setdefault(fr[1], []).append(fr)
    out: List[IdStat] = []
    for can_id, rows in by_id.items():
        span = max(seconds, 1e-3)
        lengths = sorted({len(r[2]) for r in rows})
        varying = []
        for i in range(max(lengths)):
            vals = [r[2][i] for r in rows if len(r[2]) > i]
            distinct = len(set(vals))
            if distinct > 1:
                varying.append((i, min(vals), max(vals), distinct))
        out.append(IdStat(can_id, len(rows), round(len(rows) / span, 1), lengths, rows[-1][2], varying))
    out.sort(key=lambda s: (-s.count, s.can_id))
    return out


@dataclass
class Change:
    can_id: int
    byte: int
    kind: str                     # "switch" - чёткое переключение, "shift" - сдвиг значения
    before: List[int]
    after: List[int]
    bits: int = 0                 # для переключения: какие биты поменялись


@dataclass
class Diff:
    mark: float
    changes: List[Change] = field(default_factory=list)
    appeared: List[int] = field(default_factory=list)   # ID, которых до действия не было
    gone: List[int] = field(default_factory=list)       # ID, которые после действия пропали
    frames_before: int = 0
    frames_after: int = 0


def diff(frames: Sequence[Frame], mark: float) -> Diff:
    """Что поменялось после действия человека в момент mark."""
    before = [f for f in frames if f[0] < mark]
    after = [f for f in frames if f[0] >= mark + SETTLE]
    res = Diff(mark, frames_before=len(before), frames_after=len(after))
    ids_b = {f[1] for f in before}
    ids_a = {f[1] for f in after}
    res.appeared = sorted(ids_a - ids_b)
    res.gone = sorted(ids_b - ids_a)
    for can_id in sorted(ids_b & ids_a):
        rows_b = [f[2] for f in before if f[1] == can_id]
        rows_a = [f[2] for f in after if f[1] == can_id]
        width = min(max(len(r) for r in rows_b), max(len(r) for r in rows_a))
        for i in range(width):
            vb = [r[i] for r in rows_b if len(r) > i]
            va = [r[i] for r in rows_a if len(r) > i]
            if not vb or not va:
                continue
            sb, sa = set(vb), set(va)
            if sb == sa:
                continue
            # побитно: бит, который до действия стоял, а после стоит в другом положении.
            # Так флаг находится, даже если рядом в том же байте крутится счётчик.
            flips = 0
            for b in range(8):
                before_bit = {(v >> b) & 1 for v in sb}
                after_bit = {(v >> b) & 1 for v in sa}
                if len(before_bit) == 1 and len(after_bit) == 1 and before_bit != after_bit:
                    flips |= 1 << b
            if flips:
                kind = "switch" if bin(flips).count("1") == 1 else "shift"
                res.changes.append(Change(can_id, i, kind, sorted(sb), sorted(sa), flips))
            elif len(sb) <= 3 and abs(median(va) - median(vb)) >= 3 and len(sa & sb) <= len(sa) // 2:
                res.changes.append(Change(can_id, i, "shift", sorted(sb), sorted(sa)))
    res.changes.sort(key=lambda c: (c.kind != "switch", c.can_id, c.byte))
    return res


def _vals(vals: List[int]) -> str:
    if len(vals) <= 3:
        return "/".join(f"{v:02X}" for v in vals)
    return f"{min(vals):02X}-{max(vals):02X}"


def render_summary(stats: List[IdStat], frames: int, seconds: float, top: int) -> List[str]:
    lines = [f"Слушал {seconds:.1f} с: кадров {frames}, разных ID {len(stats)}, "
             f"~{frames / max(seconds, 1e-3):.0f} кадров/с."]
    if not stats:
        return lines
    lines.append("ID       част.   длина  последние данные          меняются (байт: от-до)")
    for s in stats[:top]:
        var = ", ".join(f"б{i}: {lo:02X}-{hi:02X}" for i, lo, hi, _ in s.varying[:5]) or "ничего"
        if len(s.varying) > 5:
            var += f" и ещё {len(s.varying) - 5}"
        length = "/".join(str(x) for x in s.lengths)
        lines.append(f"  {fmt_id(s.can_id):<6} {s.hz:>6g} Гц  {length:<5} {hexs(s.last):<25} {var}")
    if len(stats) > top:
        lines.append(f"  ... ещё ID: {len(stats) - top} (все - в файле)")
    return lines


def render_diff(d: Diff) -> List[str]:
    lines = [f"ПОСЛЕ ДЕЙСТВИЯ (отметка {d.mark:g} с; кадров до {d.frames_before}, после {d.frames_after}):"]
    if d.frames_before == 0 or d.frames_after == 0:
        lines.append("  сравнивать нечего: нужны кадры и до, и после отметки - слушай дольше")
        return lines
    if not d.changes and not d.appeared and not d.gone:
        lines.append("  ничего не поменялось: действие не попало в окно или сигнал идёт по другой "
                     "шине (не той, что в разъёме OBD)")
        return lines
    for c in d.changes[:15]:
        bits = ", ".join(str(b) for b in range(8) if c.bits >> b & 1)
        noisy = len(c.before) > 2 or len(c.after) > 2
        if c.kind == "switch":
            bit = next(b for b in range(8) if c.bits >> b & 1)
            now = (c.after[0] >> bit) & 1
            if noisy:
                lines.append(f"  {fmt_id(c.can_id)} байт {c.byte} бит {bit}: было {1 - now} -> стало {now} "
                             f"- чёткое переключение (остальные биты байта меняются сами)")
            else:
                lines.append(f"  {fmt_id(c.can_id)} байт {c.byte}: было {_vals(c.before)} -> стало "
                             f"{_vals(c.after)} (бит {bit}) - чёткое переключение")
        else:
            extra = f" (биты {bits})" if bits else ""
            lines.append(f"  {fmt_id(c.can_id)} байт {c.byte}: было {_vals(c.before)} -> стало "
                         f"{_vals(c.after)}{extra} - значение сдвинулось")
    if len(d.changes) > 15:
        lines.append(f"  ... ещё изменений: {len(d.changes) - 15}")
    if d.appeared:
        lines.append("  появились ID: " + ", ".join(fmt_id(i) for i in d.appeared[:12]))
    if d.gone:
        lines.append("  пропали ID: " + ", ".join(fmt_id(i) for i in d.gone[:12]))
    lines.append("  Проверка: повтори действие наоборот (отпусти/закрой) - тот же байт должен вернуться.")
    return lines


def write_csv(path: Path, frames: Sequence[Frame], mark: Optional[float] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:     # BOM - для Excel
        w = csv.writer(fh, delimiter=";")
        w.writerow(["время, с", "ID", "длина", "данные"] + (["после отметки"] if mark else []))
        for ts, can_id, data in frames:
            row = [f"{ts:.4f}".replace(".", ","), fmt_id(can_id), len(data), hexs(data)]
            if mark:
                row.append("да" if ts >= mark else "")
            w.writerow(row)
