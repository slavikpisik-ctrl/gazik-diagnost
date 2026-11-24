"""Учёба у сканера: живые данные.

Пока сканер (Сканматик, дилерская программа) показывает параметры, мост пишет шину
(capture_start). Здесь из записи достаются запросы ЧТЕНИЯ данных и ответы блока:
    UDS 22 DID  -> 62 DID данные
    KWP 21 LID  -> 61 LID данные
и для каждого запроса - какие байты ответа меняются во времени (кандидаты в параметры).

Название и масштаб даёт человек: 2-3 значения с экрана сканера (по времени записи или
просто «на ХХ было 750, на газу 2500»). Мост подбирает, какое поле ответа и с каким
линейным масштабом даёт эти числа, округляет масштаб до «круглого» (0,25 / 0,1 / 1/128 ...)
и пишет в brands/<марка>/learned/live/params.json. Дальше live_record читает это поле
с названием. Ничего в машину не отправляется: только разбор записи.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .capture import Decoded

Series = List[Tuple[float, bytes]]          # (время, данные ответа без заголовка)

NICE_SCALES = sorted({1.0, 0.5, 0.25, 0.125, 0.1, 0.05, 0.02, 0.01, 0.001, 2.0, 4.0, 5.0, 10.0,
                      1 / 128, 1 / 256, 1 / 1024, 100 / 255, 100 / 256, 0.75, 0.0625, 0.390625,
                      0.0001, 0.005, 0.2, 0.4})
NICE_OFFSETS = [0.0, -40.0, -50.0, -273.15, -128.0, -100.0, -64.0, -48.0, -32768.0]


@dataclass
class Field:
    pos: int                       # байт данных (после 62 DID / 61 LID), с нуля
    size: int                      # 1 или 2 байта (старший первым)
    signed: bool = False
    lo: int = 0
    hi: int = 0
    distinct: int = 0

    @property
    def key(self) -> str:
        return f"{self.pos}:{self.size}" + ("s" if self.signed else "")

    def raw(self, data: bytes) -> Optional[int]:
        if len(data) < self.pos + self.size:
            return None
        v = int.from_bytes(data[self.pos:self.pos + self.size], "big")
        if self.signed and v >= 1 << (8 * self.size - 1):
            v -= 1 << (8 * self.size)
        return v


def parse_field(text: str) -> Field:
    """'3:2' - байт 3, два байта; '5:1' - один; 's' в конце - со знаком."""
    t = text.strip().lower()
    signed = t.endswith("s")
    t = t.rstrip("s")
    pos, _, size = t.partition(":")
    f = Field(int(pos), int(size or 2), signed)
    if f.size not in (1, 2):
        raise ValueError("поле - 1 или 2 байта")
    return f


def request_key(req: bytes) -> Optional[str]:
    if len(req) == 3 and req[0] == 0x22:
        return f"22 {req[1]:02X}{req[2]:02X}"
    if len(req) == 2 and req[0] == 0x21:
        return f"21 {req[1]:02X}"
    return None


def data_of(req: bytes, resp: Optional[bytes]) -> Optional[bytes]:
    if not resp:
        return None
    if req[0] == 0x22 and resp[:3] == bytes([0x62]) + req[1:3]:
        return resp[3:]
    if req[0] == 0x21 and resp[:2] == bytes([0x61, req[1]]):
        return resp[2:]
    return None


def collect(decoded: Decoded) -> Dict[Tuple[int, str], Series]:
    """(ID запроса, '22 F40C') -> [(время, данные)] - только удачные чтения."""
    out: Dict[Tuple[int, str], Series] = {}
    for ex in decoded.exchanges:
        key = request_key(ex.request)
        data = data_of(ex.request, ex.response) if key else None
        if key is None or data is None:
            continue
        out.setdefault((ex.tx, key), []).append((ex.ts, data))
    return out


def candidates(series: Series) -> List[Field]:
    """Какие поля ответа меняются: 2-байтные слова и одиночные байты, без пересечений."""
    if not series:
        return []
    n = min(len(d) for _, d in series)
    moving = [len({d[i] for _, d in series}) > 1 for i in range(n)]
    out: List[Field] = []
    i = 0
    while i < n:
        if not moving[i]:
            i += 1
            continue
        if i + 1 < n and moving[i + 1]:
            f = Field(i, 2)                # два меняющихся байта подряд - слово, старший первым
            i += 2
        else:
            f = Field(i, 1)
            i += 1
        vals = [f.raw(d) for _, d in series]
        vals = [v for v in vals if v is not None]
        f.lo, f.hi, f.distinct = min(vals), max(vals), len(set(vals))
        out.append(f)
    return out


def _snap(value: float, choices: Sequence[float], tol: float) -> Optional[float]:
    best = min(choices, key=lambda c: abs(c - value))
    return best if abs(best - value) <= tol * max(abs(best), 1e-9) else None


def fit(points: List[Tuple[int, float]]) -> Optional[Tuple[float, float]]:
    """Пары (сырое, на экране) -> масштаб и смещение; масштаб тянем к «круглому»."""
    pts = [(float(r), float(s)) for r, s in points]
    if len(pts) < 2 or len({r for r, _ in pts}) < 2:
        return None
    n = len(pts)
    mr = sum(r for r, _ in pts) / n
    ms = sum(s for _, s in pts) / n
    den = sum((r - mr) ** 2 for r, _ in pts)
    k = sum((r - mr) * (s - ms) for r, s in pts) / den
    b = ms - k * mr
    nk = _snap(abs(k), NICE_SCALES, 0.04)
    if nk is not None:
        k = nk if k > 0 else -nk
        b = ms - k * mr
        nb = _snap(b, NICE_OFFSETS, 0.02) if abs(b) > 1e-6 else 0.0
        if nb is not None and all(abs(r * k + nb - s) <= max(0.03 * abs(s), 1.0) for r, s in pts):
            b = nb
    return round(k, 6), round(b, 4)


def error(points: List[Tuple[int, float]], k: float, b: float) -> float:
    return max(abs(r * k + b - s) / max(abs(s), 1.0) for r, s in points)


def parse_shown(text: str) -> Tuple[str, List[Tuple[Optional[float], float]]]:
    """'750-2500' -> ('range', [(None,750),(None,2500)]); '800@12.5; 2500@40' -> ('points', [(12.5,800),...])."""
    t = text.replace(",", ".").replace(" ", "")
    if "@" in t:
        pts = []
        for part in t.replace(";", "|").split("|"):
            if part:
                v, _, at = part.partition("@")
                pts.append((float(at), float(v)))
        return "points", pts
    lo, sep, hi = t.lstrip("-").partition("-")
    if not sep:
        raise ValueError("значения: 'мин-макс' (например 750-2500) или 'значение@секунда; значение@секунда'")
    lo_v = -float(lo) if t.startswith("-") else float(lo)
    return "range", [(None, lo_v), (None, float(hi))]


def points_for(series: Series, f: Field, kind: str, shown: List[Tuple[Optional[float], float]]
               ) -> List[Tuple[int, float]]:
    raws = [(ts, f.raw(d)) for ts, d in series]
    raws = [(ts, v) for ts, v in raws if v is not None]
    if not raws:
        return []
    if kind == "range":
        vals = [v for _, v in raws]
        lo, hi = sorted(s for _, s in shown)
        return [(min(vals), lo), (max(vals), hi)]
    out = []
    for at, value in shown:
        ts, v = min(raws, key=lambda tv: abs(tv[0] - at))
        out.append((v, value))
    return out


def best_field(series: Series, kind: str, shown: List[Tuple[Optional[float], float]],
               wanted: Optional[Field] = None) -> Optional[Tuple[Field, float, float, float]]:
    """Перебор полей: какое лучше всего объясняет числа с экрана."""
    fields = [wanted] if wanted else candidates(series)
    if not wanted:
        extra = []
        for f in fields:
            if f.size == 2:
                extra += [Field(f.pos, 2, True), Field(f.pos, 1), Field(f.pos + 1, 1)]
            else:
                extra.append(Field(f.pos, 1, True))
                if f.pos > 0:
                    extra.append(Field(f.pos - 1, 2))      # старший байт стоял на месте
        fields += extra
    best = None
    for f in fields:
        pts = points_for(series, f, kind, shown)
        res = fit(pts) if pts else None
        if res is None:
            continue
        k, b = res
        err = error(pts, k, b)
        nice = 0 if _snap(abs(k), NICE_SCALES, 0.001) is not None else 1
        score = (round(err, 3), nice, -f.size)
        if best is None or score < best[0]:
            best = (score, f, k, b, err)
    if best is None:
        return None
    _, f, k, b, err = best
    return f, k, b, err


# --- хранилище ---------------------------------------------------------------------
def store_path(home: Path, brand: str) -> Path:
    return home / "brands" / brand.strip().lower() / "learned" / "live" / "params.json"


def load_store(home: Path, brand: str) -> Dict[str, Dict[str, List[dict]]]:
    p = store_path(home, brand)
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_param(home: Path, brand: str, tx: int, req: str, spec: dict) -> Path:
    data = load_store(home, brand)
    mod = data.setdefault(f"{tx:03X}", {})
    lst = [x for x in mod.get(req, []) if not (x["pos"] == spec["pos"] and x["size"] == spec["size"])]
    lst.append(spec)
    mod[req] = sorted(lst, key=lambda x: x["pos"])
    p = store_path(home, brand)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return p


def params_for(home: Path, brand: str, tx: int, req: str) -> List[dict]:
    if not brand:
        return []
    return load_store(home, brand).get(f"{tx:03X}", {}).get(req, [])


def value(spec: dict, data: bytes) -> Optional[float]:
    f = Field(int(spec["pos"]), int(spec["size"]), bool(spec.get("signed")))
    raw = f.raw(data)
    if raw is None:
        return None
    return round(raw * float(spec["scale"]) + float(spec["offset"]), 3)


def column(spec: dict, req: str) -> str:
    unit = spec.get("unit") or ""
    name = spec["name"] + (", " + unit if unit else "")
    return f"{name} [{req}.{spec['pos']}]"


# --- вывод ---------------------------------------------------------------------------
def render_table(found: Dict[Tuple[int, str], Series], store: Dict[str, Dict[str, List[dict]]],
                 module_names: Dict[int, str]) -> str:
    if not found:
        return ("В записи нет чтений данных (22 DID / 21 LID). Пиши шину, пока сканер показывает "
                "экран живых данных, - не меньше 20-30 с и с изменением режима (ХХ - газ).")
    lines = ["ЧТЕНИЯ ДАННЫХ СКАНЕРОМ (что меняется в ответах):"]
    for (tx, req), series in sorted(found.items()):
        t0, t1 = series[0][0], series[-1][0]
        known = {(x["pos"], x["size"]): x for x in store.get(f"{tx:03X}", {}).get(req, [])}
        head = f"{module_names.get(tx, f'{tx:03X}')} {req}: {len(series)} ответов за {t1 - t0:.0f} с, длина {len(series[-1][1])}"
        fields = candidates(series)
        if not fields:
            lines.append(f"  {head} - ничего не меняется (константа или ждёт другого режима)")
            continue
        lines.append(f"  {head}")
        for f in fields:
            k = known.get((f.pos, f.size))
            tag = f" = {k['name']} (уже изучено)" if k else ""
            lines.append(f"    поле {f.key}: сырое {f.lo}..{f.hi}, разных {f.distinct}{tag}")
    lines.append("Назови, что показывал сканер: learn_label(capture, brand, request='22 F40C', "
                 "title='Обороты', unit='об/мин', shown='750-2500') - или по времени: shown='800@12.5; 2500@40'. "
                 "Поле мост подберёт сам (или field='3:2').")
    return "\n".join(lines)
