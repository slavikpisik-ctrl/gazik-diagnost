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
from pathlib import Path
from typing import Dict, List, Optional

# Стандартные DID опознания (ISO 14229). Читаем best-effort - что блок отдаст.
IDENT_DIDS: Dict[int, str] = {
    0xF187: "oem_part",       # номер запчасти у автопроизводителя (брендовый)
    0xF189: "oem_sw",         # версия ПО у автопроизводителя
    0xF18A: "supplier_id",    # кто поставщик (код/текст)
    0xF191: "oem_hw",         # номер железа у автопроизводителя
    0xF192: "supplier_hw",    # номер железа у поставщика  <- главное для подбора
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
    """Паспорт блока для подбора: поставщик, корень номера у поставщика, имя системы."""
    return {
        "supplier": supplier_of(ids),
        "supplier_hw": _hw_root(ids.get("supplier_hw", "")),
        "supplier_sw": _hw_root(ids.get("supplier_sw", "")),
        "name": str(ids.get("system_name", "")).strip(),
        "oem_part": str(ids.get("oem_part", "")).strip(),
    }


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
    return s


def confidence(s: int) -> str:
    if s >= 100:
        return "тот же блок"
    if s >= 60:
        return "то же семейство блоков"
    if s >= 25:
        return "тот же поставщик"
    return "слабое совпадение"


def _procedures(home: Path) -> List[Dict]:
    """Все записанные процедуры всех марок с паспортом блока (module_id)."""
    out = []
    root = home / "brands"
    for learned in sorted(root.glob("*/learned")) if root.is_dir() else []:
        brand = learned.parent.name
        for p in sorted(learned.glob("*.json")):
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict) or not raw.get("steps"):
                continue
            out.append({"brand": brand, "name": p.stem, "title": raw.get("title", p.stem),
                        "kind": raw.get("kind", ""), "status": raw.get("status", "learned"),
                        "module": raw.get("module", ""), "module_id": raw.get("module_id") or {}})
    return out


def match(home: Path, target: Dict[str, str], kind: str = "", exclude_brand: str = "",
          limit: int = 5) -> List[Dict]:
    """Процедуры (любой марки) для такого же блока, что на машине. Сначала - лучшее совпадение.
    kind - вид функции (epb, dpf...), чтобы не подсунуть дроссель вместо тормоза."""
    found = []
    tfp = target if "supplier" in target else fingerprint(target)
    for pr in _procedures(home):
        if kind and pr["kind"] and pr["kind"] != kind:
            continue
        if exclude_brand and pr["brand"] == exclude_brand:
            continue
        cfp = pr["module_id"] if "supplier" in (pr["module_id"] or {}) else fingerprint(pr["module_id"])
        s = score(tfp, cfp)
        if s <= 0:
            continue
        found.append({**pr, "score": s, "why": confidence(s), "fp": cfp})
    found.sort(key=lambda x: (-x["score"], x["status"] != "verified"))
    return found[:limit]


# Жалоба мастера словами -> вид сервисной функции (1.36). Чтобы не помнить имена system:
# «не развести колодки», «не идёт регенерация сажевика», «после чистки дросселя плавают обороты».
SYSTEM_PHRASES: List[tuple] = [
    ("epb", r"колод|суппорт|ручник|стояноч|\bepb\b|parking|электроручн|ручной тормоз|"
            r"развест|развед|не отпуска.*тормоз"),
    ("dpf", r"сажев|\bdpf\b|\bfap\b|\bgpf\b|регенер|прожиг|сажа|particulate"),
    ("throttle", r"дроссел|throttle|заслонк|плава.* оборот.*чистк|чистк.*дроссел|после чистки"),
    ("injector", r"форсун|inject|\bima\b|коды форсунок|кодировк.*форсун"),
    ("service_reset", r"сброс.*сервис|сервисн.*интервал|межсервис|\bто\b.*сброс|сброс.*\bто\b|"
                      r"замен.*масл|масло.*сброс|service reset|oil reset|ключик|гаечный ключ"),
    ("adapt_reset", r"адаптац|адаптив|обучен|сброс.*адапт|\bадапт|relearn|learn"),
]


def system_from_text(text: str) -> str:
    """Вид сервисной функции по жалобе словами; '' - не похоже ни на одну.
    Уже правильное имя (epb, dpf...) возвращается как есть."""
    low = (text or "").lower().strip()
    if not low:
        return ""
    if low in {k for k, _ in SYSTEM_PHRASES}:
        return low
    for key, rx in SYSTEM_PHRASES:
        if re.search(rx, low):
            return key
    return ""
