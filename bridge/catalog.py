"""Каталог «какой блок на каких марках стоит».

Копится сам: из записанных процедур (у каждой - паспорт блока и марка) и из чтений service_find.
Нужен, чтобы мост подсказывал: такой же блок есть ещё на X и Y - значит там можно записать функцию,
и она подтянется сюда, или оттуда уже подтянется на эту машину.

Это только знание «железо -> марки», без команд блоку. Данных клиента (VIN, телефон) тут нет."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

from . import service_match as sm
from .brands import available_brands
from .procedures import KINDS

SOURCE_RU = {"recorded": "есть запись функции", "read": "видел на машине"}


def _path(home: Path) -> Path:
    return home / "learned" / "blocks.json"


def _key(fp: Dict[str, str]) -> str:
    """Ключ блока: корень номера у поставщика; нет - поставщик+имя системы."""
    hw = (fp.get("supplier_hw") or "").strip()
    if hw:
        return hw
    sup, name = (fp.get("supplier") or "").strip(), (fp.get("name") or "").strip()
    return f"{sup}|{name}" if (sup or name) else ""


def _load(home: Path) -> Dict[str, dict]:
    try:
        d = json.loads(_path(home).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def record(home: Path, fp: Dict[str, str], brand: str, source: str = "read", kind: str = "") -> None:
    """Запомнить, что блок fp стоит на марке brand. source: recorded (есть запись) сильнее read (видел)."""
    key = _key(fp)
    if not key or not brand:
        return
    data = _load(home)
    e = data.setdefault(key, {"supplier": "", "name": "", "kind": "", "brands": {}})
    for f in ("supplier", "name"):
        if fp.get(f) and not e.get(f):
            e[f] = fp[f]
    if kind and not e.get("kind"):
        e["kind"] = kind
    if e["brands"].get(brand) != "recorded":          # recorded не понижаем до read
        e["brands"][brand] = source
    p = _path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def where(home: Path, fp: Dict[str, str], exclude: str = "", *,
          procedures: Optional[List[Dict]] = None) -> List[Tuple[str, str]]:
    """На каких марках встречается такой же блок - из каталога и из записанных процедур.
    -> [(марка, 'есть запись функции'|'видел на машине')], без exclude. Сначала - где есть запись."""
    out: Dict[str, str] = {}
    key = _key(fp)
    if key:
        for b, src in _load(home).get(key, {}).get("brands", {}).items():
            out[b] = src
    for pr in sm._procedures(home) if procedures is None else procedures:
        cfp = pr["module_id"] if "supplier" in (pr["module_id"] or {}) else sm.fingerprint(pr["module_id"])
        if sm.score(fp, cfp) >= 100:
            out[pr["brand"]] = "recorded"
    out.pop(exclude, None)
    order = {"recorded": 0, "read": 1}
    return [(b, SOURCE_RU.get(s, s)) for b, s in
            sorted(out.items(), key=lambda kv: (order.get(kv[1], 9), kv[0]))]


def summary(home: Path, system: str = "") -> List[dict]:
    """Весь каталог блоков: [{supplier, name, hw, kind, brands:[(марка,источник)...]}]. Для показа."""
    rows = []
    for key, e in _load(home).items():
        if system and e.get("kind") and e["kind"] != system:
            continue
        brands = sorted((b, SOURCE_RU.get(s, s)) for b, s in e.get("brands", {}).items())
        rows.append({"supplier": e.get("supplier", ""), "name": e.get("name", ""),
                     "hw": key if "|" not in key else "", "kind": e.get("kind", ""), "brands": brands})
    rows.sort(key=lambda r: (-len(r["brands"]), r["supplier"]))
    for path in sorted((home / "brands").glob("*/block_references.json")):
        for ref in json.loads(path.read_text(encoding="utf-8")):
            if not system or ref["kind"] == system:
                labels = [f"опубликованный скан, ПО {ref['sw']}", ref.get("dataset"), ref.get("scope")]
                sources = " · ".join(filter(None, (ref["source"], ref.get("corroboration"))))
                rows.append({"hw": ref["hw"], "supplier": "", "name": ref["name"], "kind": ref["kind"],
                             "brands": [(path.parent.name, ", ".join(filter(None, labels)) + " — " + sources)]})
    for path in sorted((home / "brands").glob("*/modules.json")):
        for module in json.loads(path.read_text(encoding="utf-8")).get("modules", []):
            kind = module.get("system", "")
            if module.get("part") and (not system or kind == system):
                labels = ["паспорт из словаря, ПО " + (module.get("sw") or "?"), module.get("scope")]
                rows.append({"hw": module["part"], "supplier": module.get("supplier", ""),
                             "name": module["name"], "kind": kind,
                             "brands": [(path.parent.name, ", ".join(filter(None, labels)))]})
    return rows


def shared_for_review(home: Path, system: str = "") -> List[str]:
    """Строки каталога из паспортов поступивших процедур в learned/shared."""
    rows = []
    for path in sorted((home / "brands").glob("*/learned/shared/*.json")):
        try:
            proc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(proc, dict) or not isinstance(proc.get("steps"), list) or not proc["steps"]:
            continue
        kind = proc.get("kind", "")
        if not isinstance(kind, str) or (system and kind.strip().lower() != system):
            continue
        passport = proc.get("module_id")
        if not isinstance(passport, dict):
            continue
        fields = []
        for value, label in ((passport.get("supplier") or passport.get("supplier_id"), ""),
                             (passport.get("supplier_hw"), "№ "), (passport.get("supplier_sw"), "ПО "),
                             (passport.get("oem_part"), "OEM "),
                             (passport.get("name") or passport.get("system_name"), "")):
            if isinstance(value, str) and value.strip():
                fields.append(label + " ".join(value.split()))
        if fields:
            if kind.strip():
                fields.append("[" + " ".join(kind.split()) + "]")
            rows.append(f"  {' · '.join(fields)} — {path.relative_to(home).as_posix()}")
    return rows


class Observation(NamedTuple):
    brand: str
    supplier: str
    hw: str
    kind: str


def _observations(home, rows):
    brands = set(available_brands(home))
    suppliers = {name for name, _ in sm.SUPPLIERS}
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        values = [row.get(k, "") for k in Observation._fields]
        if not all(isinstance(v, str) for v in values):
            continue
        obs = Observation(*values)
        if obs.brand not in brands or obs.supplier not in suppliers or (obs.kind and obs.kind not in KINDS):
            continue
        # F192 хранится без разделителей. Исключаем свободный текст, VIN и номера телефонов.
        if not re.fullmatch(r"[A-Z0-9]+", obs.hw) or not re.search(r"[0-9]", obs.hw):
            continue
        if re.search(r"[A-HJ-NPR-Z0-9]{17}|[78][0-9]{10}", obs.hw) or re.fullmatch(r"[0-9]{11,15}", obs.hw):
            continue
        seen.add(obs)
    return sorted(seen)


def export_observations(home: Path) -> List[dict]:
    rows = []
    for hw, entry in _load(home).items():
        if not isinstance(entry, dict) or not isinstance(entry.get("brands"), dict):
            continue
        for brand, source in entry["brands"].items():
            if source in ("read", "recorded"):
                rows.append(dict(brand=brand, hw=hw, supplier=entry.get("supplier"), kind=entry.get("kind", "")))
    return [obs._asdict() for obs in _observations(home, rows)]


def _received_path(home: Path) -> Path:
    return home / "learned" / "shared_blocks.sqlite3"


def import_observations(home: Path, rows) -> int:
    observations = _observations(home, rows) if isinstance(rows, list) else []
    if not observations:
        return 0
    path = _received_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS blocks (
            brand TEXT, supplier TEXT, hw TEXT, kind TEXT, PRIMARY KEY (brand, supplier, hw, kind))""")
        db.executemany("INSERT OR IGNORE INTO blocks (brand, supplier, hw, kind) VALUES (?, ?, ?, ?)", observations)
        return db.total_changes


def received_observations(home: Path, system: str = "") -> List[Observation]:
    path = _received_path(home)
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='blocks'").fetchone():
            return []  # Первый импорт ещё создаёт каталог.
        rows = db.execute("""SELECT brand, supplier, hw, kind FROM blocks
                             WHERE ? = '' OR kind = ? ORDER BY supplier, hw, brand, kind""", (system, system))
        return [Observation(*row) for row in rows]
