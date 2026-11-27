"""Что известно о машине по VIN - без вопросов мастеру.

- Год модели - 10-й знак (ISO 3779 / 49 CFR 565): A-Y без I, O, Q, U, Z, потом 1-9, цикл 30 лет.
  У части европейских машин (Mercedes и др.) 10-й знак не обязан быть годом - тогда год «(?)».
- Мотор - из опыта: первые 8 знаков VIN (производитель + описание модели; у Kia/Hyundai 8-й знак -
  прямо код мотора) -> какой мотор и объём были у прошлых машин с таким началом. Мастер один раз
  говорит («D4EA 2.0 дизель») - дальше мост знает сам. Хранится в словаре марки, без полного VIN.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List, Optional

YEAR_CODES = "ABCDEFGHJKLMNPRSTVWXY123456789"           # 1980..2009, затем по кругу 2010..2039
NO_YEAR_WMI = ("WDB", "WDD", "WDC", "WDF", "W1K", "W1N", "W1V")   # у европейских Mercedes 10-й знак - не год


def model_year(vin: Optional[str], now_year: Optional[int] = None) -> Optional[int]:
    if not vin or len(vin) != 17:
        return None
    vin = vin.upper()
    c = vin[9]
    if c not in YEAR_CODES:
        return None
    idx = YEAR_CODES.index(c)
    old, new = 1980 + idx, 2010 + idx
    now = now_year or time.localtime().tm_year
    if vin[0] in "12345" and vin[6].isdigit():               # Северная Америка: 7-й знак цифра - старый цикл
        return old
    return new if new <= now + 1 else old


def _path(home: Path, folder: str) -> Path:
    return home / "brands" / folder.strip().lower() / "learned" / "vin_engines.json"


def _load(home: Path, folder: str) -> Dict[str, List[dict]]:
    p = _path(home, folder)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remember(home: Path, folder: str, vin: str, engine: str = "", disp_l: float = 0.0, fuel: str = "") -> dict:
    """Запомнить мотор для начала VIN (8 знаков). Совпало с прошлым - +1 к счёту."""
    if not folder or not vin or len(vin) < 8:
        raise ValueError("нужны марка (словарь) и VIN")
    key = vin[:8].upper()
    data = _load(home, folder)
    rows = data.setdefault(key, [])
    engine, fuel = engine.strip().upper(), fuel.strip().lower()
    for r in rows:
        if (r.get("engine") or "") == engine and abs(float(r.get("disp_l") or 0) - disp_l) < 0.05:
            r["n"] = int(r.get("n", 1)) + 1
            if fuel:
                r["fuel"] = fuel
            r["t"] = time.strftime("%Y-%m-%d")
            break
    else:
        rows.append({"engine": engine, "disp_l": round(disp_l, 2), "fuel": fuel, "n": 1,
                     "t": time.strftime("%Y-%m-%d")})
    p = _path(home, folder)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    return max(rows, key=lambda r: r.get("n", 1))


def lookup(home: Path, folder: str, vin: Optional[str]) -> List[dict]:
    """Моторы прошлых машин с таким же началом VIN, самый частый первым."""
    if not folder or not vin or len(vin) < 8:
        return []
    return sorted(_load(home, folder).get(vin[:8].upper(), []), key=lambda r: -int(r.get("n", 1)))


def text(home: Path, folder: str, vin: Optional[str]) -> str:
    """Строка для отчёта: год и мотор (если знаем)."""
    parts = []
    y = model_year(vin)
    if y:
        q = " (?)" if vin and vin[:3].upper() in NO_YEAR_WMI else ""
        parts.append(f"год модели {y}{q}")
    rows = lookup(home, folder, vin)
    if rows:
        best = rows[0]
        eng = " ".join(x for x in (best.get("engine"), f"{best['disp_l']:g} л" if best.get("disp_l") else "",
                                   {"diesel": "дизель", "petrol": "бензин", "gasoline": "бензин"}.get(
                                       best.get("fuel", ""), best.get("fuel", ""))) if x)
        how = f"по {best.get('n', 1)} прошлым машинам с таким началом VIN"
        if len(rows) > 1:
            how += "; бывало и: " + ", ".join(r.get("engine") or f"{r.get('disp_l')} л" for r in rows[1:3])
        parts.append(f"мотор {eng} ({how})")
    return ", ".join(parts)
