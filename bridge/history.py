"""Архив снимков diagnose. Все операции работают при отключённом адаптере."""
from __future__ import annotations

import math
import re
from datetime import datetime
from pathlib import Path

from . import diagnose as dg, obd2


def read(folder: Path, name: str) -> dg.Snapshot:
    key = name.strip().removesuffix(".json")
    if not re.fullmatch(r"[\w-]{1,100}", key):
        raise ValueError("выбери имя снимка из snapshot_list")
    path = folder / (key + ".json")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"снимок {key} не найден")
    try:
        snap = dg.Snapshot.load(path)
        if not isinstance(snap.vin, str) or not isinstance(snap.symptoms, str) or not isinstance(snap.stage, str):
            raise ValueError()
        if not all(isinstance(codes, list) and all(isinstance(c, str) for c in codes)
                   for codes in (snap.stored, snap.pending)):
            raise ValueError()
        if not isinstance(snap.live, dict) or not all(isinstance(n, (int, float)) and math.isfinite(n)
                                                      for n in snap.live.values()):
            raise ValueError()
        datetime.fromtimestamp(snap.ts)
    except (TypeError, ValueError, OSError, OverflowError) as exc:
        raise ValueError(f"снимок {key} повреждён или имеет неизвестный формат") from exc
    return snap


def listing(folder: Path, query: str, limit: int) -> tuple[list[dict], int]:
    rows, skipped = [], 0
    terms = query.casefold().split()
    for path in folder.glob("*.json"):
        try:
            snap = read(folder, path.stem)
        except ValueError:
            skipped += 1
            continue
        codes = sorted(set(snap.stored + snap.pending))
        haystack = " ".join([snap.vin, snap.symptoms, path.stem, snap.stage, *codes]).casefold()
        if all(term in haystack for term in terms):
            rows.append(dict(name=path.stem, ts=snap.ts, date=datetime.fromtimestamp(snap.ts).strftime("%d.%m.%Y %H:%M:%S"),
                             stage=snap.stage, vin=snap.vin[-6:], codes=codes, symptoms=snap.symptoms))
    rows.sort(key=lambda row: (row["ts"], row["name"]), reverse=True)
    return rows[:max(1, min(100, limit))], skipped


def same_vehicle(before: dg.Snapshot, after: dg.Snapshot) -> None:
    if before.vin and after.vin:
        if before.vin.upper() == after.vin.upper():
            return
        raise ValueError("у снимков разные VIN")
    if not before.visit or before.visit != after.visit:
        raise ValueError("VIN не прочитан, принадлежность снимков одной машине не подтверждена")


def comparison(before: dg.Snapshot, after: dg.Snapshot) -> str:
    same_vehicle(before, after)
    if before.ts > after.ts:
        raise ValueError("снимок «до» сделан позже снимка «после»")
    lines = [f"Сравнение замеров · {before.stage} → {after.stage}"]
    for label, left, right in (("Сохранённые", before.stored, after.stored),
                               ("Ожидающие", before.pending, after.pending)):
        for status, codes in (("ушли", set(left) - set(right)), ("появились", set(right) - set(left)),
                              ("остались", set(left) & set(right))):
            if codes:
                lines.append(f"{label} · {status}: {', '.join(sorted(codes))}")
    if not any((before.stored, after.stored, before.pending, after.pending)):
        lines.append("Оба снимка без записанных кодов.")
    if before.stage != after.stage:
        lines.append("Режимы замера отличаются. Изменения показаний зависят и от режима двигателя.")
    for pid, (label, unit, _) in obd2.PIDS.items():
        a, b = before.get(pid), after.get(pid)
        if a is not None and b is not None:
            lines.append(f"{label}: {a:g} → {b:g} {unit} (Δ {b-a:+.3g})")
    return "\n".join(lines)
