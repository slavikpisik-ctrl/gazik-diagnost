"""Подбор сервисной функции по паспорту блока, а не по шильдику марки.

Идея: EPB (или дроссель, сажевик...) на редкой машине - это почти всегда покупной блок
Bosch / Continental-ATE / TRW-ZF / Mando / Hitachi, который стоит и на обычных машинах, где
функция уже записана. OEM-номер детали (F187) у каждой марки свой и для подбора не годится.
А номер блока у ПОСТАВЩИКА (F192 systemSupplierECUHardwareNumber) опознаёт сам физический блок -
по нему и ищем процедуру среди всех марок.

Безопасность: это только ПОИСК уже записанной, проверенной процедуры для такого же блока.
Мост не придумывает команды тормозному блоку и не подбирает ключ 27 - это в других местах."""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional

# Стандартные DID опознания (ISO 14229). Читаем best-effort - что блок отдаст.
IDENT_DIDS: Dict[int, str] = {
    0xF187: "oem_part",       # номер запчасти у автопроизводителя (брендовый)
    0xF192: "supplier_hw",    # номер железа у поставщика
    0xF189: "oem_sw",         # версия ПО у автопроизводителя
    0xF18A: "supplier_id",    # кто поставщик (код/текст)
    0xF191: "oem_hw",         # номер железа у автопроизводителя
    0xF193: "supplier_hw_ver",
    0xF194: "supplier_sw",    # номер ПО у поставщика
    0xF195: "supplier_sw_ver",
    0xF197: "system_name",    # имя системы ("EPB", "Parking Brake"...)
}

# Поставщик по коду F18A или по словам в номерах/имени. Открытое знание, расширяется.
SUPPLIERS: List[tuple] = [
    ("Bosch", r"\bbosch\b|^0 ?26[0-9]|^0 ?265|^0 ?263|robert bosch"),
    ("Continental/ATE", r"\bate\b|continental|\bvdo\b|temic|a2c[0-9]"),
    ("TRW/ZF", r"\btrw\b|\bzf\b|lucas"),
    ("Mando", r"\bmando\b"),
    ("Hitachi", r"hitachi|\bunisia\b"),
    ("Denso", r"\bdenso\b"),
    ("Valeo", r"\bvaleo\b"),
    ("Delphi", r"\bdelphi\b|\baptiv\b"),
    ("Mobis", r"mobis|\bhksl\b"),
    ("Hella", r"\bhella\b"),
]


def supplier_of(ids: Dict[str, str]) -> str:
    """Поставщик блока по полям опознания. '' - не понятно."""
    hay = " ".join(str(v) for v in ids.values()).lower()
    for name, pat in SUPPLIERS:
        if re.search(pat, hay):
            return name
    sid = str(ids.get("supplier_id", "")).strip()
    return sid if 1 < len(sid) <= 24 else ""


def _hw_root(num: str) -> str:
    """Корень номера железа: без пробелов, в верхнем регистре, без хвоста ревизии.
    '0 265 956 123 AB' / '0265956123' -> '0265956123'."""
    s = re.sub(r"[^0-9A-Za-z]", "", str(num)).upper()
    s = re.sub(r"[A-Z]{1,3}$", "", s)          # буквенный суффикс ревизии в конце
    return s


def fingerprint(ids: Dict[str, str]) -> Dict[str, str]:
    """Ключ семейства и полный паспорт для проверки совместимости."""
    return {
        "supplier": supplier_of(ids),
        "supplier_hw": _hw_root(ids.get("supplier_hw", "")),
        "supplier_sw": _hw_root(ids.get("supplier_sw", "")),
        "supplier_hw_full": str(ids.get("supplier_hw") or "").strip(),
        "supplier_hw_ver": str(ids.get("supplier_hw_ver") or "").strip(),
        "supplier_sw_full": str(ids.get("supplier_sw") or "").strip(),
        "supplier_sw_ver": str(ids.get("supplier_sw_ver") or "").strip(),
        "name": str(ids.get("system_name", "")).strip(),
        "oem_part": str(ids.get("oem_part", "")).strip(),
        "oem_hw": str(ids.get("oem_hw") or "").strip(),
        "oem_sw": str(ids.get("oem_sw") or "").strip(),
    }


def passport_text(ids: Dict[str, str]) -> str:
    """Поля, сохранённые со сканером. В старых записях может быть только корень номера."""
    fp = fingerprint(ids) if "supplier_id" in ids or "system_name" in ids else ids
    fields = [("поставщик", fp.get("supplier")), ("номер OEM", fp.get("oem_part")),
              ("железо OEM", fp.get("oem_hw")), ("ПО OEM", fp.get("oem_sw"))]
    for key, title in (("supplier_hw", "железа"), ("supplier_sw", "ПО")):
        full = fp.get(key + "_full")
        fields.append((("номер " if full else "основа номера ") + title, full or fp.get(key)))
        fields.append(("версия " + title, fp.get(key + "_ver")))
    values = ", ".join(f"{title} {value}" for title, value in fields if value)
    return "Паспорт в записи — " + (values or "нет данных") + "."


def score(target: Dict[str, str], cand: Dict[str, str]) -> int:
    """Насколько блок процедуры совпадает с блоком на машине. 0 - мимо."""
    if not target or not cand:
        return 0
    s = 0
    th, ch = target.get("supplier_hw", ""), cand.get("supplier_hw", "")
    if th and ch:
        if th == ch:
            s += 100                           # тот же физический блок у поставщика
        elif len(th) >= 6 and (th[:7] == ch[:7]):
            s += 60                            # то же семейство блоков
    tsw, csw = target.get("supplier_sw", ""), cand.get("supplier_sw", "")
    if tsw and tsw == csw:
        s += 20
    tsup, csup = target.get("supplier", ""), cand.get("supplier", "")
    if tsup and tsup == csup:
        s += 25
    if s == 0 and tsup and csup and tsup != csup:
        return 0                               # разные поставщики и нет совпадения железа
    if not th or th != ch:                      # совпадения ПО и поставщика не заменяют номер железа
        return min(s, RUN_MIN - 1)
    return s


RUN_MIN = 100     # запускать можно только на «том же блоке» (тот же номер железа у поставщика)
SHOW_MIN = 60     # «то же семейство» - показать для сведения, без запуска; ниже - не показывать

# стояночный тормоз: что делает запись - разводит (сервисный режим) или сводит (рабочий режим)
OPEN_WORDS = ("развест", "разведи", "развод", "разжат", "отвест", "сервисн", "замен колод", "open", "release",
              "service mode", "service position", "maintenance")
CLOSE_WORDS = ("свест", "сведи", "свод", "рабоч", "закрыт", "close", "apply", "normal mode", "exit service",
               "калибров", "возврат порш", "вернуть порш")
MODE_WORDS = {"сервисн", "замен колод", "service mode", "service position", "maintenance"}
MODE_TAIL = r"\b(?:[\s-]+[\w-]+){0,4}[\s-]+(?:service|maintenance)\b"
MODE_EXIT = re.compile(r"\b(?:exit|leave|deactivate|end)" + MODE_TAIL)
MODE_ENTRY = re.compile(r"\b(?:enter|enable|activate|start)" + MODE_TAIL)


def epb_direction(text: str) -> str:
    """По названию и словам шагов записи: open (развести), close (свести), both, или '' - не понять.
    Завершающие шаги («вернуть блок в обычную сессию») сюда не передавать."""
    low = (text or "").lower()
    leaving = "из сервис" in low or bool(MODE_EXIT.search(low))
    opn = bool(MODE_ENTRY.search(low)) or any(w in low for w in OPEN_WORDS if not (leaving and w in MODE_WORDS))
    cls = leaving or any(w in low for w in CLOSE_WORDS)
    if opn and cls:
        return "both"
    return "open" if opn else "close" if cls else ""


def confidence(s: int) -> str:
    if s >= 100:
        return "тот же блок"
    if s >= 60:
        return "то же семейство блоков"
    if s >= 25:
        return "тот же поставщик"
    return "слабое совпадение"


@lru_cache(maxsize=256)
def _record_summary(path: Path, mtime_ns: int, size: int, inode: int) -> Optional[Dict]:
    """Кэшируем данные для поиска. Саму процедуру перед выполнением читает procedures.load."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not raw.get("steps") or raw.get("blocked"):
        return None
    title = raw.get("title", path.stem)
    says = [str(step.get("say", "")) for step in raw["steps"] if isinstance(step, dict)]
    return {"brand": path.parent.parent.name, "name": path.stem, "title": title,
            "kind": raw.get("kind", ""), "status": raw.get("status", "learned"),
            "module": raw.get("module", ""), "module_id": raw.get("module_id") or {},
            "words": " ".join([str(title), path.stem.replace("_", " ")] + says)}


def _procedures(home: Path) -> List[Dict]:
    """Все записанные процедуры всех марок с паспортом блока (module_id)."""
    out = []
    root = home / "brands"
    for learned in sorted(root.glob("*/learned")) if root.is_dir() else []:
        for p in sorted(learned.glob("*.json")):
            try:
                stat = p.stat()
                record = _record_summary(p, stat.st_mtime_ns, stat.st_size, stat.st_ino)
            except (OSError, ValueError):
                continue
            if record is not None:
                out.append(record)
    return out


def _epb_difference(target: Dict[str, str], candidate: Dict[str, str]) -> str:
    fields = [("supplier_hw_full", "номер железа"), ("supplier_hw_ver", "ревизия железа"),
              ("supplier_sw_full", "номер ПО"), ("supplier_sw_ver", "версия ПО")]
    target_part, candidate_part = ("".join(str(fp.get("oem_part") or "").upper().split())
                                   for fp in (target, candidate))
    if target_part and target_part == candidate_part:
        fields.extend((("oem_hw", "железо OEM"), ("oem_sw", "версия ПО OEM")))
    for key, label in fields:
        left, right = ("".join(str(item.get(key) or "").upper().split()) for item in (target, candidate))
        if left and right and left != right:
            return f"отличается {label}"
    return ""


def match(home: Path, target: Dict[str, str], kind: str = "", exclude_brand: str = "",
          limit: int = 5, direction: str = "", *, procedures: Optional[List[Dict]] = None) -> List[Dict]:
    """Процедуры (любой марки) для такого же блока, что на машине. Сначала - лучшее совпадение.
    kind - вид функции (epb, dpf...). direction - отдельное движение EPB, по нему отбираем до лимита."""
    found = []
    tfp = target if "supplier" in target else fingerprint(target)
    for pr in _procedures(home) if procedures is None else procedures:
        if kind and pr["kind"] and pr["kind"] != kind:
            continue
        if direction and (pr["kind"] != "epb" or epb_direction(pr["words"]) != direction):
            continue
        if exclude_brand and pr["brand"] == exclude_brand:
            continue
        cfp = pr["module_id"] if "supplier" in (pr["module_id"] or {}) else fingerprint(pr["module_id"])
        s = score(tfp, cfp)
        if s <= 0:
            continue
        difference = _epb_difference(tfp, cfp) if (kind == "epb" or pr["kind"] == "epb") and s >= RUN_MIN else ""
        if difference:
            s = RUN_MIN - 1
        found.append({**pr, "score": s, "why": difference or confidence(s), "fp": cfp})
    found.sort(key=lambda x: (-x["score"], x["status"] != "verified"))
    return found[:limit]
