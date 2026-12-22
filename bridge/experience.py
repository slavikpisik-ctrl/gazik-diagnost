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
    known = signal_support(prev)
    if known:
        ok = sum(1 for v in known.values() if v)
        bits.append(f"база сигналов: блоки отвечали на {ok} запросов из {len(known)}")
    text = "; ".join(bits) + "."
    if prev.get("notes"):
        text += " Прошлые выводы: " + " | ".join(n["text"] for n in prev["notes"][-3:])
    return text


def note(home: Path, vin: str, text: str) -> None:
    rec = load(home, vin)
    rec.setdefault("notes", []).append({"t": time.time(), "text": text.strip()})
    save(home, rec)


def brand_note(home: Path, brand: str, text: str, about: str = "", source: str = "") -> Path:
    """Общий вывод по марке. source - ссылка, если вывод не с машины, а из открытых источников
    (форум, бортжурнал, статья): такие выводы помечаются «не проверено», пока не подтвердятся."""
    p = home / "brands" / brand.strip().lower() / "learned" / "notes.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {"t": time.strftime("%Y-%m-%d"), "about": about.strip(), "text": text.strip()}
    found = codes_in(text)
    if found:
        rec["codes"] = found
    if source.strip():
        rec["source"] = source.strip()
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return p


_DTC_RE = __import__("re").compile(r"\b([PBCU][0-9][0-9A-F]{3})\b")


def codes_in(text: str) -> List[str]:
    """Коды ошибок, упомянутые в тексте вывода (P17BF, P0700, U3003...)."""
    return sorted({m.upper() for m in _DTC_RE.findall(text or "")})


def notes_for_codes(home: Path, brand: str, codes: List[str], limit: int = 4) -> List[Dict]:
    """Выводы марки, где упомянут хотя бы один из кодов машины. Сначала - у кого совпало больше
    кодов. codes - коды с машины (P0171, P17BF...)."""
    want = {c.upper() for c in codes}
    if not want or not brand:
        return []
    scored = []
    for n in brand_notes(home, brand, limit=10000):
        hit = want & set(n.get("codes", []) or codes_in(n.get("text", "")))
        if hit:
            scored.append((len(hit), n))
    scored.sort(key=lambda x: -x[0])
    return [n for _, n in scored[:limit]]


def note_text(n: Dict) -> str:
    """Текст вывода для показа: выводы из открытых источников - с пометкой и ссылкой."""
    if n.get("source"):
        return f"{n.get('text', '')} (из открытых источников, не проверено: {n['source']})"
    return n.get("text", "")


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


def signal_support(record: Dict) -> Dict[str, bool]:
    # Старые отметки «нет» могли возникнуть после таймаута или потери связи.
    refused = set(record.get("signal_refusals", []))
    return {key: value for key, value in record.get("support", {}).items()
            if value is True or (value is False and key in refused)}


def remember_support(home: Path, vin: Optional[str], results: Dict[str, bool]) -> None:
    if not vin or not results:
        return
    rec = load(home, vin)
    rec["support"] = {**signal_support(rec), **results}
    rec["signal_refusals"] = sorted(key for key, value in rec["support"].items() if value is False)
    save(home, rec)


def support(home: Path, vin: Optional[str]) -> Dict[str, bool]:
    return signal_support(load(home, vin)) if vin else {}


def cars(home: Path) -> List[Dict]:
    out = []
    for p in sorted(garage(home).glob("*.json")) if garage(home).is_dir() else []:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(out, key=lambda r: -r.get("last", 0))


# --- случаи: жалоба + коды -> что помогло -------------------------------------------
def _stems(text: str) -> set:
    import re
    return {w[:5] for w in re.findall(r"[а-яёa-z0-9]+", (text or "").lower()) if len(w) > 3}


def add_case(home: Path, vin: str, symptoms: str, codes: List[str]) -> None:
    """Разбор на машине: запомнить жалобу и коды (результат допишет case_note)."""
    rec = load(home, vin)
    cases = rec.setdefault("cases", [])
    now = time.time()
    if cases and now - cases[-1].get("t", 0) < 6 * 3600 and not cases[-1].get("result"):
        cur = cases[-1]                               # та же работа: дополняем
        cur["symptoms"] = symptoms or cur.get("symptoms", "")
        cur["codes"] = sorted(set(cur.get("codes", [])) | set(codes))
    else:
        cases.append({"t": now, "symptoms": symptoms, "codes": sorted(set(codes))})
    save(home, rec)


def close_case(home: Path, vin: str, result: str, plan: Optional[List[str]] = None, found: str = "") -> None:
    """Итог случая. plan - проверки последнего плана, found - на какой из них нашли: если машина
    вернётся с тем же, мост скажет, что тогда не проверяли."""
    rec = load(home, vin)
    cases = rec.get("cases") or []
    if cases and not cases[-1].get("result"):
        cases[-1]["result"] = result.strip()
        if plan:
            cases[-1]["plan"] = list(plan)[:8]
        if found:
            cases[-1]["found"] = found
        save(home, rec)


def repeats(home: Path, vin: str, symptoms: str, codes: List[str], days: int = 400,
            limit: int = 2) -> List[Dict]:
    """Та же машина уже была с тем же: закрытые случаи этой машины, где совпали коды или 2+ слова
    жалобы (не старше days). Новые - первыми. Каждый: when, symptoms, codes, result, skipped
    (проверки плана после той, на которой нашли - их тогда не делали)."""
    if not vin:
        return []
    want_codes, want_words = set(codes), _stems(symptoms)
    now = time.time()
    out = []
    for c in reversed(load(home, vin).get("cases", [])):
        if not c.get("result") or now - c.get("t", now) > days * 86400:
            continue
        same_codes = want_codes & set(c.get("codes", []))
        same_words = want_words & _stems(c.get("symptoms", ""))
        if not same_codes and len(same_words) < 2:
            continue
        plan, found = c.get("plan", []), c.get("found", "")
        skipped = plan[plan.index(found) + 1:] if found in plan else []
        out.append({"when": c.get("t", 0), "symptoms": c.get("symptoms", ""), "codes": sorted(same_codes),
                    "result": c["result"], "skipped": skipped})
        if len(out) >= limit:
            break
    return out


def similar(home: Path, brand: str, codes: List[str], symptoms: str, exclude_vin: str = "",
            limit: int = 3) -> List[Dict]:
    """Похожие случаи на других машинах (той же марки - выше): совпали коды или слова жалобы,
    и известно, что помогло."""
    want_codes, want_words = set(codes), _stems(symptoms)
    found = []
    for rec in cars(home):
        if exclude_vin and rec.get("vin") == exclude_vin.upper():
            continue
        for c in rec.get("cases", []):
            if not c.get("result"):
                continue
            score = 3 * len(want_codes & set(c.get("codes", []))) + len(want_words & _stems(c.get("symptoms", "")))
            if score <= 0:
                continue
            if brand and rec.get("brand") == brand:
                score += 2
            found.append({"score": score, "vin10": rec.get("vin", "")[:10], "brand": rec.get("brand", ""),
                          "symptoms": c.get("symptoms", ""), "codes": c.get("codes", []), "result": c["result"]})
    return sorted(found, key=lambda f: -f["score"])[:limit]
