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


def estimate_full(level: int, text: str, home: Optional[Path] = None, brand: str = "") -> Tuple[int, List[str], bool]:
    """-> (минуты, что понадобится, минуты из опыта мастерской)."""
    minutes = BASE.get(level, 30)
    needs: List[str] = []
    for pat, add, need in WORDS:
        if re.search(pat, text, re.IGNORECASE):
            minutes += add
            if need not in needs:
                needs.append(need)
    low = text.lower()
    for key, own in _overrides(home, brand).items():
        if key and key in low:
            return own, needs, True
    return minutes, needs, False


def estimate(level: int, text: str, home: Optional[Path] = None, brand: str = "") -> Tuple[int, List[str]]:
    """-> (минуты, что понадобится)."""
    minutes, needs, _ = estimate_full(level, text, home, brand)
    return minutes, needs


def _path(home: Path, brand: str) -> Path:
    return home / "brands" / brand / "learned" / "effort.json"


def learn(home: Path, brand: str, check: str, minutes: int) -> Tuple[int, int]:
    """Запомнить, сколько проверка заняла в этой мастерской. Среднее со старым (старое весит вдвое,
    чтобы один случайный раз не ломал план). -> (было, стало); было 0 - раньше не знали."""
    minutes = max(1, min(int(minutes), 600))
    p = _path(home, brand)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    key = check.strip().lower()
    old = int(data.get(key, 0) or 0)
    new = round((old * 2 + minutes) / 3) if old else minutes
    data[key] = new
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    return old, new


_MIN_RE = re.compile(r"(?:за|заняло|ушло|потратил\w*)\s*(?:~|около\s*)?(\d+(?:[.,]\d+)?)\s*(мин|м\b|час|ч\b)", re.IGNORECASE)


def minutes_in(text: str) -> int:
    """«нашли за 25 мин», «ушло полтора часа» не ловим, «за 1,5 ч» - да. -> минуты или 0."""
    m = _MIN_RE.search(text)
    if not m:
        return 0
    val = float(m.group(1).replace(",", "."))
    return int(round(val * 60)) if m.group(2).lower().startswith("ч") else int(round(val))


def _stems(text: str) -> set:
    return {w[:5] for w in re.findall(r"[а-яёa-z0-9]+", text.lower()) if len(w) >= 4}


def match(text: str, candidates: Sequence[str]) -> str:
    """Какая проверка из плана описана в выводе мастера: больше всего общих корней (минимум 2)."""
    have = _stems(text)
    best, score = "", (1, 0.0)
    for c in candidates:
        st = _stems(c)
        n = len(have & st)
        sc = (n, n / max(len(st), 1))              # при равенстве - та, что описана точнее
        if n >= 2 and sc > score:
            best, score = c, sc
    return best


def plan_items(top: Sequence[Tuple[str, int]], checks: Dict[str, Sequence[tuple]],
               home: Optional[Path] = None, brand: str = "", limit: int = 6) -> list:
    """-> [(ключ причины, текст проверки, минуты, что нужно)] от самого выгодного."""
    total_score = sum(max(v, 0) for _, v in top) or 1
    items = []
    for key, score in top:
        if score <= 0:
            continue
        for chk in checks.get(key, []):
            level, text = chk[0], chk[1]
            if re.search(r"\w+_test\(\)", text):
                continue
            minutes, needs, own = estimate_full(level, text, home, brand)
            items.append((minutes / max(score / total_score, 0.05), key, text, minutes, needs, own))
    items.sort(key=lambda x: x[0])
    return [i[1:] for i in items[:limit]]


def plan(top: Sequence[Tuple[str, int]], checks: Dict[str, Sequence[tuple]], names: Dict[str, str],
         home: Optional[Path] = None, brand: str = "", limit: int = 6) -> Tuple[List[str], int]:
    """Шаги ручных проверок по главным причинам, от самого выгодного: минуты / вероятность.
    -> (строки, сумма минут)."""
    lines, total = [], 0
    for i, (key, text, minutes, needs, own) in enumerate(plan_items(top, checks, home, brand, limit), 1):
        total += minutes
        extra = ", ".join(needs) if needs else "без подъёмника и разборки"
        mark = " (по опыту мастерской)" if own else ""
        lines.append(f"  {i}. [{names.get(key, key).split(' (')[0]}] {text} - ~{minutes} мин{mark}, {extra}")
    return lines, total
