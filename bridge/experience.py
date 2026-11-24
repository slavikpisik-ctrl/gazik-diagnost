"""Опыт машин: мост запоминает каждую машину и выводы по ней, чтобы с каждым подключением
работать быстрее и точнее.

logs/garage/<VIN>.json - одна машина (VIN клиента - только локально, в общий репозиторий не идёт):
  сколько раз подключались, чем (адаптер, протокол), марка и модель, какие запросы базы сигналов
  блок поддерживает (в следующий раз - только они), выводы диагноста и что помогло.
brands/<марка>/learned/notes.jsonl - общие выводы по марке/мотору без VIN (едут в обновления).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Dict, List, Optional


def garage(home: Path) -> Path:
    return home / "logs" / "garage"


def _path(home: Path, vin: str) -> Path:
    safe = "".join(ch for ch in vin.upper() if ch.isalnum())[:17] or "unknown"
    return garage(home) / f"{safe}.json"


def load(home: Path, vin: str) -> Dict:
    p = _path(home, vin)
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {"vin": vin.upper(), "visits": 0, "notes": [], "support": {}}


def save(home: Path, rec: Dict) -> None:
    p = _path(home, rec["vin"])
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def seen(home: Path, vin: str, **facts) -> Dict:
    """Машина на связи: +1 визит (не чаще раза в час), обновить факты. Возвращает прошлую запись."""
    rec = load(home, vin)
    before = json.loads(json.dumps(rec))
    now = time.time()
    if now - rec.get("last", 0) > 3600:
        rec["visits"] = rec.get("visits", 0) + 1
        rec.setdefault("first", now)
    rec["last"] = now
    for k, v in facts.items():
        if v:
            rec[k] = v
    save(home, rec)
    return before


def known_text(prev: Dict) -> str:
    if not prev.get("visits"):
        return ""
    when = time.strftime("%d.%m.%Y", time.localtime(prev.get("last", 0)))
    bits = [f"Знакомая машина: была {prev['visits']} раз(а), последний - {when}"]
    if prev.get("adapter"):
        bits.append(f"связь тогда: {prev['adapter']}")
    if prev.get("support"):
        ok = sum(1 for v in prev["support"].values() if v)
        bits.append(f"база сигналов: блоки отвечали на {ok} запросов из {len(prev['support'])}")
    text = "; ".join(bits) + "."
    if prev.get("notes"):
        text += " Прошлые выводы: " + " | ".join(n["text"] for n in prev["notes"][-3:])
    return text


def note(home: Path, vin: str, text: str) -> None:
    rec = load(home, vin)
    rec.setdefault("notes", []).append({"t": time.time(), "text": text.strip()})
    save(home, rec)


def brand_note(home: Path, brand: str, text: str, about: str = "") -> Path:
    p = home / "brands" / brand.strip().lower() / "learned" / "notes.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"t": time.strftime("%Y-%m-%d"), "about": about.strip(), "text": text.strip()},
                            ensure_ascii=False) + "\n")
    return p


def brand_notes(home: Path, brand: str, about: str = "", limit: int = 10) -> List[Dict]:
    p = home / "brands" / brand.strip().lower() / "learned" / "notes.jsonl"
    if not p.is_file():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    if about.strip():
        key = about.strip().lower()
        rows = [r for r in rows if key in (r.get("about", "") + " " + r.get("text", "")).lower()]
    return rows[-limit:]


def remember_support(home: Path, vin: Optional[str], results: Dict[str, bool]) -> None:
    if not vin:
        return
    rec = load(home, vin)
    rec.setdefault("support", {}).update(results)
    save(home, rec)


def support(home: Path, vin: Optional[str]) -> Dict[str, bool]:
    return load(home, vin).get("support", {}) if vin else {}


def cars(home: Path) -> List[Dict]:
    out = []
    for p in sorted(garage(home).glob("*.json")) if garage(home).is_dir() else []:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: -r.get("last", 0))
