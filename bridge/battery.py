"""Тест АКБ, стартера и зарядки по напряжению на разъёме OBD (контакт 16).

Мастер включает зажигание, ждёт пару секунд и заводит; мост часто меряет напряжение
адаптером (а не блоком мотора - тот на пуске может «пропасть»), обороты спрашивает редко.
Здесь только разбор записи: напряжение до пуска, просадка и длительность прокрутки,
зарядка на холостом и под нагрузкой (фары, обогрев, вентилятор).

Пороги - обычные цеховые: до пуска с включённым зажиганием от 12.4 В, на прокрутке
не ниже 9.6 В, зарядка 13.5-14.8 В. Умная зарядка (BMW, VAG, Ford и другие после ~2010)
может держать на ХХ 12.7-13.2 В при полной АКБ и поднимать под нагрузкой - это не поломка.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import List, Optional, Tuple

Sample = Tuple[float, Optional[float], Optional[float]]     # (время, с; напряжение, В; обороты)

DIP = 0.8          # насколько ниже покоя должно упасть, чтобы это была прокрутка
RUN_RPM = 400.0    # обороты, с которых мотор считаем заведённым


@dataclass
class Result:
    rest: Optional[float] = None
    crank_start: Optional[float] = None
    crank_min: Optional[float] = None
    crank_seconds: Optional[float] = None
    started: bool = False
    start_at: Optional[float] = None
    run_v: Optional[float] = None
    load_v: Optional[float] = None
    peak_v: Optional[float] = None
    gaps: int = 0                       # сколько раз адаптер не дал напряжение (просел и перезапустился?)
    verdicts: List[Tuple[str, str]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _volts(rows: List[Sample]) -> List[float]:
    return [v for _, v, _ in rows if v is not None]


def crank_done(samples: List[Sample]) -> Optional[float]:
    """Когда мотор завёлся (время), или None. Нужен, чтобы знать, сколько ещё писать."""
    return analyze(samples, 0.0, verdicts=False).start_at


def analyze(samples: List[Sample], load_after: float = 0.0, verdicts: bool = True) -> Result:
    res = Result(gaps=sum(1 for _, v, _ in samples if v is None))
    volts = _volts(samples)
    if not volts:
        res.warnings.append("адаптер не даёт напряжение: этот тест через него невозможен")
        return res
    # покой: до первой просадки
    first = [v for v in volts[:max(3, len(volts) // 10)]]
    rest = median(first)
    dip_at = next((i for i, (_, v, _) in enumerate(samples) if v is not None and v < rest - DIP), None)
    pre = _volts(samples[:dip_at] if dip_at else samples)
    res.rest = round(median(pre or first), 2)
    if dip_at is None:
        running_at = next((i for i, (_, _, rpm) in enumerate(samples)
                           if rpm is not None and rpm >= RUN_RPM), None)
        if running_at is not None:
            running = [v for _, v, rpm in samples if v is not None and rpm is not None and rpm >= RUN_RPM]
            res.started = True
            res.run_v = round(median(running), 2) if running else None
            stopped = [v for _, v, rpm in samples[:running_at] if v is not None and rpm == 0]
            res.rest = round(median(stopped), 2) if stopped else None
            res.warnings.append("есть обороты работающего мотора, просадка на пуске не записана - "
                                "заглуши, включи зажигание и повтори")
        elif verdicts:
            res.warnings.append("прокрутки не было: после старта теста заводи мотор (за 3-20 с)")
        if verdicts:
            _judge(res, load_after)
        return res
    res.crank_start = samples[dip_at][0]
    # конец прокрутки: обороты поднялись или пошла зарядка (выше покоя) - что раньше
    end = None
    for i in range(dip_at, len(samples)):
        ts, v, rpm = samples[i]
        if (rpm is not None and rpm >= RUN_RPM) or (v is not None and v >= res.rest + 0.3):
            end = i
            break
    window = samples[dip_at:end] if end is not None else samples[dip_at:]
    wv = _volts(window)
    res.crank_min = round(min(wv), 2) if wv else None
    if end is not None:
        res.started = True
        res.start_at = samples[end][0]
        res.crank_seconds = round(res.start_at - res.crank_start, 1)
        run = [s for s in samples[end:] if s[0] >= res.start_at + 2.0]          # 2 с на разгон генератора
        if load_after:
            idle = [s for s in run if s[0] < res.start_at + load_after]
            load = [s for s in run if s[0] >= res.start_at + load_after + 1.5]
            res.load_v = round(median(_volts(load)), 2) if _volts(load) else None
        else:
            idle = run
        res.run_v = round(median(_volts(idle)), 2) if _volts(idle) else None
        all_run = _volts(samples[end:])
        res.peak_v = round(max(all_run), 2) if all_run else None
    else:
        res.crank_seconds = round(samples[-1][0] - res.crank_start, 1)
    if verdicts:
        _judge(res, load_after)
    return res


def _judge(res: Result, load_after: float) -> None:
    v = res.verdicts
    if res.rest is not None:
        if res.rest < 12.0:
            v.append(("battery_low", f"до пуска {res.rest} В - АКБ разряжена: зарядить и повторить тест"))
        elif res.rest < 12.4:
            v.append(("battery_low", f"до пуска {res.rest} В - АКБ подразряжена (норма с зажиганием от 12.4 В)"))
    if res.crank_min is not None:
        if res.crank_min < 8.0:
            v.append(("battery_weak", f"на прокрутке просело до {res.crank_min} В - очень сильно: АКБ не держит "
                                      f"стартер, плохие клеммы/масса или стартер тянет лишнее"))
        elif res.crank_min < 9.6:
            v.append(("battery_weak", f"на прокрутке {res.crank_min} В (норма от 9.6 В) - АКБ теряет ёмкость "
                                      f"или плохой контакт на клеммах/массе"))
    if res.gaps:
        res.warnings.append(f"Пропуски измерения напряжения: {res.gaps}. Напряжение в эти моменты неизвестно.")
    if res.crank_start is not None and not res.started:
        v.append(("no_start", f"крутил {res.crank_seconds} с и не завёлся - причина в моторе (топливо, "
                              f"зажигание, датчики), если просадка в норме"))
    elif res.crank_seconds is not None and res.crank_seconds > 3.0:
        v.append(("hard_start", f"прокрутка {res.crank_seconds} с - долго (обычно до 2 с): мотор плохо "
                                f"заводится - проверь топливо и зажигание; АКБ тут может быть ни при чём"))
    if res.started and res.run_v is not None:
        if res.run_v < 12.7:
            v.append(("charging", f"на работающем {res.run_v} В - зарядки нет"))
        elif res.run_v < 13.4 and res.load_v is None:
            v.append(("smart_or_weak", f"на ХХ {res.run_v} В: у машин с умной зарядкой это бывает нормой - "
                                       f"повтори с нагрузкой (load_after), напряжение должно подняться"))
    if res.load_v is not None and res.load_v < 13.0:
        v.append(("charging", f"под нагрузкой {res.load_v} В - генератор не держит нагрузку"))
    if res.peak_v is not None and res.peak_v > 14.9:
        v.append(("overcharge", f"доходило до {res.peak_v} В - перезаряд: регулятор напряжения"))
    if not v:
        if res.gaps or res.crank_min is None or res.run_v is None or (load_after and res.load_v is None):
            v.append(("incomplete", "Замер неполный. Проверь связь с адаптером и повтори запись "
                                    "от включения зажигания до работы двигателя."))
        else:
            v.append(("ok", "АКБ, стартер и зарядка в норме"))


PLAN = {
    "battery_low": ["Зарядить АКБ и повторить тест", "Если быстро садится: ток утечки на заглушенной машине "
                    "(после засыпания блоков) - норма до ~50 мА"],
    "battery_weak": ["Клеммы и масса: осмотр, затяжка, падение напряжения на массе при прокрутке (норма до 0.3 В)",
                     "Нагрузочная вилка или тестер АКБ (ток холодной прокрутки против паспорта)",
                     "Если АКБ в норме, а просадка большая - ток стартера (клещи): тянет лишнее - стартер"],
    "no_start": ["full_check(symptoms='не заводится') - коды и данные мотора",
                 "Давление топлива, искра, синхронизация (датчики коленвала и распредвала)"],
    "hard_start": ["full_check(symptoms='долго заводится') - коды и данные мотора",
                   "Давление топлива после остановки (держит ли), датчик температуры ОЖ"],
    "charging": ["Ремень генератора и натяжитель", "Напряжение на клеммах АКБ и на выходе генератора на работающем",
                 "Предохранитель/провод возбуждения, коды блоков (у умной зарядки - блок управления генератором)"],
    "smart_or_weak": ["Повторить с нагрузкой: battery_test(load_after=10) - фары, обогрев, вентилятор"],
    "overcharge": ["Регулятор напряжения (обычно вместе с щёточным узлом генератора)",
                   "Масса генератора и двигателя: плохая масса тоже даёт лишнее напряжение"],
}


def render(res: Result) -> str:
    def f(x: Optional[float], unit: str = " В") -> str:
        return "?" if x is None else f"{x:g}{unit}"
    lines = [f"Тест АКБ и зарядки: до пуска {f(res.rest)}"
             + (f", прокрутка {f(res.crank_seconds, ' с')} с просадкой до {f(res.crank_min)}"
                if res.crank_start is not None else "")
             + (f", на ХХ {f(res.run_v)}" if res.run_v is not None else "")
             + (f", под нагрузкой {f(res.load_v)}" if res.load_v is not None else "") + "."]
    lines += ["ВНИМАНИЕ: " + w for w in res.warnings]
    lines.append("ВЫВОД:")
    lines += [f"  - {why}" for _, why in res.verdicts]
    order = ["charging", "overcharge", "battery_low", "battery_weak", "no_start", "hard_start", "smart_or_weak"]
    keys = sorted({k for k, _ in res.verdicts if k in PLAN}, key=order.index)
    if "charging" in keys and "battery_low" in keys:
        lines.append("  (АКБ подсела, скорее всего, потому что нет зарядки - начинай с генератора)")
    if keys:
        lines.append("ПЛАН:")
        steps: List[str] = []
        for k in keys:
            steps += [s for s in PLAN[k] if s not in steps]
        lines += [f"  {i}. {s}" for i, s in enumerate(steps, 1)]
    return "\n".join(lines)
