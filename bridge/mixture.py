"""Двухэтапный тест смеси: холостой ход и 2500 об/мин в одном разборе.

Старое правило диагностов: коррекция топливоподачи на ХХ и на 2500 разводит причины.
- На ХХ сильно бедно, на 2500 почти норма - подсос неучтённого воздуха (на ХХ лишний воздух
  - большая доля всего расхода, на оборотах - малая).
- Бедно и там, и там, или беднеет с ростом расхода - недолив топлива (насос, фильтр, регулятор,
  форсунки) или ДМРВ занижает.
- Богато только на ХХ - подтекает форсунка, высокое давление на ХХ, открыт клапан продувки,
  бензин в масле. Богато везде - ДМРВ завышает, высокое давление топлива, форсунки.
Суммарная коррекция = краткосрочная + долгосрочная, норма примерно ±10 %.

Здесь только разбор: собранные круги опроса -> вывод. Опрос машины - в server.mixture_test.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .diagnose import CAUSES

IDLE = (500.0, 1100.0)        # что считаем холостым
HIGH = (2200.0, 2900.0)       # что считаем «держит 2500»
LIMIT = 10.0                  # суммарная коррекция в норме, %
DROP = 8.0                    # насколько должна «уйти» коррекция, чтобы это был подсос

Sample = Dict[str, float]     # {"t": с, "rpm":, "stft1":, "ltft1":, "stft2":, "ltft2":, "maf":, ...}


def phase_of(rpm: Optional[float]) -> str:
    if rpm is None:
        return ""
    if IDLE[0] <= rpm <= IDLE[1]:
        return "idle"
    if HIGH[0] <= rpm <= HIGH[1]:
        return "high"
    return ""


def durations(samples: List[Sample]) -> Dict[str, float]:
    """Сколько секунд мотор провёл на ХХ и на 2500 (по соседним кругам в одной фазе)."""
    out = {"idle": 0.0, "high": 0.0}
    for a, b in zip(samples, samples[1:]):
        pa, pb = phase_of(a.get("rpm")), phase_of(b.get("rpm"))
        if pa and pa == pb:
            out[pa] += max(0.0, b["t"] - a["t"])
    return out


def done(samples: List[Sample], hold: float) -> bool:
    d = durations(samples)
    return d["idle"] >= hold and d["high"] >= hold


def _settled(samples: List[Sample], phase: str) -> List[Sample]:
    """Круги фазы без первой четверти каждого куска: коррекции успевают отработать."""
    runs: List[List[Sample]] = []
    for s in samples:
        if phase_of(s.get("rpm")) == phase:
            if runs and runs[-1] and runs[-1][-1] is prev:
                runs[-1].append(s)
            else:
                runs.append([s])
        prev = s
    out: List[Sample] = []
    for run in runs:
        out += run[len(run) // 4:]
    return out


def _mean(rows: List[Sample], key: str) -> Optional[float]:
    vals = [r[key] for r in rows if r.get(key) is not None]
    return round(sum(vals) / len(vals), 1) if vals else None


@dataclass
class Bank:
    n: int
    idle: Optional[float]           # суммарная коррекция на ХХ, %
    high: Optional[float]           # на 2500, %
    idle_parts: Tuple[Optional[float], Optional[float]] = (None, None)
    high_parts: Tuple[Optional[float], Optional[float]] = (None, None)


@dataclass
class Result:
    seconds: Dict[str, float]
    rpm: Dict[str, Optional[float]]
    banks: List[Bank]
    maf: Dict[str, Optional[float]]
    map_kpa: Dict[str, Optional[float]]
    coolant: Optional[float]
    warnings: List[str] = field(default_factory=list)
    verdicts: List[Tuple[str, str]] = field(default_factory=list)   # (ключ причины, довод)
    facts: List[str] = field(default_factory=list)


def _bank(rows_idle: List[Sample], rows_high: List[Sample], n: int) -> Optional[Bank]:
    st, lt = f"stft{n}", f"ltft{n}"
    parts_i = (_mean(rows_idle, st), _mean(rows_idle, lt))
    parts_h = (_mean(rows_high, st), _mean(rows_high, lt))
    if None in parts_i and None in parts_h:
        return None

    def total(p: Tuple[Optional[float], Optional[float]]) -> Optional[float]:
        return None if None in p else round(p[0] + p[1], 1)
    return Bank(n, total(parts_i), total(parts_h), parts_i, parts_h)


def judge(b: Bank) -> Tuple[str, str]:
    """(ключ причины или 'ok', объяснение) по одному ряду."""
    i, h = b.idle, b.high
    tag = f"ряд {b.n}: ХХ {i:+.1f}%, 2500 {h:+.1f}%" if i is not None and h is not None else ""
    if i is None or h is None:
        return "", ""
    if abs(i) <= LIMIT and abs(h) <= LIMIT:
        return "ok", f"{tag} - смесь в норме"
    if i > LIMIT and h <= i - DROP and h <= LIMIT:
        return "vacuum_leak", f"{tag}: бедно на ХХ, на оборотах уходит к норме - подсос воздуха"
    if i > LIMIT or h > LIMIT:
        if h >= i - 3:
            return "fuel_delivery", (f"{tag}: бедно и не уходит на оборотах (или беднеет с расходом) - "
                                     f"недолив топлива или ДМРВ занижает")
        return "vacuum_leak", f"{tag}: бедно, на оборотах меньше - похоже на подсос"
    if i < -LIMIT and h >= i + DROP and h >= -LIMIT:
        return "rich", (f"{tag}: богато только на ХХ - подтекает форсунка, высокое давление на ХХ, "
                        f"открыт клапан продувки или бензин в масле")
    return "rich", f"{tag}: богато - ДМРВ завышает, высокое давление топлива или форсунки"


def analyze(samples: List[Sample], hold: float = 10.0) -> Result:
    secs = durations(samples)
    idle_rows, high_rows = _settled(samples, "idle"), _settled(samples, "high")
    res = Result(secs, {"idle": _mean(idle_rows, "rpm"), "high": _mean(high_rows, "rpm")},
                 [b for b in (_bank(idle_rows, high_rows, 1), _bank(idle_rows, high_rows, 2)) if b],
                 {"idle": _mean(idle_rows, "maf"), "high": _mean(high_rows, "maf")},
                 {"idle": _mean(idle_rows, "map"), "high": _mean(high_rows, "map")},
                 max((s["ect"] for s in samples if s.get("ect") is not None), default=None))
    if secs["idle"] < hold:
        res.warnings.append(f"холостой пойман только {secs['idle']:.0f} с из {hold:.0f}")
    if secs["high"] < hold:
        res.warnings.append(f"2500 об/мин пойманы только {secs['high']:.0f} с из {hold:.0f} - "
                            f"держи 2200-2900 ровно")
    if res.coolant is not None and res.coolant < 70:
        res.warnings.append(f"мотор не прогрет (ОЖ {res.coolant:.0f} °C): коррекции не показательны, "
                            f"повтори после прогрева до 80-90 °C")
    loops = [int(s["fuelsys"]) for s in idle_rows + high_rows if s.get("fuelsys") is not None]
    if loops and sum(1 for x in loops if x & 0x02) < len(loops) * 0.7:
        res.warnings.append("блок большую часть теста не в замкнутом контуре по лямбде - "
                            "коррекции не показательны (холодный мотор, ошибка лямбды?)")
    for b in res.banks:
        key, why = judge(b)
        if key:
            res.verdicts.append((key, why))
    if len(res.banks) == 2 and all(b.idle is not None for b in res.banks):
        b1, b2 = res.banks
        if abs(b1.idle - b2.idle) > LIMIT or (b1.high is not None and b2.high is not None
                                              and abs(b1.high - b2.high) > LIMIT):
            worse = max(res.banks, key=lambda b: abs(b.idle or 0))
            res.facts.append(f"ряды расходятся больше чем на {LIMIT:.0f} % - причина на ряду "
                             f"{worse.n} (подсос или форсунка этого ряда), а не общая (ДМРВ, давление)")
    o2 = [s["o2"] for s in high_rows if s.get("o2") is not None]
    if len(o2) >= 5 and not res.warnings:
        span = max(o2) - min(o2)
        if span < 0.2:
            res.verdicts.append(("o2_sensor", f"датчик кислорода до катализатора на 2500 почти не "
                                              f"меняется ({min(o2):.2f}-{max(o2):.2f} В) - застыл или вялый"))
        else:
            res.facts.append(f"датчик кислорода Б1Д1 на 2500 ходит {min(o2):.2f}-{max(o2):.2f} В - живой")
    return res


def _plan(keys: List[str]) -> List[str]:
    out, seen = [], set()
    for key in keys:
        if key in seen or key not in CAUSES:
            continue
        seen.add(key)
        for cost, what, good, bad in CAUSES[key][1]:
            if "2500" in what:          # этот шаг тест уже сделал
                continue
            price = {1: "быстро", 2: "с прибором", 3: "долго/дорого"}[cost]
            out.append(f"[{price}] {what}. Норма: {good}. Если нет: {bad}.")
    return out


def render(res: Result) -> str:
    def f(v: Optional[float], unit: str = "") -> str:
        return "?" if v is None else f"{v:g}{unit}"
    def rpm(v: Optional[float]) -> str:
        return "?" if v is None else f"{v:.0f}"

    def pct(v: Optional[float]) -> str:
        return "?" if v is None else f"{v:+.1f}%"
    lines = [f"Тест смеси: ХХ {res.seconds['idle']:.0f} с ({rpm(res.rpm['idle'])} об/мин), "
             f"2500 - {res.seconds['high']:.0f} с ({rpm(res.rpm['high'])} об/мин)"
             + (f", ОЖ {res.coolant:g} °C" if res.coolant is not None else "") + "."]
    for b in res.banks:
        ip, hp = b.idle_parts, b.high_parts
        lines.append(f"Ряд {b.n}: суммарная коррекция ХХ {pct(b.idle)} (кратк {pct(ip[0])}, долг {pct(ip[1])}), "
                     f"2500 {pct(b.high)} (кратк {pct(hp[0])}, долг {pct(hp[1])})")
    if res.maf["idle"] is not None or res.maf["high"] is not None:
        lines.append(f"ДМРВ: ХХ {f(res.maf['idle'])} г/с, 2500 {f(res.maf['high'])} г/с")
    if res.map_kpa["idle"] is not None:
        lines.append(f"Давление во впуске: ХХ {f(res.map_kpa['idle'])} кПа, 2500 {f(res.map_kpa['high'])} кПа")
    lines += ["Факт: " + x for x in res.facts]
    lines += ["ВНИМАНИЕ: " + w for w in res.warnings]
    bad = [(k, why) for k, why in res.verdicts if k not in ("ok", "")]
    if not res.verdicts:
        lines.append("ВЫВОД: данных на обе фазы не хватило - повтори: ХХ 15 с, потом ровно 2500 15 с.")
        return "\n".join(lines)
    lines.append("ВЫВОД:")
    lines += [f"  - {why}" for _, why in res.verdicts]
    if not bad:
        lines.append("  Смесь в норме на обеих фазах: подсос и недолив по коррекциям не видны.")
        return "\n".join(lines)
    lines.append("ПЛАН (кратчайший путь, от быстрого и дешёвого):")
    keys = [k for k, _ in bad]
    if "fuel_delivery" in keys:
        keys.append("maf_under")          # недолив и заниженный ДМРВ выглядят одинаково
    lines += [f"  {i}. {step}" for i, step in enumerate(_plan(keys), 1)]
    return "\n".join(lines)
