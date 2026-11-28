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
    "nissan": ["Nissan", "Infiniti"], "honda": ["Honda", "Acura"], "psa": ["Peugeot", "Citroen", "DS", "Opel"],
    "gm": ["Chevrolet", "GMC", "Cadillac", "Buick", "Opel"], "chrysler": ["Chrysler", "Jeep", "Dodge", "Ram"],
    "subaru": ["Subaru"], "mitsubishi": ["Mitsubishi"],
    "china": ["Chery", "Haval", "Geely", "Changan", "Deepal", "BYD", "Great-Wall", "Li-Auto", "Exeed", "Omoda",
              "MG", "Aiways"],
    "changan": ["Changan", "Deepal"],
}


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-zа-я]", "", text.lower().replace("ё", "е"))


def obdb_dir(home: Path) -> Path:
    return home / "signals" / "obdb"


def evpids_dir(home: Path) -> Path:
    """ev-obd-pids (github.com/iternio/ev-obd-pids, Apache-2.0) - электромобили, файлы «<Марка>-<Модель> EV-ABRP»."""
    return home / "signals" / "evpids"


def _signal_dirs(home: Path) -> List[Path]:
    return [d for d in (obdb_dir(home), evpids_dir(home)) if d.is_dir()]


def repos(home: Path) -> List[str]:
    names = set()
    for d in _signal_dirs(home):
        names |= {p.stem for p in d.glob("*.json")}
    return sorted(names)


def find_repos(home: Path, make: str, model: str = "") -> List[str]:
    """Репозитории OBDb под машину: сначала модель, потом общий для марки."""
    all_repos = repos(home)
    makes = BRAND_MAKES.get(make.strip().lower(), [make.strip()])
    out: List[str] = []
    nm = _norm(model)
    for mk in makes:
        nmk = _norm(mk)
        if nm:
            exact = [r for r in all_repos if _norm(r) == nmk + nm]
            fuzzy = [r for r in all_repos if _norm(r).startswith(nmk) and nm in _norm(r)[len(nmk):] and r not in exact]
            out += exact + fuzzy
        out += [r for r in all_repos if _norm(r) == nmk and r not in out]
    return out


@lru_cache(maxsize=64)
def _load(path: str) -> Dict[str, dict]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load(home: Path, repo: str) -> Dict[str, dict]:
    for d in _signal_dirs(home):
        path = d / f"{repo}.json"
        if path.is_file():
            return _load(str(path))
    return _load(str(obdb_dir(home) / f"{repo}.json"))


# --- формулы ev-obd-pids («как в Torque»): A..ZZZ - байты ответа, {A:3} - бит, Signed(A), Int16(A,B)...
# Формулы пришли из интернета: считаем только разобранное дерево из разрешённых узлов, без eval.
import ast as _ast
import re as _re

_BYTE_RE = _re.compile(r"\b([A-Z]{1,3})\b")


def _byte_index(name: str) -> int:
    n = 0
    for ch in name:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _prep(expr: str) -> str:
    e = _re.sub(r"\b(?:INT|int|Int)(16|24)\(", r"Int\1(", expr)
    e = _re.sub(r"(Int(?:16|24)\()([^()]*)\)", lambda m: m.group(1) + m.group(2).replace(":", ",") + ")", e)
    e = _re.sub(r"\{([A-Za-z]{1,3}):(\d+)\}", r"_bit(\1,\2)", e)          # {A:3} - бит байта
    e = _re.sub(r"\{([A-Za-z_][A-Za-z_0-9]*)\}", r"_ref('\1')", e)      # {voltage} - другой параметр
    e = _re.sub(r"\b(?:Signed|signed|SIGNED)\(", "_signed(", e)
    # байты: A..ZZZ (бывают и строчные: an, as - «as» к тому же слово Python) -> _b(номер)
    e = _re.sub(r"(?<![\w'])([A-Za-z]{1,3})(?![\w(])", lambda m: f"_b({_byte_index(m.group(1).upper())})", e)
    e = e.replace("&&", " and ").replace("||", " or ")
    return _re.sub(r"!(?!=)", " not ", e)


_FUNCS = {
    "_b": None,                                           # байт ответа - подставляется в eval_expr
    "_signed": lambda x: x - 256 if x >= 128 else x,
    "_bit": lambda x, n: (int(x) >> int(n)) & 1,
    "Int16": lambda a, b: a * 256 + b,
    "Int24": lambda a, b, c: a * 65536 + b * 256 + c,
}
_ALLOWED = (_ast.Expression, _ast.BinOp, _ast.UnaryOp, _ast.BoolOp, _ast.Compare, _ast.Call, _ast.Name,
            _ast.Load, _ast.Constant, _ast.Add, _ast.Sub, _ast.Mult, _ast.Div, _ast.LShift, _ast.RShift,
            _ast.USub, _ast.UAdd, _ast.Not, _ast.And, _ast.Or, _ast.Eq, _ast.NotEq, _ast.Lt, _ast.LtE,
            _ast.Gt, _ast.GtE, _ast.Mod, _ast.BitAnd, _ast.BitOr)


def eval_expr(expr: str, data: bytes, known: Optional[Dict[str, object]] = None):
    """Формула ev-obd-pids по байтам ответа (после эха). None - не хватает байт или формула не наша."""
    known = known or {}
    try:
        tree = _ast.parse(_prep(expr), mode="eval")
    except SyntaxError:
        return None

    def ev(n):
        if not isinstance(n, _ALLOWED):
            raise ValueError("узел")
        if isinstance(n, _ast.Expression):
            return ev(n.body)
        if isinstance(n, _ast.Constant):
            if isinstance(n.value, (int, float)) or (isinstance(n.value, str) and len(n.value) < 40):
                return n.value
            raise ValueError("константа")
        if isinstance(n, _ast.Call):
            if not isinstance(n.func, _ast.Name) or n.keywords:
                raise ValueError("вызов")
            if n.func.id == "_ref":
                v = known.get(n.args[0].value) if n.args and isinstance(n.args[0], _ast.Constant) else None
                if not isinstance(v, (int, float)):
                    raise ValueError("нет параметра")
                return v
            if n.func.id == "_b":
                if len(n.args) != 1 or not isinstance(n.args[0], _ast.Constant):
                    raise ValueError("байт")
                i = int(n.args[0].value)
                if not 0 <= i < len(data):
                    raise IndexError("мало байт")
                return data[i]
            fn = _FUNCS.get(n.func.id)
            if fn is None:
                raise ValueError("функция")
            return fn(*[ev(a) for a in n.args])
        if isinstance(n, _ast.UnaryOp):
            v = ev(n.operand)
            return {_ast.USub: lambda: -v, _ast.UAdd: lambda: +v, _ast.Not: lambda: not v}[type(n.op)]()
        if isinstance(n, _ast.BoolOp):
            vals = [ev(x) for x in n.values]
            return all(vals) if isinstance(n.op, _ast.And) else any(vals)
        if isinstance(n, _ast.Compare):
            left = ev(n.left)
            for op, right in zip(n.ops, n.comparators):
                r = ev(right)
                ok = {_ast.Eq: left == r, _ast.NotEq: left != r, _ast.Lt: left < r, _ast.LtE: left <= r,
                      _ast.Gt: left > r, _ast.GtE: left >= r}[type(op)]
                if not ok:
                    return False
                left = r
            return True
        l, r = ev(n.left), ev(n.right)
        op = type(n.op)
        if op in (_ast.LShift, _ast.RShift, _ast.BitAnd, _ast.BitOr):
            l, r = int(l), int(r)
            if op is _ast.LShift and r > 64:
                raise ValueError("сдвиг")
        return {_ast.Add: lambda: l + r, _ast.Sub: lambda: l - r, _ast.Mult: lambda: l * r,
                _ast.Div: lambda: l / r, _ast.Mod: lambda: l % r, _ast.LShift: lambda: l << r,
                _ast.RShift: lambda: l >> r, _ast.BitAnd: lambda: l & r, _ast.BitOr: lambda: l | r}[op]()

    try:
        v = ev(tree)
    except (ValueError, IndexError, ZeroDivisionError, TypeError, KeyError, OverflowError):
        return None
    if isinstance(v, bool):
        return int(v)
    return round(v, 5) if isinstance(v, float) else v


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


def search(cmds: Iterable[Command], query: str) -> List[Command]:
    words = [_norm(w) for w in query.split() if _norm(w)]
    if not words:
        return list(cmds)
    out = []
    for c in cmds:
        text = " ".join(_norm(s.get("name", "") + " " + s.get("id", "") + " " + s.get("path", ""))
                        for s in c.signals) + " " + _norm(c.key)
        if all(w in text for w in words):
            out.append(c)
    return out


def bits(data: bytes, start: int, length: int) -> Optional[int]:
    """Биты подряд от start (0 - старший бит первого байта)."""
    if start + length > len(data) * 8:
        return None
    v = int.from_bytes(data, "big")
    return (v >> (len(data) * 8 - start - length)) & ((1 << length) - 1)


def decode_signal(sig: dict, data: bytes, known: Optional[Dict[str, object]] = None):
    fmt = sig.get("fmt", {})
    if "expr" in fmt:                                     # ev-obd-pids: формула по байтам
        return eval_expr(fmt["expr"], data, known)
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
    known: Dict[str, object] = {}
    for s in cmd.signals:
        val = decode_signal(s, data, known)
        sid = s.get("id", "?")
        known[sid[3:].lower() if sid.startswith("EV_") else sid] = val
        out[sid] = (s.get("name", sid), val, s.get("fmt", {}).get("unit", ""))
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
    """Последний кадр каждого ID, который есть в DBC, -> расшифровка."""
    last: Dict[int, bytes] = {}
    for _, cid, data in frames:
        last[cid] = data
    lines: List[str] = []
    for path in paths:
        msgs = parse_dbc(str(path))
        hits = [cid for cid in sorted(last) if cid in msgs]
        if not hits:
            continue
        lines.append(f"По базе {path.stem}: опознано {len(hits)} ID из {len(last)}")
        for cid in hits[:limit]:
            m = msgs[cid]
            vals = []
            for s in m.signals[:8]:
                v = s.value(last[cid])
                if v is not None:
                    vals.append(f"{s.name}={v:g}{(' ' + s.unit) if s.unit else ''}")
            lines.append(f"  {cid:03X} {m.name}: " + ", ".join(vals))
        break                                          # первая подошедшая база
    return lines
