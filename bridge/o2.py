"""Тест лямбд на отклик и катализатора по задней лямбде (банк 1).

Мастер на прогретом моторе держит ровно 2500 об/мин ~10 с, потом 3 раза: бросает педаль на
3 с (отсечка топлива - смесь резко бедная) и снова 2500 на 3 с (обогащение - богатая).
Мост часто опрашивает обороты, дроссель и лямбды адресно одним запросом; здесь только разбор.

- передняя узкополосная на 2500 прыгает 0.1-0.9 В (раз в 1-2 с и чаще); на сбросе газа уходит
  к 0.1 В за доли секунды, на возврате - к 0.8 В; вялая - медленно и не до краёв; мёртвая стоит
  (0.45 В - напряжение смещения от блока: датчик не греется или нет сигнала);
- передняя широкополосная (λ): на 2500 около 1.00, на отсечке сразу уходит в бедную (λ > 1.2);
- задняя (после катализатора) на 2500 ровная 0.5-0.8 В; повторяет переднюю - катализатор не
  держит кислород (P0420); на отсечке через ~секунду уходит к 0.1 В, не уходит - вялая.
Опрос по OBD - 5-50 раз в секунду: тонкие времена (меньше ~0.2 с) не разрешить, но грубо
вялый датчик видно. Точные времена переключения блок мотора меряет сам (режим 06, diagnose).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import Dict, List, Optional, Tuple

Row = Dict[str, float]      # t, rpm, tps, f (передняя, В) или fl (передняя, λ), r (задняя, В), fuel

STEADY = (2100.0, 3000.0)   # «ровно 2500»
MID, HYST = 0.45, 0.05      # середина узкополосной и гистерезис для счёта переключений
LEAN_V, RICH_V = 0.2, 0.6
LEAN_L, BACK_L = 1.2, 1.0
SLOW = 1.5                  # с: дольше - вялый отклик (с запасом на редкий опрос)


@dataclass
class Cut:
    start: float
    end: Optional[float] = None          # когда вернули газ
    front_lean: Optional[float] = None   # через сколько передняя ушла в бедную, с
    rear_lean: Optional[float] = None    # через сколько задняя ушла в бедную, с
    front_back: Optional[float] = None   # через сколько после газа передняя снова богатая, с
    rear_min: Optional[float] = None
    length: float = 0.0


@dataclass
class Result:
    wide: bool = False
    seconds: float = 0.0
    rate: float = 0.0                    # опросов в секунду
    steady_s: float = 0.0
    f_min: Optional[float] = None
    f_max: Optional[float] = None
    f_med: Optional[float] = None
    f_cross: int = 0
    f_hz: Optional[float] = None
    r_min: Optional[float] = None
    r_max: Optional[float] = None
    r_cross: int = 0
    r_all_swing: Optional[float] = None
    r_all_med: Optional[float] = None
    cuts: List[Cut] = field(default_factory=list)
    open_loop: bool = False
    verdicts: List[Tuple[str, str]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _crossings(vals: List[float]) -> int:
    state, n = None, 0
    for v in vals:
        s = 1 if v > MID + HYST else 0 if v < MID - HYST else None
        if s is None:
            continue
        if state is not None and s != state:
            n += 1
        state = s
    return n


def _steady_runs(rows: List[Row]) -> List[List[Row]]:
    """Отрезки «ровно 2500» не короче 3 с."""
    runs, cur = [], []
    for r in rows:
        rpm, tps = r.get("rpm"), r.get("tps")
        ok = rpm is not None and STEADY[0] <= rpm <= STEADY[1] and (tps is None or tps >= 3)
        if ok:
            cur.append(r)
        else:
            if cur:
                runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    return [run for run in runs if run[-1]["t"] - run[0]["t"] >= 3.0]


def _cuts(rows: List[Row]) -> List[Cut]:
    """Сбросы газа с оборотов: от ~2500 педаль брошена (дроссель закрыт) и до нового газа."""
    cuts: List[Cut] = []
    high, cur = False, None
    for r in rows:
        rpm, tps = r.get("rpm"), r.get("tps")
        up = rpm is not None and rpm >= 2000 and (tps is None or tps >= 5)
        if cur is None:
            if up:
                high = True
            elif high and rpm is not None and ((tps is not None and tps <= 2) or (tps is None and rpm < 1800)):
                cur, high = Cut(start=r["t"]), False
        elif (tps is not None and tps >= 5) or (tps is None and rpm is not None and rpm >= 2000):
            cur.end = r["t"]
            cuts.append(cur)
            cur, high = None, up
    if cur is not None:
        cuts.append(cur)
    return cuts


def _measure(cut: Cut, rows: List[Row], wide: bool) -> None:
    last = rows[-1]["t"]
    stop = cut.end if cut.end is not None else last
    cut.length = round(stop - cut.start, 2)
    win = [r for r in rows if cut.start <= r["t"] <= stop]
    for r in win:
        f = r.get("fl" if wide else "f")
        lean = f is not None and (f >= LEAN_L if wide else f <= LEAN_V)
        if cut.front_lean is None and lean:
            cut.front_lean = round(r["t"] - cut.start, 2)
        rv = r.get("r")
        if rv is not None:
            cut.rear_min = rv if cut.rear_min is None else min(cut.rear_min, rv)
            if cut.rear_lean is None and rv <= 0.3:
                cut.rear_lean = round(r["t"] - cut.start, 2)
    if cut.end is not None:
        for r in rows:
            if r["t"] < cut.end or r["t"] > cut.end + 3.0:
                continue
            f = r.get("fl" if wide else "f")
            if f is not None and (f <= BACK_L if wide else f >= RICH_V):
                cut.front_back = round(r["t"] - cut.end, 2)
                break


def analyze(rows: List[Row], wide: bool = False, verdicts: bool = True) -> Result:
    res = Result(wide=wide)
    if len(rows) < 2:
        res.warnings.append("блок мотора почти не отвечал - разбирать нечего")
        return res
    res.seconds = round(rows[-1]["t"] - rows[0]["t"], 1)
    res.rate = round(len(rows) / res.seconds, 1) if res.seconds > 0 else 0.0
    key = "fl" if wide else "f"
    runs = _steady_runs(rows)
    res.steady_s = round(sum(run[-1]["t"] - run[0]["t"] for run in runs), 1)
    fvals = [r[key] for run in runs for r in run if r.get(key) is not None]
    rvals = [r["r"] for run in runs for r in run if r.get("r") is not None]
    if fvals:
        res.f_min, res.f_max, res.f_med = round(min(fvals), 3), round(max(fvals), 3), round(median(fvals), 3)
    if not wide:
        res.f_cross = sum(_crossings([r["f"] for r in run if r.get("f") is not None]) for run in runs)
        if res.steady_s > 0:
            res.f_hz = round(res.f_cross / 2 / res.steady_s, 2)
    if rvals:
        res.r_min, res.r_max = round(min(rvals), 3), round(max(rvals), 3)
        res.r_cross = sum(_crossings([r["r"] for r in run if r.get("r") is not None]) for run in runs)
    every_r = [r["r"] for r in rows if r.get("r") is not None]
    if every_r:
        res.r_all_swing = round(max(every_r) - min(every_r), 3)
        res.r_all_med = round(median(every_r), 3)
    res.open_loop = any(int(r["fuel"]) & 0x01 for run in runs for r in run if r.get("fuel") is not None)
    res.cuts = _cuts(rows)
    for cut in res.cuts:
        _measure(cut, rows, wide)
    if verdicts:
        _judge(res)
    return res


def done(rows: List[Row], wide: bool = False) -> bool:
    """Хватит записи: 8+ с ровных 2500 и три сброса газа с возвратом (и 2 с после)."""
    if not rows:
        return False
    runs = _steady_runs(rows)
    steady = sum(run[-1]["t"] - run[0]["t"] for run in runs)
    full = [c for c in _cuts(rows) if c.end is not None and rows[-1]["t"] >= c.end + 2.0]
    return steady >= 8.0 and len(full) >= 3


def _med(vals: List[float]) -> Optional[float]:
    return round(median(vals), 2) if vals else None


def _judge(res: Result) -> None:
    v = res.verdicts
    if res.steady_s < 5.0:
        res.warnings.append(f"ровных 2500 об/мин было {res.steady_s:g} с (нужно ~10): переднюю на оборотах не оценить")
    if res.open_loop:
        res.warnings.append("блок был в разомкнутом контуре (мотор холодный?) - лямбды проверяют на прогретом")
    if 0 < res.rate < 4:
        res.warnings.append(f"опрос редкий ({res.rate:g} раз/с): времена отклика грубые")
    long_cuts = [c for c in res.cuts if c.length >= 1.5]
    lean_ok = [c.front_lean for c in long_cuts if c.front_lean is not None]
    backs = [c.front_back for c in long_cuts if c.front_back is not None]
    swing = None if res.f_min is None else res.f_max - res.f_min
    alive = True
    if res.wide:
        if res.f_med is not None and not 0.95 <= res.f_med <= 1.05:
            res.warnings.append(f"на 2500 λ {res.f_med:g} - смесь не около 1.00: смотри коррекции (mixture_test)")
        if long_cuts and not lean_ok:
            alive = False
            v.append(("wb_slow", "широкополосная лямбда не ушла в бедную на сбросе газа - не реагирует "
                                 "(датчик, подогрев, проводка) или не было отсечки"))
        elif lean_ok and _med(lean_ok) > SLOW:
            v.append(("wb_slow", f"широкополосная уходит в бедную через {_med(lean_ok):g} с после сброса газа - вяло"))
        elif lean_ok:
            v.append(("o2_ok", f"передняя (широкополосная) живая: на 2500 λ {res.f_med:g}, на отсечке в бедную "
                               f"за {_med(lean_ok):g} с"))
    elif swing is not None:
        if swing < 0.15:
            alive = False
            bias = " - это напряжение смещения от блока: датчик не греется или нет сигнала" \
                if 0.4 <= (res.f_med or 0) <= 0.5 else ""
            v.append(("o2_dead", f"передняя лямбда стоит на {res.f_med:g} В{bias}"))
        else:
            why = []
            if swing < 0.5:
                why.append(f"размах всего {res.f_min:g}-{res.f_max:g} В (норма 0.1-0.9)")
            if res.f_hz is not None and res.f_hz < 0.3 and res.steady_s >= 5:
                why.append(f"переключается {res.f_hz:g} раз/с на 2500 (норма от ~0.5)")
            if lean_ok and _med(lean_ok) > SLOW:
                why.append(f"на сбросе газа в бедную за {_med(lean_ok):g} с")
            if backs and _med(backs) > SLOW:
                why.append(f"на газу в богатую за {_med(backs):g} с")
            if why:
                v.append(("o2_lazy", "передняя лямбда вялая: " + "; ".join(why)))
            else:
                v.append(("o2_ok", f"передняя лямбда живая: {res.f_min:g}-{res.f_max:g} В"
                                   + (f", {res.f_hz:g} раз/с на 2500" if res.f_hz is not None else "")
                                   + (f", на отсечке в бедную за {_med(lean_ok):g} с" if lean_ok else "")))
    if alive and not lean_ok and (swing is None or swing >= 0.15 or res.wide):
        res.warnings.append("сброса газа с отсечкой не видно: с 2500 резко брось педаль и подержи 3 с - 3 раза")
    # задняя и катализатор
    if res.r_all_swing is not None:
        proof = [c for c in long_cuts if c.front_lean is not None and c.front_lean <= 1.0 and c.length >= 2.0]
        if proof and res.r_all_swing < 0.05:
            v.append(("rear_dead", f"задняя лямбда стоит на {res.r_all_med:g} В всю запись, даже на отсечке - "
                                   "не работает (датчик, подогрев, проводка)"))
            return
        if res.r_min is not None and res.steady_s >= 5:
            r_swing = res.r_max - res.r_min
            mirror = res.r_cross >= max(3, 0.6 * res.f_cross) if not res.wide else res.r_cross >= 3
            if r_swing >= 0.4 and mirror:
                v.append(("cat_weak", f"задняя повторяет переднюю: на 2500 {res.r_min:g}-{res.r_max:g} В, "
                                      f"{res.r_cross} переключений - катализатор не держит кислород"))
        if proof and all(c.rear_min is not None and c.rear_min >= 0.45 for c in proof):
            v.append(("rear_lazy", "задняя лямбда не ушла в бедную на отсечке (передняя ушла) - вялая или не работает"))
        elif not any(k == "cat_weak" for k, _ in v):
            lags = [c.rear_lean for c in proof if c.rear_lean is not None]
            judged = alive and (res.wide or res.f_cross >= 6)    # катализатор видно, только когда передняя работает
            if res.r_min is not None and res.steady_s >= 5:
                v.append(("rear_ok", f"задняя ровная на 2500 ({res.r_min:g}-{res.r_max:g} В)"
                                     + (f", на отсечке в бедную за {_med(lags):g} с" if lags else "")
                                     + (" - катализатор держит" if judged else
                                        "; катализатор оценить нельзя, пока не работает передняя")))


PLAN = {
    "o2_dead": ["Подогрев лямбды: сопротивление (обычно единицы Ом), питание и масса на разъёме; коды P0030-P0034, P0135",
                "Сигнальный провод и масса датчика; подсос воздуха перед датчиком (прокладка, трещина коллектора)",
                "Заменить передний датчик"],
    "o2_lazy": ["Исключить подсос выхлопа перед датчиком и пропуски зажигания",
                "Датчик отравлен или изношен (пробег 100-150 тыс. км, масло или антифриз в выхлопе) - заменить"],
    "wb_slow": ["Подогрев широкополосной: коды P0030-P0034, P0135, питание и масса",
                "Проводка до блока (у ШДК 5-6 проводов), подсос выхлопа перед датчиком",
                "Заменить передний датчик"],
    "cat_weak": ["Сначала исключить пропуски, бедную/богатую смесь и подсос выхлопа до заднего датчика - они дают ложный P0420",
                 "Пирометр на прогретом: выход катализатора заметно горячее входа (обычно на 20-50 °C)",
                 "Самопроверка катализатора в режиме 06 (diagnose) - запас до предела",
                 "Всё остальное в норме - менять катализатор"],
    "rear_lazy": ["Задний датчик: подогрев (P0036-P0038, P0141) и сигнал на сбросе газа (obd_live 15)",
                  "Заменить задний датчик - с вялым задним P0420 бывает ложным"],
    "rear_dead": ["Задний датчик: подогрев (P0036-P0038, P0141), разъём и проводка",
                  "Заменить задний датчик"],
}
ORDER = ["o2_dead", "wb_slow", "o2_lazy", "rear_dead", "rear_lazy", "cat_weak"]


def render(res: Result) -> str:
    head = f"Тест лямбд (банк 1), {res.seconds:g} с, опрос {res.rate:g} раз/с: ровно 2500 - {res.steady_s:g} с"
    full = [c for c in res.cuts if c.length >= 1.5]
    head += f", сбросов газа {len(full)}."
    lines = [head]
    if res.f_min is not None:
        unit = "" if res.wide else " В"
        lines.append(f"  передняя{' (λ)' if res.wide else ''}: {res.f_min:g}-{res.f_max:g}{unit}"
                     + (f", {res.f_hz:g} раз/с" if res.f_hz is not None else ""))
    if res.r_min is not None:
        lines.append(f"  задняя: {res.r_min:g}-{res.r_max:g} В, переключений {res.r_cross}")
    for i, c in enumerate(full, 1):
        bits = [f"в бедную за {c.front_lean:g} с" if c.front_lean is not None else "в бедную не ушла"]
        if c.rear_min is not None:
            bits.append(f"задняя за {c.rear_lean:g} с" if c.rear_lean is not None else f"задняя до {c.rear_min:g} В")
        if c.front_back is not None:
            bits.append(f"на газу в богатую за {c.front_back:g} с")
        lines.append(f"  сброс {i}: передняя " + ", ".join(bits))
    lines += ["ВНИМАНИЕ: " + w for w in res.warnings]
    lines.append("ВЫВОД:")
    lines += [f"  - {text}" for _, text in res.verdicts] or ["  - данных для вывода мало"]
    keys = sorted({k for k, _ in res.verdicts if k in PLAN}, key=ORDER.index)
    if keys:
        lines.append("ПЛАН:")
        steps: List[str] = []
        for k in keys:
            steps += [s for s in PLAN[k] if s not in steps]
        lines += [f"  {i}. {s}" for i, s in enumerate(steps, 1)]
    return "\n".join(lines)
