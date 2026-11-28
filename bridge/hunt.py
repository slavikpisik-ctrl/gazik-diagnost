"""Автопоиск параметров на незнакомой машине (только чтение).

1) Перебор: какие DID (UDS 22) или LID (KWP 21) блок вообще отдаёт - param_scan, фоном.
2) Запись: найденные идентификаторы вместе с опорными величинами, смысл которых известен -
   OBD блока мотора (обороты, ОЖ, скорость, нагрузка, ДАД, напряжение...) и уже изученные
   параметры этого блока. Человек в это время меняет режим: ХХ - плавно 2500 - ХХ, прогрев.
3) Сопоставление: какое поле ответа ходит вместе с опорной величиной (корреляция ≥ 0,97) и с
   каким линейным масштабом (тянем к «круглому», как в учёбе у сканера). Результат - черновик
   словаря марки с пометкой «(?)»: подтвердится сканером или приборкой - learn_label / правка.
В машину ничего не пишется: только чтение данных."""
from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import learn
from .transports.base import NoResponse, TransportError

# где у блоков обычно живые данные (UDS); F1xx - паспорт блока, без него
UDS_RANGES: List[Tuple[int, int]] = [(0xF400, 0xF4FF), (0x0100, 0x04FF), (0x1000, 0x11FF),
                                     (0x2000, 0x21FF), (0xD000, 0xD1FF), (0xE000, 0xE1FF)]
KWP_RANGE = (0x01, 0xFE)
REF_PIDS = (0x0C, 0x0D, 0x05, 0x0F, 0x04, 0x0B, 0x11, 0x10, 0x42)
MAX_KEYS = 80              # больше за круг не опрашиваем - круг станет медленным
MAX_LEN = 48               # длинные ответы - обычно паспорта и таблицы, не живые данные
SILENT_STOP = 25           # столько молчаний подряд - блок пропал, перебор прекращаем
MIN_R = 0.97


def key_of(req: bytes) -> str:
    return f"22 {req[1]:02X}{req[2]:02X}" if req[0] == 0x22 else f"21 {req[1]:02X}"


def request_of(key: str) -> bytes:
    sid, ident = key.split()
    return bytes([int(sid, 16)]) + bytes.fromhex(ident)


def parse_ranges(text: str, kwp: bool) -> List[int]:
    """'0100-01FF, F40C' -> список идентификаторов; пусто - по умолчанию."""
    if not text.strip():
        lo, hi = KWP_RANGE
        return list(range(lo, hi + 1)) if kwp else [i for lo, hi in UDS_RANGES for i in range(lo, hi + 1)]
    out: List[int] = []
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        a, sep, b = part.partition("-")
        lo = int(a, 16)
        hi = int(b, 16) if sep else lo
        if hi < lo or hi - lo > 0x2000:
            raise ValueError(f"диапазон '{part}': от меньшего к большему, не больше 8192 за раз")
        top = 0xFF if kwp else 0xFFFF
        if hi > top:
            raise ValueError(f"диапазон '{part}': для {'KWP' if kwp else 'UDS'} не больше {top:X}")
        out += range(lo, hi + 1)
    return sorted(set(out))


def scan(ask: Callable[[bytes], bytes], ids: Sequence[int], kwp: bool,
         should_stop: Callable[[], bool] = lambda: False,
         progress: Callable[[str], None] = lambda text: None,
         found: Optional[Dict[str, str]] = None, locked: Optional[List[str]] = None) -> dict:
    """Перебрать идентификаторы. Вернуть {'found': {key: hex}, 'locked': [...], 'asked': n, 'stopped': ...}.
    found / locked - свои контейнеры: в них видно найденное по ходу (фоновый перебор сохраняет его
    кусками - если мост перезапустят посреди перебора, сделанное не пропадёт)."""
    found = {} if found is None else found
    locked = [] if locked is None else locked
    silent = 0
    stopped = ""
    for n, ident in enumerate(ids, 1):
        if should_stop():
            stopped = "остановлено по просьбе"
            break
        req = bytes([0x21, ident]) if kwp else bytes([0x22, ident >> 8, ident & 0xFF])
        if n % 64 == 0:
            progress(f"{n} из {len(ids)}, нашёл {len(found)}")
        try:
            resp = ask(req)
        except (NoResponse, TransportError):
            silent += 1
            if silent >= SILENT_STOP:
                stopped = f"блок перестал отвечать после {key_of(req)} (зажигание? связь?)"
                break
            continue
        silent = 0
        head = bytes([0x61, ident]) if kwp else bytes([0x62, ident >> 8, ident & 0xFF])
        if resp.startswith(head):
            found[key_of(req)] = resp[len(head):].hex(" ").upper()
        elif resp[:2] == bytes([0x7F, req[0]]) and len(resp) > 2 and resp[2] in (0x33, 0x22):
            locked.append(key_of(req))       # есть, но закрыт доступом или условиями - не трогаем
    return {"found": found, "locked": locked, "asked": n if ids else 0, "stopped": stopped}


# --- хранение ------------------------------------------------------------------------------
def scan_path(home: Path, brand: str, tx: int) -> Path:
    return home / "brands" / brand.strip().lower() / "learned" / "live" / f"scan_{tx:03X}.json"


def rounds_path(home: Path, brand: str, tx: int) -> Path:
    return home / "logs" / "hunt" / f"{brand.strip().lower()}_{tx:03X}.jsonl"


def load_rounds(path: Path) -> List[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def pick_keys(found: Dict[str, str], what: str = "") -> List[str]:
    """Какие идентификаторы писать: заданные или найденные короткие (не паспорта)."""
    if what.strip():
        kw = list(found)[0].split()[0] if found else "22"
        keys = []
        for x in what.replace(";", ",").split(","):
            x = x.strip().upper()
            if x:
                keys.append(x if " " in x else f"{kw} {x.zfill(4 if kw == '22' else 2)}")
        return keys
    keys = [k for k, v in found.items() if 0 < len(bytes.fromhex(v.replace(" ", ""))) <= MAX_LEN]
    keys.sort(key=lambda k: (not k.startswith("22 F4"), k))   # зеркало OBD - для сверки, первым
    return keys[:MAX_KEYS]


# --- сопоставление -----------------------------------------------------------------------
def corr(xs: List[float], ys: List[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def _fields(series: learn.Series) -> List[learn.Field]:
    base = learn.candidates(series)
    extra: List[learn.Field] = []
    for f in base:
        if f.size == 2:
            extra += [learn.Field(f.pos, 2, True), learn.Field(f.pos, 1), learn.Field(f.pos + 1, 1)]
        else:
            extra.append(learn.Field(f.pos, 1, True))
            if f.pos > 0:
                extra.append(learn.Field(f.pos - 1, 2))
    return base + extra


def analyse(rounds: List[dict]) -> Tuple[List[dict], List[str], Dict[str, Tuple[float, float]]]:
    """-> (находки, меняются-но-не-совпали, опорные: имя -> (мин, макс))."""
    refs: Dict[str, List[Optional[float]]] = {}
    for i, r in enumerate(rounds):
        for name, v in (r.get("ref") or {}).items():
            refs.setdefault(name, [None] * len(rounds))[i] = v
    moving_refs = {}
    for name, vals in refs.items():
        good = [v for v in vals if v is not None]
        if len(set(round(v, 3) for v in good)) >= 3 and max(good) - min(good) > 1e-6:
            moving_refs[name] = (min(good), max(good))
    keys = sorted({k for r in rounds for k in (r.get("d") or {})})
    found: List[dict] = []
    unmatched: List[str] = []
    for key in keys:
        idx = [i for i, r in enumerate(rounds) if key in (r.get("d") or {})]
        series = [(float(rounds[i]["t"]), bytes.fromhex(rounds[i]["d"][key])) for i in idx]
        if len(series) < 6:
            continue
        best_per_pos: Dict[int, dict] = {}
        for f in _fields(series):
            raws = [f.raw(d) for _, d in series]
            if len({r for r in raws if r is not None}) < 3:
                continue
            for name in moving_refs:
                pairs = [(raws[j], refs[name][i]) for j, i in enumerate(idx)
                         if raws[j] is not None and refs[name][i] is not None]
                if len(pairs) < 6:
                    continue
                r = corr([float(a) for a, _ in pairs], [float(b) for _, b in pairs])
                if abs(r) < MIN_R:
                    continue
                res = learn.fit(pairs)
                if res is None:
                    continue
                k, b = res
                lo, hi = moving_refs[name]
                nb = min(learn.NICE_OFFSETS, key=lambda o: abs(o - b))
                if abs(nb - b) <= 0.02 * (hi - lo):      # опрос и опора читаются не в один миг - смещение плывёт
                    b = nb
                err = learn.error(pairs, k, b)
                if err > 0.1:
                    continue
                nice = learn._snap(abs(k), learn.NICE_SCALES, 0.001) is not None
                score = (not nice, b not in learn.NICE_OFFSETS, round(err, 2), f.size, -abs(r))
                cand = {"req": key, "pos": f.pos, "size": f.size, "signed": f.signed, "scale": k,
                        "offset": b, "ref": name, "r": round(r, 4), "err": round(err, 4), "score": score}
                cur = best_per_pos.get(f.pos)
                if cur is None or score < cur["score"]:
                    if cur is not None and cur["ref"] != name:
                        cand["also"] = sorted(set(cur.get("also", [])) | {cur["ref"]})
                    best_per_pos[f.pos] = cand
                elif cur["ref"] != name:
                    cur["also"] = sorted(set(cur.get("also", [])) | {name})
        taken: List[Tuple[int, int]] = []
        for c in sorted(best_per_pos.values(), key=lambda c: c["score"]):
            span = (c["pos"], c["pos"] + c["size"])
            if any(not (span[1] <= a or span[0] >= b) for a, b in taken):
                continue
            taken.append(span)
            found.append(c)
        for f in learn.candidates(series):
            span = (f.pos, f.pos + f.size)
            if not any(not (span[1] <= a or span[0] >= b) for a, b in taken):
                unmatched.append(f"{key} поле {f.key}: сырое {f.lo}..{f.hi}")
    return found, unmatched, moving_refs


def ref_name_unit(ref: str) -> Tuple[str, str]:
    name, _, unit = ref.partition("|")
    return name[:1].upper() + name[1:], unit
