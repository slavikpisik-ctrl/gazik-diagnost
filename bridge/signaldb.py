"""Базы сигналов: что и как читать у конкретной машины.

1. OBDb (github.com/OBDb, CC BY-SA 4.0) - signals/obdb/<Марка-Модель>.json: запросы диагностики
   (22 DID, 21 LID, 01 PID) по блокам (адрес запроса hdr / ответа rax) и как из ответа достать
   параметр: бит начала bix (от первого байта ДАННЫХ после эха 62 DID / 61 LID / 41 PID, бит 0 -
   старший бит байта), длина len, raw * mul / div + add, знак, перечисления map. Фильтр по годам.
   Все запросы - только чтение.
2. opendbc (github.com/commaai/opendbc, MIT) - signals/opendbc/**/*.dbc: что лежит в кадрах,
   которыми блоки сами обмениваются по шине (обороты, скорость, двери...). Для can_listen.

Здесь - загрузка, поиск машины и расшифровка. Опрос машины - в server.signals_read.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

READ_SERVICES = ("22", "21", "01")

# ключ словаря марок моста -> марки OBDb
BRAND_MAKES = {
    "hyundai-kia": ["Hyundai", "Kia", "Genesis"], "vag": ["Volkswagen", "Audi", "Skoda", "Seat", "Cupra"],
    "bmw": ["BMW", "MINI"], "mercedes": ["Mercedes-Benz"], "toyota": ["Toyota", "Lexus"],
    "renault": ["Renault", "Dacia"], "lada": ["Lada"], "ford": ["Ford"], "mazda": ["Mazda"],
    "nissan": ["Nissan", "Infiniti"], "honda": ["Honda", "Acura"],
    "psa": ["Peugeot", "Citroen", "DS", "Opel", "VauxhallOpel"],
    "gm": ["Chevrolet", "GMC", "Cadillac", "Buick", "Opel", "VauxhallOpel"],
    "opel": ["Opel", "VauxhallOpel"], "vauxhall": ["Vauxhall", "VauxhallOpel"],
    "chrysler": ["Chrysler", "Jeep", "Dodge", "Ram"],
    "subaru": ["Subaru"], "mitsubishi": ["Mitsubishi"],
    "china": ["Chery", "Haval", "Geely", "Changan", "BYD", "Great-Wall", "Li-Auto", "Exeed", "Omoda", "MG",
              "GAC", "Aiways"],
}


@lru_cache(maxsize=16384)
def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-zа-я]", "", text.lower().replace("ё", "е"))


def obdb_dir(home: Path) -> Path:
    return home / "signals" / "obdb"


def repos(home: Path) -> List[str]:
    try:
        with os.scandir(obdb_dir(home)) as entries:
            return sorted(entry.name[:-5] for entry in entries if entry.name.lower().endswith(".json") and entry.is_file())
    except (FileNotFoundError, NotADirectoryError):
        return []


def find_repos(home: Path, make: str, model: str = "") -> List[str]:
    """Точная модель и общий профиль её марки. Похожие модели подсказываем отдельно."""
    all_repos = [(repo, _norm(repo)) for repo in repos(home)]
    makes = BRAND_MAKES.get(make.strip().lower(), [make.strip()])
    nm = _norm(model)
    exact: Dict[str, List[str]] = {}
    general: Dict[str, List[str]] = {}
    similar: List[str] = []
    for mk in makes:
        nmk = _norm(mk)
        general[nmk] = [repo for repo, key in all_repos if key == nmk]
        if nm:
            same_model = [repo for repo, key in all_repos if key == nmk + nm]
            if same_model:
                exact[nmk] = same_model
            similar.extend(repo for repo, key in all_repos if key.startswith(nmk) and nm in key[len(nmk):])
    if len(exact) == 1:
        mark, models = next(iter(exact.items()))
        return models + general[mark]
    if exact or similar:
        choices = [repo for models in exact.values() for repo in models] if exact else similar
        raise ValueError("Уточни марку и модель. Подходящие названия в OBDb — " + ", ".join(choices[:10]))
    concrete = general.get(_norm(make), [])
    if concrete or nm:
        return concrete
    return [repo for models in general.values() for repo in models]


@lru_cache(maxsize=64)
def _load(path: Path, mtime_ns: int, size: int, inode: int) -> Dict[str, dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def load(home: Path, repo: str) -> Dict[str, dict]:
    path = obdb_dir(home) / f"{repo}.json"
    stat = path.stat()
    return _load(path, stat.st_mtime_ns, stat.st_size, stat.st_ino)


def year_ok(flt: Optional[dict], year: int) -> bool:
    if not flt or not year:
        return True
    if year in (flt.get("years") or []):
        return True
    lo, hi = flt.get("from"), flt.get("to")
    if lo is not None and hi is not None and lo <= hi:
        return lo <= year <= hi
    return (lo is not None and year >= lo) or (hi is not None and year <= hi)


@dataclass
class Command:
    repo: str
    hdr: str
    rax: str
    svc: str
    pid: str
    signals: List[dict]
    eax: str = ""

    @property
    def key(self) -> str:
        return f"{self.hdr}.{self.rax}.{self.svc}{self.pid}"

    @property
    def request(self) -> bytes:
        return bytes.fromhex(self.svc + self.pid)

    def echo_len(self) -> int:
        return 1 + len(self.pid) // 2


def commands(home: Path, repo: str, year: int = 0) -> List[Command]:
    out: List[Command] = []
    seen = set()
    for gen in load(home, repo).values():
        for c in gen.get("commands", []):
            if not year_ok(c.get("filter"), year):
                continue
            (svc, pid), = c["cmd"].items()
            if svc not in READ_SERVICES:
                continue
            cmd = Command(repo, c.get("hdr", "7DF"), c.get("rax", ""), svc, str(pid).upper(),
                          c.get("signals", []), c.get("eax", ""))
            if cmd.key in seen:
                continue
            seen.add(cmd.key)
            out.append(cmd)
    return out


SEARCH_TERMS = {
    "наддув": "boost", "наддува": "boost", "пропуски": "misfire", "пропусков": "misfire",
    "скорость": "speed", "колеса": "wheel", "колес": "wheel", "колесо": "wheel",
    "температура": "temperature", "масло": "oil", "масла": "oil",
    "давление": "pressure", "рампа": "rail", "рампе": "rail", "рампы": "rail",
}


def search(cmds: Iterable[Command], query: str) -> List[Command]:
    words = [_norm(w) for w in query.split() if _norm(w)]
    if not words:
        return list(cmds)
    aliases = [(word, SEARCH_TERMS.get(word)) for word in words]
    out = []
    for c in cmds:
        text = " ".join(_norm(s.get("name", "") + " " + s.get("id", "") + " " + s.get("path", ""))
                        for s in c.signals) + " " + _norm(c.key)
        if all(word in text or (alias and alias in text) for word, alias in aliases):
            out.append(c)
    return out


def bits(data: bytes, start: int, length: int) -> Optional[int]:
    """Биты подряд от start (0 - старший бит первого байта)."""
    if start + length > len(data) * 8:
        return None
    v = int.from_bytes(data, "big")
    return (v >> (len(data) * 8 - start - length)) & ((1 << length) - 1)


def decode_signal(sig: dict, data: bytes):
    fmt = sig.get("fmt", {})
    n = int(fmt.get("len", 8))
    start = int(fmt.get("bix", 0))
    raw = bits(data, start, n)
    if raw is None:
        return None
    if fmt.get("blsb") and n > 8 and n % 8 == 0:        # байты поля - младший первым
        raw = int.from_bytes(raw.to_bytes(n // 8, "big"), "little")
    if fmt.get("sign") and raw >= 1 << (n - 1):
        raw -= 1 << n
    if "map" in fmt:
        m = fmt["map"]
        hit = m.get(str(raw))
        if isinstance(hit, dict):
            return hit.get("value") or hit.get("description") or str(raw)
        return hit if hit is not None else raw
    val = raw * float(fmt.get("mul", 1)) / float(fmt.get("div", 1)) + float(fmt.get("add", 0))
    if (fmt.get("nullmax") is not None and val > fmt["nullmax"]) or \
            (fmt.get("nullmin") is not None and val < fmt["nullmin"]):
        return None                                      # «нет данных» по базе
    return round(val, 5)


def decode(cmd: Command, payload: bytes) -> Dict[str, Tuple[str, object, str]]:
    """Ответ блока целиком (с эхом) -> {id: (название, значение, единица)}."""
    data = payload[cmd.echo_len():]
    out = {}
    for s in cmd.signals:
        out[s.get("id", "?")] = (s.get("name", s.get("id", "?")), decode_signal(s, data),
                                 s.get("fmt", {}).get("unit", ""))
    return out


UNITS_RU = {"celsius": "°C", "kilometersPerHour": "км/ч", "rpm": "об/мин", "volts": "В", "percent": "%",
            "kilometers": "км", "liters": "л", "kilopascal": "кПа", "bar": "бар", "amps": "А",
            "newtonMeters": "Н·м", "degrees": "°", "seconds": "с", "milliseconds": "мс", "miles": "миль",
            "psi": "psi", "kilowatts": "кВт", "milligramsPerStroke": "мг/такт", "gramsPerSecond": "г/с",
            "scalar": "", "offon": "", "noyes": "", "unknown": ""}


def unit_ru(unit: str) -> str:
    return UNITS_RU.get(unit, unit)


# --- opendbc: кадры шины --------------------------------------------------------------
@dataclass
class DbcSignal:
    name: str
    start: int
    length: int
    little: bool
    signed: bool
    factor: float
    offset: float
    unit: str

    def value(self, data: bytes) -> Optional[float]:
        if self.little:
            raw = int.from_bytes(data, "little")
            if self.start + self.length > len(data) * 8:
                return None
            raw = (raw >> self.start) & ((1 << self.length) - 1)
        else:
            # Motorola: start - старший бит сигнала в нумерации DBC (байт*8 + бит 7..0)
            pos = (self.start // 8) * 8 + (7 - self.start % 8)       # в сквозной нумерации от старшего
            raw = bits(data, pos, self.length)
            if raw is None:
                return None
        if self.signed and raw >= 1 << (self.length - 1):
            raw -= 1 << self.length
        return round(raw * self.factor + self.offset, 4)


@dataclass
class DbcMessage:
    can_id: int
    name: str
    size: int
    signals: List[DbcSignal] = field(default_factory=list)


SG_RE = re.compile(r'^\s*SG_\s+(\w+)\s*(?:\w+\s*)?:\s*(\d+)\|(\d+)@([01])([+-])\s*\(([^,]+),([^)]+)\)\s*\[[^\]]*\]\s*"([^"]*)"')
BO_RE = re.compile(r"^BO_\s+(\d+)\s+(\w+)\s*:\s*(\d+)")
IMPORT_RE = re.compile(r'CM_ "IMPORT (.*?)";')


def dbc_dir(home: Path) -> Path:
    return home / "signals" / "opendbc"


def dbc_files(home: Path) -> List[Path]:
    d = dbc_dir(home)
    return sorted(p for p in d.rglob("*.dbc") if not p.name.startswith("_")) if d.is_dir() else []


@lru_cache(maxsize=32)
def parse_dbc(path: str) -> Dict[int, DbcMessage]:
    p = Path(path)
    text = p.read_text(encoding="utf-8", errors="replace")
    msgs: Dict[int, DbcMessage] = {}
    for inc in IMPORT_RE.findall(text):
        q = p.parent / inc
        if q.is_file():
            msgs.update(parse_dbc(str(q)))
    cur: Optional[DbcMessage] = None
    for line in text.splitlines():
        m = BO_RE.match(line)
        if m:
            cid = int(m.group(1)) & 0x1FFFFFFF
            cur = DbcMessage(cid, m.group(2), int(m.group(3)))
            msgs[cid] = cur
            continue
        s = SG_RE.match(line)
        if s and cur is not None:
            cur.signals.append(DbcSignal(s.group(1), int(s.group(2)), int(s.group(3)), s.group(4) == "1",
                                         s.group(5) == "-", float(s.group(6)), float(s.group(7)), s.group(8)))
        elif not line.strip():
            cur = None
    return msgs


DBC_PREFIX = {"hyundai-kia": ("hyundai", "kia"), "vag": ("vw_",), "bmw": ("bmw",), "toyota": ("toyota", "lexus"),
              "ford": ("ford",), "gm": ("gm_", "cadillac"), "honda": ("honda", "acura"), "mazda": ("mazda",),
              "nissan": ("nissan",), "subaru": ("subaru",), "chrysler": ("chrysler", "fca", "stellantis"),
              "mercedes": ("mercedes",), "psa": ("psa", "opel"), "china": ("gwm", "byd", "hongqi", "mg", "luxgen")}


def dbc_for(home: Path, brand: str) -> List[Path]:
    pref = DBC_PREFIX.get(brand.strip().lower(), (brand.strip().lower(),))
    return [p for p in dbc_files(home) if p.name.lower().startswith(pref)]


def dbc_decode(paths: List[Path], frames: List[Tuple[float, int, bytes]], limit: int = 25) -> List[str]:
    """Выбирает DBC по совпадениям ID и длины кадра, расшифровывает общие определения."""
    last: Dict[int, bytes] = {}
    for _, cid, data in frames:
        last[cid] = data
    candidates = []
    for path in paths:
        msgs = parse_dbc(str(path))
        hits = {cid: msgs[cid] for cid, data in last.items() if cid in msgs and len(data) == msgs[cid].size}
        if hits:
            candidates.append((path, hits))
    if not candidates:
        return []
    best = max(len(hits) for _, hits in candidates)
    winners = [(path, hits) for path, hits in candidates if len(hits) == best]
    path, shared = winners[0]
    if len(winners) == 1:
        lines = [f"По базе {path.stem}: опознано {len(shared)} ID из {len(last)}"]
    else:
        names = ", ".join(file.stem for file, _ in winners[:6])
        lines = [f"По ID и длине совпали несколько баз DBC — {names}. Укажи префикс нужной DBC в brand."]
        shared = {cid: msg for cid, msg in shared.items() if all(other.get(cid) == msg for _, other in winners[1:])}
    for cid, msg in sorted(shared.items())[:limit]:
        vals = []
        for signal in msg.signals[:8]:
            value = signal.value(last[cid])
            if value is not None:
                vals.append(f"{signal.name}={value:g}{(' ' + signal.unit) if signal.unit else ''}")
        lines.append(f"  {cid:03X} {msg.name}: " + ", ".join(vals))
    return lines
