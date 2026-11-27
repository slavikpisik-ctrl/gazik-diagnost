"""Сколько стоит проверка: время, подъёмник, разборка, инструмент - для плана «от дешёвого к дорогому».

Оценка - по уровню проверки в разборе (1 - просто, 2 - с прибором, 3 - разборка) и по словам в её
описании. Это ориентир для порядка шагов, а не норма-час: мастер правит своими цифрами
(brands/<марка>/learned/effort.json: {"кусок текста проверки": минуты})."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

BASE = {1: 10, 2: 30, 3: 60}
WORDS: List[Tuple[str, int, str]] = [
    # (корень слова, +минут, что понадобится)
    (r"подъ[её]мник|снизу|днищ|выпуск|катализ|глушител", 15, "подъёмник"),
    (r"снять|разобр|разбор|демонтаж|клапанн\w* крышк|поддон", 30, "разборка"),
    (r"компресси|эндоскоп", 20, "компрессометр / эндоскоп"),
    (r"манометр|давлени\w* топлив", 15, "манометр"),
    (r"дымогенер|дым ", 10, "дымогенератор"),
    (r"осциллограф|форм\w* сигнал", 15, "осциллограф"),
    (r"мультиметр|сопротивлен|питание|масса|проводк", 10, "мультиметр"),
    (r"заезд|поездк|дорог|в движении", 10, "заезд"),
    (r"форсун", 20, "стенд / снятие форсунок"),
    (r"ГРМ|цеп[ьи]|ремн\w* ГРМ|метк", 40, "разборка ГРМ"),
]


def _overrides(home: Optional[Path], brand: str) -> Dict[str, int]:
    if home is None or not brand:
        return {}
    p = home / "brands" / brand / "learned" / "effort.json"
    try:
        return {k.lower(): int(v) for k, v in json.loads(p.read_text(encoding="utf-8")).items()}
    except (OSError, ValueError, AttributeError):
        return {}


def estimate(level: int, text: str, home: Optional[Path] = None, brand: str = "") -> Tuple[int, List[str]]:
    """-> (минуты, что понадобится)."""
    low = text.lower()
    for key, minutes in _overrides(home, brand).items():
        if key and key in low:
            return minutes, []
    minutes = BASE.get(level, 30)
    needs: List[str] = []
    for pat, add, need in WORDS:
        if re.search(pat, text, re.IGNORECASE):
            minutes += add
            if need not in needs:
                needs.append(need)
    return minutes, needs


def plan(top: Sequence[Tuple[str, int]], checks: Dict[str, Sequence[tuple]], names: Dict[str, str],
         home: Optional[Path] = None, brand: str = "", limit: int = 6) -> Tuple[List[str], int]:
    """Шаги ручных проверок по главным причинам, от самого выгодного: минуты / вероятность.
    -> (строки, сумма минут)."""
    total_score = sum(max(v, 0) for _, v in top) or 1
    items = []
    for key, score in top:
        if score <= 0:
            continue
        for chk in checks.get(key, []):
            level, text = chk[0], chk[1]
            if re.search(r"\w+_test\(\)", text):         # тест моста - уже предложен отдельно
                continue
            minutes, needs = estimate(level, text, home, brand)
            share = score / total_score
            items.append((minutes / max(share, 0.05), key, text, minutes, needs, chk[2] if len(chk) > 2 else ""))
    items.sort(key=lambda x: x[0])
    lines, total = [], 0
    for i, (_, key, text, minutes, needs, ok) in enumerate(items[:limit], 1):
        total += minutes
        extra = ", ".join(needs) if needs else "без подъёмника и разборки"
        lines.append(f"  {i}. [{names.get(key, key).split(' (')[0]}] {text} - ~{minutes} мин, {extra}")
    return lines, total
