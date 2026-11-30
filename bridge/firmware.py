"""Прошивка блока: какая версия и не правили ли её (1.32). Только чтение.

Что читаем (всё стандартное, ничего в блок не пишем):
- OBD режим 09: CALID (09 04) - номер калибровки, CVN (09 06) - контрольная сумма, которую блок
  сам считает по своей калибровке. Правка калибровки (тюнинг, «отключения») меняет CVN, а CALID
  тюнеры обычно оставляют прежним.
- UDS DID F180-F199 (ISO 14229-1): версии и номера ПО, отпечатки прошивки, дата прошивки,
  код мастерской / сканера, который шил последним, дата изготовления блока.

CVN сверяем с эталонами для того же блока и CALID из словаря марки и с наблюдениями мастерской.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

# (DID, что это) - в порядке показа
UDS_DIDS: List[Tuple[int, str]] = [
    (0xF189, "версия ПО"),
    (0xF195, "версия ПО у поставщика"),
    (0xF188, "номер ПО"),
    (0xF194, "номер ПО у поставщика"),
    (0xF181, "программа"),
    (0xF182, "калибровка (данные)"),
    (0xF180, "загрузчик"),
    (0xF184, "отпечаток прошивки программы"),
    (0xF185, "отпечаток прошивки данных"),
    (0xF183, "отпечаток загрузчика"),
    (0xF199, "дата прошивки"),
    (0xF198, "кто шил (мастерская / сканер)"),
    (0xF18B, "дата изготовления блока"),
]
DATE_DIDS = {0xF199, 0xF18B}
REFLASH_DAYS = 60          # прошивка позже изготовления блока больше чем на столько - перешивали


def _mode09_data(payloads: Sequence[bytes], pid: int, width: int, is_can: bool) -> bytes:
    rows = [p for p in payloads if len(p) >= 3 and p[:2] == bytes([0x49, pid])]
    if not rows:
        return b""
    if is_can:
        row = rows[0]
        return row[3:] if len(rows) == 1 and len(row) == 3 + row[2] * width else b""
    # На старом OBD каждый фрагмент несёт свой номер и четыре байта данных.
    rows.sort(key=lambda p: p[2])
    if any(len(p) != 7 or p[2] != i for i, p in enumerate(rows, 1)):
        return b""
    data = b"".join(p[3:] for p in rows)
    return data if len(data) % width == 0 else b""


def parse_calids(payloads: Sequence[bytes], is_can: bool = True) -> List[str]:
    """Полный набор CALID: пустая позиция лишает остальные надёжной привязки к CVN."""
    data = _mode09_data(payloads, 0x04, 16, is_can)
    ids = [_text(data[i:i + 16].strip(b"\x00 \xff")) for i in range(0, len(data), 16)]
    return ids if all(ids) else []


def parse_cvns(payloads: Sequence[bytes], is_can: bool = True) -> List[str]:
    """Ответы на 09 06 -> контрольные суммы (по 4 байта, hex)."""
    data = _mode09_data(payloads, 0x06, 4, is_can)
    return [data[i:i + 4].hex().upper() for i in range(0, len(data), 4)]


def bcd_date(raw: bytes) -> Optional[date]:
    """Дата в BCD: ГГММДД (3 байта) или ГГГГММДД (4 байта). None - не дата."""
    h = raw.hex()
    if not h.isdigit():
        return None
    try:
        if len(raw) == 3:
            year, month, day = 2000 + int(h[0:2]), int(h[2:4]), int(h[4:6])
        elif len(raw) == 4:
            year, month, day = int(h[0:4]), int(h[4:6]), int(h[6:8])
        else:
            return None
        if not 1990 <= year <= 2099:
            return None
        return date(year, month, day)
    except ValueError:
        return None


def binary_date(raw: bytes) -> Optional[date]:
    """Дата числами: год-2000, месяц, день (так пишет Changan: 18 02 17 = 23.02.2024)."""
    if len(raw) < 3:
        return None
    try:
        return date(2000 + raw[0], raw[1], raw[2]) if raw[0] < 100 else None
    except ValueError:
        return None


def date_of(raw: bytes, made: Optional[date] = None) -> Optional[date]:
    """Дата из начала поля: BCD (ГГГГММДД / ГГММДД) или числами (ГГ ММ ДД). Если подходят оба
    прочтения - берём то, что не раньше изготовления блока (прошить раньше, чем сделали, нельзя)."""
    cands: List[Optional[date]] = []
    if len(raw) >= 4:
        cands.append(bcd_date(raw[:4]))
    if len(raw) >= 3:
        cands += [bcd_date(raw[:3]), binary_date(raw[:3])]
    today = date.today()
    found = list(dict.fromkeys(c for c in cands if c is not None and c <= today))
    if not found:
        return None
    if made is not None:
        after = [c for c in found if c >= made - timedelta(days=3)]
        if after:
            return min(after)
    return found[0]


FINGERPRINTS = {0xF183, 0xF184, 0xF185}


def show(did: int, raw: bytes, made: Optional[date] = None) -> str:
    """Значение DID для человека: дата, отметка прошивки, текст или hex."""
    if not raw.rstrip(b"\x00 \xff"):
        return ""                                   # пустое поле - блок его не заполняет
    if did in DATE_DIDS:
        d = date_of(raw, made)
        if d is not None:
            return d.strftime("%d.%m.%Y")
    if did in FINGERPRINTS:
        d = date_of(raw, made)
        if d is not None:
            rest = raw[3:]
            who = ("код сканера пустой" if not rest.strip(b"\x00\xff")
                   else "сканер/мастерская " + (_text(rest) or rest.hex(" ").upper()))
            return f"{d:%d.%m.%Y}, {who}"
    return _text(raw) or raw.hex(" ").upper()


def _text(raw: bytes) -> str:
    stripped = raw.rstrip(b"\x00 \xff")
    if stripped and all(0x20 <= b < 0x7F for b in stripped):
        return stripped.decode("ascii").strip()
    return ""


def made_date(values: Dict[int, bytes]) -> Optional[date]:
    raw = values.get(0xF18B, b"")
    return date_of(raw) if raw.strip(b"\x00\xff") else None


def programmed(values: Dict[int, bytes]) -> Tuple[Optional[date], bool]:
    """Последняя отметка прошивки: (дата, с кодом сканера ли). Сначала «дата прошивки» F199,
    потом отпечаток программы / данных (F184 / F185)."""
    made = made_date(values)
    raw = values.get(0xF199, b"")
    if raw.strip(b"\x00\xff"):
        d = date_of(raw, made)
        if d is not None:
            tester = values.get(0xF198, b"")
            return d, bool(tester.strip(b"\x00\xff"))
    best: Optional[date] = None
    coded = False
    for did in (0xF184, 0xF185):
        raw = values.get(did, b"")
        if not raw.strip(b"\x00\xff"):
            continue
        d = date_of(raw, made)
        if d is not None and (best is None or d > best):
            best, coded = d, bool(raw[3:].strip(b"\x00\xff"))
    return best, coded


def reference_notes(path: Path, module: str, calids: List[str], cvns: List[str],
                    values: Dict[int, bytes]) -> List[str]:
    """Сверить пары из одного ответа блока со словарём марки, не пополняя его автоматически."""
    if not calids or len(calids) != len(cvns):
        return []
    invalid = ["Не удалось проверить словарь эталонов марки. Проверьте файл firmware.json."]
    try:
        catalog = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        catalog = {}
    except (OSError, ValueError):
        return invalid
    if not isinstance(catalog, dict) or not isinstance(catalog.get(module, {}), dict):
        return invalid
    references = catalog.get(module, {})
    made = made_date(values)
    flashed, coded = programmed(values)
    factory_mark = made and flashed and 0 <= (flashed - made).days <= REFLASH_DAYS and not coded
    notes = []
    for calid, cvn in zip(calids, cvns):
        if calid not in references:
            if factory_mark:
                notes.append(f"После независимой сверки заводского CVN можно добавить в словарь "
                             f"марки: блок {module}, CALID {calid}, CVN {cvn}.")
            continue
        known = references[calid]
        if not isinstance(known, list) or not known or not all(
            isinstance(v, str) and re.fullmatch(r"[0-9a-fA-F]{8}", v) for v in known
        ):
            return invalid
        sums = sorted({v.upper() for v in known})
        if cvn in sums:
            notes.append(f"CALID {calid}: CVN {cvn} совпадает с эталоном марки.")
        else:
            notes.append(f"CALID {calid}: CVN {cvn} отличается от эталона марки "
                         f"({', '.join(sums)}). Сверьте версию ПО и CVN по данным производителя.")
    return notes


# --- база мастерской: какие CVN видели у такой калибровки ------------------------------------
def base_path(home: Path) -> Path:
    return home / "learned" / "firmware.json"


def car_id(vin: str) -> str:
    """Машина без VIN в файле: короткий отпечаток (чтобы повторный визит не считать второй машиной)."""
    return hashlib.sha1(vin.strip().upper().encode("ascii", "ignore")).hexdigest()[:10]


def _load(home: Path) -> Dict[str, list]:
    path = base_path(home)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def remember(home: Path, make: str, module: str, calid: str, cvn: str, vin: str) -> List[dict]:
    """Записать пару CALID/CVN этой машины. Вернуть, что было в базе до неё (по этому CALID)."""
    key = f"{make}|{module}|{calid}"
    if not calid.strip() or "без calid" in calid.lower():
        return []                          # без CALID не сравниваем (и старые такие записи не участвуют)
    data = _load(home)
    before = list(data.get(key, []))
    entry = {"cvn": cvn, "car": car_id(vin) if vin else "", "model": (vin or "")[:8],
             "t": time.strftime("%Y-%m-%d")}
    rows = [r for r in before if not (r.get("car") and r.get("car") == entry["car"] and r.get("cvn") == cvn)]
    rows.append(entry)
    data[key] = rows[-200:]
    path = base_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)
    return before


def verdict(before: List[dict], cvn: str, vin: str) -> List[str]:
    """Сравнить CVN с прошлыми такими же калибровками из базы мастерской."""
    me = car_id(vin) if vin else ""
    lines: List[str] = []
    # remember добавляет последнее наблюдение в конец, даже если CVN уже встречался.
    previous = next((r for r in reversed(before) if me and r.get("car") == me and r.get("cvn")), None)
    if previous:
        if previous["cvn"] == cvn:
            lines.append("Контрольная сумма совпадает с последним чтением этой калибровки на этой машине.")
        else:
            lines.append(f"ВНИМАНИЕ: на этой же машине при последнем чтении этой калибровки "
                         f"({previous.get('t', '')}) CVN был {previous['cvn']}, сейчас {cvn}.")
    others = [r for r in before if not (me and r.get("car") == me)]
    by_car: Dict[str, str] = {}
    for r in others:                       # одна машина - один голос (последний CVN)
        by_car[r.get("car") or f"?{len(by_car)}"] = r.get("cvn", "")
    if not by_car:
        if previous is None:
            lines.append("Такую калибровку в базе мастерской вижу впервые - записал.")
        return lines
    votes = Counter(by_car.values())
    same = votes.get(cvn, 0)
    top, top_n = votes.most_common(1)[0]
    if same and same >= top_n:
        lines.append(f"Контрольная сумма совпала с такими же машинами из базы ({same} из {len(by_car)}): "
                     "по наблюдениям мастерской признаков правки нет.")
    elif same:
        lines.append(f"Контрольная сумма совпала только с {same} из {len(by_car)} таких же машин, у большинства "
                     f"({top_n}) - {top}. Сверьте допустимые CVN для этой версии ПО.")
    else:
        lines.append(f"ВНИМАНИЕ: у такой же калибровки на других машинах базы контрольная сумма другая "
                     f"({', '.join(sorted(votes))}). Уточните допустимые CVN для этой версии ПО у производителя.")
    return lines


def programming_note(values: Dict[int, bytes]) -> Optional[str]:
    """Сопоставить дату последней прошивки с датой изготовления блока."""
    made = made_date(values)
    flashed, coded = programmed(values)
    if made is None or flashed is None:
        return None
    if flashed < made:
        return (f"Дата прошивки {flashed:%d.%m.%Y} раньше даты изготовления блока {made:%d.%m.%Y}. "
                "По этим датам историю прошивки установить нельзя. Сверьте даты со сканером марки.")
    if (flashed - made).days > REFLASH_DAYS:
        who = " сканером с кодом (см. отметку)" if coded else ""
        return (f"Блок перешивали после изготовления{who}: сделан {made:%d.%m.%Y}, прошит {flashed:%d.%m.%Y}. "
                "Это может быть и дилерское обновление.")
    return (f"Признаков перепрошивки через диагностику нет: последняя отметка прошивки - заводская, "
            f"{flashed:%d.%m.%Y} (блок сделан {made:%d.%m.%Y}){'' if coded else ', код сканера пустой'}. "
            "Дилер или тюнер по OBD обычно эту отметку обновляют.")
