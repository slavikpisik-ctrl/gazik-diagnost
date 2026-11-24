"""Тест прогрева: кривая температуры ОЖ, когда открылся термостат, сколько до рабочей.

Мост раз в пару секунд пишет температуру ОЖ (PID 05), обороты, скорость, температуру воздуха
на впуске и наружного (если блок их даёт), масла, нагрузку и состояние топливной системы
(замкнутый контур по лямбде). Замер идёт фоном (jobs.py): прогрев - это минуты.

Как читать кривую:
- обычный термостат открывается около 82-92 °C: рост сменяется полкой, часто с провалом
  на несколько градусов (пошла холодная жидкость из радиатора), дальше держит 85-100 °C;
- электронный термостат (VAG, BMW, Mercedes и др.) на малой нагрузке держит 95-108 °C - норма;
- застрял открытым: растёт медленно и встаёт на 50-75 °C, на ходу ещё и падает (P0128);
- не открывается, стоит помпа или воздушная пробка: растёт выше 105-110 °C без полки;
- врёт датчик ОЖ: на остывшей машине сильно расходится с воздухом; скачки на 10+ °C за
  секунды; -40 °C - обрыв цепи, 140 °C и выше - замыкание.
"""
from __future__ import annotations

import csv
import time
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median
from typing import Callable, Dict, List, Optional, Tuple

from .jobs import BUSY, Job, locked, mmss

Row = Dict[str, float]      # t, ect, rpm, speed, iat, amb, oil, load, fuel

OPEN_MIN = 70.0     # полка ниже - не штатное открытие, а застрявший или ранний термостат
STUCK_REG = 75.0    # держит ниже - термостат открыт
LOW_REG = 80.0      # держит ниже - низковато
HIGH_REG = 100.0    # держит выше - норма только для электронного термостата
HOT = 108.0         # предупредить мастера
OVERHEAT = 112.0    # остановить тест: глушить мотор
JUMP = 10.0         # скачок показаний ОЖ за пару секунд - датчик или проводка
AFTER_OPEN = 150.0  # сколько писать после открытия, чтобы увидеть, как держит
PLATEAU = 300.0     # сколько стоять ниже 75 °C, чтобы назвать термостат открытым
RUN_RPM = 300.0     # ниже - мотор заглушен
IDLE_HIGH = 1050.0  # прогретый ХХ выше - подозрительно
BIN = 10.0          # кривую разбираем по 10-секундным медианам: меньше шума и быстро

COLUMNS = [("t", "время, с"), ("ect", "ОЖ, °C"), ("rpm", "обороты"), ("speed", "скорость, км/ч"),
           ("iat", "воздух на впуске, °C"), ("amb", "наружный воздух, °C"), ("oil", "масло, °C"),
           ("load", "нагрузка, %"), ("fuel", "топливная система")]


def _valid(v: Optional[float]) -> bool:
    return v is not None and -39.0 < v < 139.0


def _bins(rows: List[Row]) -> List[Tuple[float, float]]:
    """Кривая ОЖ по 10-секундным медианам: (среднее время, медиана)."""
    out: List[Tuple[float, float]] = []
    cur, ts, vs = None, [], []
    for r in rows:
        v = r.get("ect")
        if not _valid(v):
            continue
        k = int(r["t"] // BIN)
        if cur is not None and k != cur:
            out.append((sum(ts) / len(ts), median(vs)))
            ts, vs = [], []
        cur = k
        ts.append(r["t"])
        vs.append(float(v))
    if ts:
        out.append((sum(ts) / len(ts), median(vs)))
    return out


def _slope(pts: List[Tuple[float, float]], t0: float, t1: float) -> Optional[float]:
    """Наклон, °C/мин, по точкам в окне [t0, t1] (наименьшие квадраты)."""
    win = [(t, v) for t, v in pts if t0 <= t <= t1]
    if len(win) < 3 or win[-1][0] - win[0][0] < 20:
        return None
    n = len(win)
    mt = sum(t for t, _ in win) / n
    mv = sum(v for _, v in win) / n
    den = sum((t - mt) ** 2 for t, _ in win)
    if den <= 0:
        return None
    return 60.0 * sum((t - mt) * (v - mv) for t, v in win) / den


def find_open(rows: List[Row]) -> Optional[Tuple[float, float]]:
    """Когда открылся термостат: (время, температура) или None.
    Шёл рост, и после точки выше OPEN_MIN рост встал (почти ноль) или пошёл провал на 2+ °C -
    в мотор пошла холодная жидкость из радиатора. Если потом снова выросло на 6+ °C - это
    была не полка (например, включили печку), ищем дальше."""
    pts = _bins(rows)
    for i, (t, v) in enumerate(pts):
        if v < OPEN_MIN:
            continue
        before = _slope(pts, t - 120, t)
        if before is None or before < 0.8:
            continue
        if v - min(x for tt, x in pts if t - 300 <= tt <= t) < 4.0:
            continue                        # не прогрев, а колебания тёплого мотора
        later = [x for tt, x in pts[i + 1:] if tt <= t + 90]
        if not later or pts[-1][0] < t + 30:
            return None                     # после этой точки ещё мало записи
        after = _slope(pts, t, t + 60)
        dipped = min(later) <= v - 2.0
        flat = after is not None and after <= 0.5 and after <= before / 3
        if not (dipped or flat):
            continue
        if not dipped and max(x for tt, x in pts[i + 1:] if tt <= t + 240) > v + 6.0:
            continue                        # полка без провала, а потом снова рост - не открытие
        peak_t, peak_v = max(((tt, x) for tt, x in pts if t - 30 <= tt <= t + 60), key=lambda p: (p[1], -p[0]))
        return peak_t, peak_v
    return None


def plateau(rows: List[Row]) -> Optional[float]:
    """Встала ниже 75 °C и стоит PLATEAU секунд: температура полки или None."""
    pts = _bins(rows)
    if len(pts) < 6 or pts[-1][0] - pts[0][0] < PLATEAU + 180:
        return None
    t_end = pts[-1][0]
    win = [v for t, v in pts if t >= t_end - PLATEAU]
    s = _slope(pts, t_end - PLATEAU, t_end)
    if s is None or abs(s) > 0.3:
        return None
    level = median(win)
    if 40.0 <= level < STUCK_REG and max(win) - min(win) <= 6.0:
        return round(level, 1)
    return None


def cooled_on_road(rows: List[Row]) -> Optional[Tuple[float, float]]:
    """На ходу (скорость 30+) последние 2 мин ниже 75 °C и на 8+ °C ниже пика: (пик, сейчас)."""
    pts = [(r["t"], float(r["ect"]), r.get("speed")) for r in rows if _valid(r.get("ect"))]
    if len(pts) < 10 or pts[-1][0] - pts[0][0] < 240:
        return None
    peak = max(v for _, v, _ in pts)
    if peak < 55.0:
        return None
    t_end = pts[-1][0]
    tail = [(v, s) for t, v, s in pts if t >= t_end - 120]
    if len(tail) < 10 or not all(s is not None and s >= 30 for _, s in tail):
        return None
    top = max(v for v, _ in tail)
    if top < STUCK_REG and top <= peak - 8.0:
        return peak, round(median(v for v, _ in tail), 1)
    return None


def _sensor(rows: List[Row]) -> Tuple[Optional[str], int, Optional[Tuple[float, float]]]:
    """(постоянный отказ цепи или None, сколько скачков/пропаданий, пример скачка)."""
    raw = [float(r["ect"]) for r in rows if r.get("ect") is not None]
    bad = [v for v in raw if not _valid(v)]
    steady = None
    if raw and len(bad) >= max(3, len(raw) * 0.5):
        steady = ("обрыв: показывает -40 °C" if sum(1 for v in bad if v <= -39) * 2 >= len(bad)
                  else "замыкание: показывает 140 °C и выше")
    jumps, example = len(bad) if steady is None else 0, None
    pts = [(r["t"], float(r["ect"])) for r in rows if _valid(r.get("ect"))]
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t1 - t0 <= 4.0 and abs(v1 - v0) >= JUMP:
            jumps += 1
            example = example or (v0, v1)
    return steady, jumps, example


@dataclass
class Result:
    seconds: float = 0.0
    start_ect: Optional[float] = None
    end_ect: Optional[float] = None
    max_ect: Optional[float] = None
    air: Optional[float] = None
    air_src: str = ""
    oil_end: Optional[float] = None
    t60: Optional[float] = None
    t80: Optional[float] = None
    rate: Optional[float] = None        # средний рост до открытия (или до конца), °C/мин
    recent: Optional[float] = None      # наклон за последние 2 мин, °C/мин
    open_at: Optional[float] = None
    open_temp: Optional[float] = None
    reg: Optional[Tuple[float, float, float]] = None     # держит: медиана, мин, макс
    dip: Optional[float] = None         # насколько упала сразу после открытия, °C
    plateau: Optional[float] = None
    cooled: Optional[Tuple[float, float]] = None
    closed_at: Optional[float] = None
    has_fuel: bool = False
    fuel_fail: bool = False
    fuel_fault: bool = False
    idle_cold: Optional[float] = None
    idle_warm: Optional[float] = None
    ran: bool = True                    # мотор работал (обороты видны или не читаются)
    run_from: float = 0.0               # когда завели, с от начала записи
    driving: bool = False
    sensor: Optional[str] = None
    jumps: int = 0
    jump_example: Optional[Tuple[float, float]] = None
    reason: str = ""
    verdicts: List[Tuple[str, str]] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def cold_start(self) -> bool:
        if self.start_ect is None:
            return False
        if self.air is not None:
            return self.start_ect <= self.air + 8.0
        return self.start_ect < 40.0


def _first(rows: List[Row], key: str) -> Optional[float]:
    return next((float(r[key]) for r in rows[:3] if r.get(key) is not None), None)


def analyze(rows: List[Row], reason: str = "", verdicts: bool = True) -> Result:
    res = Result(reason=reason)
    if not rows:
        res.warnings.append("блок мотора не дал ни одного замера")
        return res
    res.seconds = rows[-1]["t"]
    res.sensor, res.jumps, res.jump_example = _sensor(rows)
    ects = [(r["t"], float(r["ect"])) for r in rows if _valid(r.get("ect"))]
    amb, iat = _first(rows, "amb"), _first(rows, "iat")
    res.air, res.air_src = (amb, "наружный") if amb is not None else (iat, "на впуске") if iat is not None else (None, "")
    oil = [float(r["oil"]) for r in rows if r.get("oil") is not None]
    res.oil_end = oil[-1] if oil else None
    res.driving = any((r.get("speed") or 0) >= 10 for r in rows)
    fuel = [(r["t"], int(r["fuel"])) for r in rows if r.get("fuel") is not None]
    res.has_fuel = any(f for _, f in fuel)
    res.closed_at = next((t for t, f in fuel if f & 0x12), None)
    res.fuel_fail = any(f & 0x08 for _, f in fuel)
    res.fuel_fault = any(f & 0x10 for _, f in fuel)
    running = [r for r in rows if (r.get("rpm") or 0) >= RUN_RPM]
    if any(r.get("rpm") is not None for r in rows):
        res.ran = bool(running)
        res.run_from = running[0]["t"] if running else 0.0
    cold = [r["rpm"] for r in running if r["t"] <= res.run_from + 30]
    res.idle_cold = round(median(cold)) if cold else None
    warm = [r["rpm"] for r in running if _valid(r.get("ect")) and r["ect"] >= LOW_REG
            and (r.get("speed") or 0) == 0]
    res.idle_warm = round(median(warm)) if len(warm) >= 10 else None
    if ects:
        res.start_ect, res.end_ect = ects[0][1], ects[-1][1]
        res.max_ect = max(v for _, v in ects)
        res.t60 = next((t for t, v in ects if v >= 60), None)
        res.t80 = next((t for t, v in ects if v >= LOW_REG), None)
        pts = _bins(rows)
        res.recent = _slope(pts, pts[-1][0] - 120, pts[-1][0]) if pts else None
        found = find_open(rows)
        if found:
            res.open_at, res.open_temp = found
            after = [v for t, v in ects if t >= res.open_at + 30]
            if len(after) >= 8:
                res.reg = (round(median(after), 1), min(after), max(after))
            right = [v for t, v in ects if res.open_at <= t <= res.open_at + 120]
            res.dip = round(res.open_temp - min(right), 1) if right else None
        else:
            res.plateau = plateau(rows)
            res.cooled = cooled_on_road(rows)
        until = res.open_at if res.open_at is not None else ects[-1][0]
        upto = res.open_temp if res.open_temp is not None else ects[-1][1]
        since = [(t, x) for t, x in ects if t >= res.run_from] or ects
        if until - since[0][0] >= 60:
            res.rate = round((upto - since[0][1]) / ((until - since[0][0]) / 60.0), 1)
    if verdicts:
        _judge(res, ects)
    return res


def _judge(res: Result, ects: List[Tuple[float, float]]) -> None:
    v = res.verdicts
    if res.sensor:
        v.append(("ect_circuit", f"датчик ОЖ - {res.sensor}: цепь датчика (разъём, провод, сам датчик); "
                                 f"по такому сигналу термостат не проверить"))
        return
    if not ects:
        res.warnings.append("температура ОЖ не читалась - разбирать нечего")
        return
    if not res.ran:
        res.warnings.append("мотор так и не завели: тест прогрева идёт на работающем моторе")
        return
    if res.jumps:
        ex = res.jump_example
        v.append(("ect_jumps", f"показания ОЖ скачут или пропадают ({res.jumps} раз"
                               + (f", например {ex[0]:g} -> {ex[1]:g} °C за пару секунд" if ex else "")
                               + ") - разъём, провод или датчик ОЖ"))
    if res.air is not None and res.start_ect is not None and res.start_ect < res.air - 8.0:
        v.append(("ect_bias", f"в начале ОЖ {res.start_ect:g} °C, а воздух ({res.air_src}) {res.air:g} °C - "
                              f"если машина постояла 6+ ч, они сходятся ±5 °C: датчик ОЖ занижает "
                              f"(отсюда богатая смесь, высокий ХХ, P0128/P0125)"))
    frost = res.air is not None and res.air < 0
    if res.max_ect is not None and res.max_ect >= OVERHEAT:
        why = ("термостат открывался, а температура всё равно ушла вверх - вентилятор, радиатор, помпа"
               if res.open_at is not None else
               "росла без полки - термостат не открывается, стоит помпа или воздушная пробка")
        v.append(("overheat", f"ОЖ дошла до {res.max_ect:g} °C - ПЕРЕГРЕВ, тест остановлен: {why}"))
    elif res.open_at is not None:
        med = res.reg[0] if res.reg else None
        if res.open_temp is not None and res.open_temp < STUCK_REG:
            v.append(("thermostat_early", f"термостат открылся уже при {res.open_temp:g} °C - рано: "
                                          f"застрял приоткрытым или стоит не тот"))
        if med is not None and med < STUCK_REG:
            v.append(("thermostat_open", f"после открытия{' на ходу' if res.driving else ''} держит всего "
                                         f"{med:g} °C - термостат не закрывается (застрял открытым)"))
        elif med is not None and med < LOW_REG:
            v.append(("thermostat_low", f"после открытия держит {med:g} °C - низковато (обычно 85-100 °C): "
                                        f"термостат не закрывается до конца; на ходу упадёт ниже 75 °C - менять"))
        elif med is not None and med > HIGH_REG:
            v.append(("hot_reg", f"держит {med:g} °C: для электронного термостата (VAG, BMW, Mercedes и др.) "
                                 f"на малой нагрузке это норма; для обычного многовато - вентилятор, радиатор"))
        if not any(k.startswith("thermostat") or k == "hot_reg" for k, _ in v):
            held = f" и держит {med:g} °C" if med is not None else ""
            v.append(("thermostat_ok", f"термостат открылся при {res.open_temp:g} °C на {mmss(res.open_at)}"
                                       f"{held} - в норме"))
    elif res.cooled is not None:
        v.append(("thermostat_open", f"на ходу температура упала с {res.cooled[0]:g} до {res.cooled[1]:g} °C - "
                                     f"термостат открыт (застрял)"))
    elif res.plateau is not None:
        v.append(("thermostat_open", f"встала на {res.plateau:g} °C и не растёт {PLATEAU / 60:.0f} мин - "
                                     f"термостат открыт (застрял) или датчик ОЖ занижает"
                                     + ("; в мороз дизель на ХХ может так стоять и с исправным - проверь на ходу"
                                        if frost else "")))
    elif res.start_ect is not None and res.start_ect >= STUCK_REG:
        tail = [x for t, x in ects if t >= ects[0][0] + 60] or [x for _, x in ects]
        held = median(tail)
        if held < STUCK_REG:
            v.append(("thermostat_open", f"тёплый мотор остывает на работающем до {held:g} °C - термостат открыт"))
        else:
            v.append(("warm", f"мотор был уже тёплый ({res.start_ect:g} °C), держит {held:g} °C; как открывается "
                              f"термостат, видно только с холодного пуска (постоял 4-6+ ч)"))
    else:
        rising = res.recent is not None and res.recent > 0.3
        lead = {"stopped": f"мотор заглушили на {res.end_ect:g} °C",
                "stop": f"тест остановили на {res.end_ect:g} °C"}.get(
            res.reason, f"за {mmss(res.seconds)} дошла до {res.end_ect:g} °C")
        eta = ""
        if rising and res.end_ect is not None and res.end_ect < 85:
            eta = f", до ~85 °C ещё примерно {(85 - res.end_ect) / res.recent:.0f} мин"
        v.append(("incomplete", lead + (f", растёт {res.recent:.1f} °C/мин" if rising else "")
                                + f" - термостат не успел открыться{eta}"))
    # лямбда: когда включился замкнутый контур
    if res.has_fuel and res.cold_start and res.t60 is not None:
        if res.closed_at is None and res.seconds - res.t60 >= 120:
            v.append(("lambda_slow", "замкнутый контур по лямбде так и не включился, хотя ОЖ выше 60 °C - "
                                     "датчик кислорода или его подогрев"))
        elif res.closed_at is not None and res.closed_at - res.t60 > 120:
            v.append(("lambda_slow", f"замкнутый контур включился только на {mmss(res.closed_at)} (обычно до 1-2 мин "
                                     f"от пуска) - подогрев лямбды, сама лямбда или датчик ОЖ"))
    if res.fuel_fail:
        v.append(("lambda_fail", "блок держал разомкнутый контур из-за неисправности системы (статус 08) - коды мотора"))
    elif res.fuel_fault:
        v.append(("lambda_fail", "замкнутый контур с ошибкой обратной связи (статус 10) - датчик кислорода, коды мотора"))
    if res.idle_warm is not None and res.idle_warm > IDLE_HIGH:
        v.append(("idle_high", f"на прогретом ХХ {res.idle_warm:g} об/мин - высоко: подсос воздуха, дроссель/РХХ "
                               f"или блок видит холодный мотор (датчик ОЖ)"))


PLAN = {
    "overheat": ["Заглушить мотор и дать остыть; крышку расширительного бачка на горячем не открывать",
                 "На холодном: уровень ОЖ и течи; газы в ОЖ (пузыри в бачке, тест на CO2) - прокладка ГБЦ",
                 "Вентилятор радиатора при 95-105 °C: включается ли (предохранитель, реле, датчик/блок); коды мотора",
                 "Термостат и помпа: на горячем оба патрубка радиатора горячие; ремень помпы целый"],
    "ect_circuit": ["Разъём датчика ОЖ (окислы, фиксатор) и провод до блока - прозвонить",
                    "Сопротивление датчика ОЖ по таблице марки (обычно ~2.5 кОм при 20 °C, ~0.3 кОм при 80 °C)"],
    "ect_jumps": ["Пошевелить разъём и провод датчика ОЖ на работающем, глядя в obd_live 05",
                  "Масса датчиков (у многих марок общая с ДМРВ и датчиком дросселя)"],
    "ect_bias": ["Датчик ОЖ против пирометра на корпусе термостата - на холодном и на горячем",
                 "Врёт - заменить датчик ОЖ, потом повторить warmup_test() с холодного"],
    "thermostat_open": ["Подтвердить на ходу: на трассе температура падает - термостат точно открыт",
                        "Заменить термостат (с прокладкой), залить и прокачать ОЖ; не помогло - датчик ОЖ против пирометра",
                        "После ремонта - warmup_test() с холодного пуска"],
    "thermostat_early": ["Термостат: маркировку температуры против каталога; заменить на штатный"],
    "thermostat_low": ["Проехать спокойно 10 мин: падает ниже 75 °C - менять термостат",
                       "Пирометр на корпусе термостата - что не датчик занижает"],
    "hot_reg": ["Обычный термостат (не электронный): включается ли вентилятор при ~95-105 °C",
                "Радиатор: снаружи (грязь, пух между радиаторами) и внутри (холодные зоны по пирометру)"],
    "lambda_slow": ["Коды мотора: подогрев лямбды (P0030-P0038, P0135, P0141)",
                    "Сигнал лямбды на прогретом (obd_live 14): должна прыгать 0.1-0.9 В",
                    "Подогрев: сопротивление (обычно единицы Ом), питание и масса на разъёме"],
    "lambda_fail": ["full_check() - коды мотора: блок сам видит неисправность"],
    "idle_high": ["Подсос воздуха: осмотр, дымогенератор во впуск",
                  "Дроссель/РХХ: чистка и адаптация по марке",
                  "ОЖ по данным ниже пирометра - датчик ОЖ"],
    "incomplete": ["Проехать спокойно 5-10 мин и посмотреть obd_live 05: должна выйти на 85-100 °C",
                   "Или повторить с запасом: warmup_test(minutes=30)"],
    "warm": ["Проверить открытие - warmup_test() утром на холодном моторе"],
}
ORDER = ["overheat", "ect_circuit", "ect_bias", "ect_jumps", "thermostat_open", "thermostat_early",
         "thermostat_low", "hot_reg", "lambda_fail", "lambda_slow", "idle_high", "incomplete", "warm"]
REASONS = {"opened": "", "overheat": "остановлен из-за перегрева", "stopped": "мотор заглушили",
           "not_started": "мотор так и не завели",
           "stuck": "", "warm": "", "sensor": "датчик ОЖ не даёт сигнала", "time": "кончилось время",
           "stop": "остановлен по команде", "no_answer": "блок мотора перестал отвечать",
           "detached": "адаптер отключили"}


def _t(x: Optional[float], unit: str = " °C") -> str:
    return "?" if x is None else f"{x:g}{unit}"


def render(res: Result) -> str:
    head = f"Тест прогрева, {mmss(res.seconds)}: ОЖ {_t(res.start_ect, '')} -> {_t(res.end_ect)}"
    if res.air is not None:
        head += f" (воздух {res.air_src} {res.air:g} °C)"
    bits = []
    if res.rate is not None:
        bits.append(f"рост {res.rate:g} °C/мин")
    if res.t60 is not None:
        bits.append(f"60 °C на {mmss(res.t60)}")
    if res.t80 is not None:
        bits.append(f"80 °C на {mmss(res.t80)}")
    if res.open_at is not None:
        bits.append(f"термостат открылся при {res.open_temp:g} °C на {mmss(res.open_at)}"
                    + (f" (провал {res.dip:g} °C)" if res.dip and res.dip >= 2 else ""))
    if res.reg is not None:
        bits.append(f"держит {res.reg[0]:g} °C ({res.reg[1]:g}-{res.reg[2]:g})")
    if res.closed_at is not None:
        bits.append(f"замкнутый контур с {mmss(res.closed_at)}")
    if res.idle_cold is not None and res.idle_warm is not None:
        bits.append(f"ХХ {res.idle_cold:g} -> {res.idle_warm:g} об/мин")
    elif res.idle_cold is not None:
        bits.append(f"ХХ на холодном {res.idle_cold:g} об/мин")
    if res.oil_end is not None:
        bits.append(f"масло {res.oil_end:g} °C")
    lines = [head + ("; " + "; ".join(bits) if bits else "") + "."]
    why = REASONS.get(res.reason, "")
    if why:
        lines.append(f"Замер {why}.")
    lines += ["ВНИМАНИЕ: " + w for w in res.warnings]
    lines.append("ВЫВОД:")
    lines += [f"  - {text}" for _, text in res.verdicts]
    keys = sorted({k for k, _ in res.verdicts if k in PLAN}, key=ORDER.index)
    if keys:
        lines.append("ПЛАН:")
        steps: List[str] = []
        for k in keys:
            steps += [s for s in PLAN[k] if s not in steps]
        lines += [f"  {i}. {s}" for i, s in enumerate(steps, 1)]
    return "\n".join(lines)


def done(rows: List[Row]) -> Optional[str]:
    """Пора заканчивать замер: причина или None."""
    if not rows:
        return None
    last = rows[-1].get("ect")
    if _valid(last) and last >= OVERHEAT:
        return "overheat"
    if _sensor(rows)[0] is not None and len(rows) >= 5:
        return "sensor"
    rpms = [r.get("rpm") for r in rows[-3:]]
    ran = any((r.get("rpm") or 0) >= RUN_RPM for r in rows)
    if ran and len(rows) >= 3 and all(x is not None and x < RUN_RPM for x in rpms):
        return "stopped"
    if not ran and rpms[-1] is not None and rows[-1]["t"] >= 90:
        return "not_started"
    found = find_open(rows)
    if found and rows[-1]["t"] >= found[0] + AFTER_OPEN:
        return "opened"
    if not found and (plateau(rows) is not None or cooled_on_road(rows) is not None):
        return "stuck"
    start = next((float(r["ect"]) for r in rows if _valid(r.get("ect"))), None)
    if not found and start is not None and start >= STUCK_REG and rows[-1]["t"] >= 240:
        return "warm"
    return None


def progress(rows: List[Row], limit: float) -> str:
    if not rows:
        return "Тест прогрева: жду первых данных от блока мотора..."
    res = analyze(rows, verdicts=False)
    last = rows[-1]
    ect = last.get("ect")
    text = f"Тест прогрева идёт {mmss(last['t'])} из {mmss(limit)}: ОЖ {_t(ect if _valid(ect) else None)}"
    if res.start_ect is not None:
        text += f" (старт {res.start_ect:g}" + (f", воздух {res.air:g}" if res.air is not None else "") + ")"
    if res.recent is not None:
        text += (f", растёт {res.recent:.1f} °C/мин" if res.recent > 0.2 else
                 f", падает {-res.recent:.1f} °C/мин" if res.recent < -0.2 else ", стоит")
    if last.get("rpm") is not None:
        text += f", {last['rpm']:.0f} об/мин"
        if not res.ran:
            text += " - мотор не заведён: заводи, ждать буду до 1:30"
    if res.closed_at is not None:
        text += f"; замкнутый контур с {mmss(res.closed_at)}"
    if res.open_at is not None:
        text += f"; термостат открылся при {res.open_temp:g} °C на {mmss(res.open_at)}"
    elif _valid(ect) and ect < 85 and res.recent is not None and res.recent > 0.3:
        text += f"; до ~85 °C примерно {(85 - ect) / res.recent:.0f} мин"
    text += "."
    if _valid(ect) and ect >= HOT:
        text += (f" ВНИМАНИЕ: уже {ect:g} °C - смотри, включился ли вентилятор; при {OVERHEAT:g} °C "
                 f"тест остановится - тогда сразу глушить мотор.")
    return text


class WarmupJob(Job):
    """Фоновый замер прогрева: круг опроса под замком моста, строки сразу в CSV."""

    kind = "warmup"
    title = "тест прогрева"

    def __init__(self, read: Callable[[], Row], lock, clock: Callable[[], float],
                 pause: Callable[[float], None], period: float, limit: float, path: Path,
                 alive: Callable[[], bool] = lambda: True, paused: Callable[[], bool] = lambda: False,
                 first: Optional[Row] = None, journal: Optional[Callable[[dict], None]] = None,
                 max_misses: int = 15) -> None:
        super().__init__()
        self.read, self.lock, self.clock, self.pause = read, lock, clock, pause
        self.period, self.limit, self.path = period, limit, path
        self.alive, self.paused, self.journal = alive, paused, journal
        self.max_misses = max_misses
        self.rows: List[Row] = []
        self._first = first
        self._hot_told = False
        self._open_told = False

    def _add(self, row: Row, writer, fh) -> None:
        self.rows.append(row)
        writer.writerow([_cell(row.get(k)) for k, _ in COLUMNS])
        fh.flush()
        ect = row.get("ect")
        if not self._hot_told and _valid(ect) and ect >= HOT:
            self._hot_told = True
            self.events.append("hot")
        if not self._open_told and len(self.rows) % 5 == 0 and find_open(self.rows):
            self._open_told = True
            self.events.append("open")

    def run(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        misses = 0
        t0 = self.clock()
        with open(self.path, "w", encoding="utf-8-sig", newline="") as fh:   # BOM - Excel поймёт кириллицу
            writer = csv.writer(fh, delimiter=";")
            writer.writerow([title for _, title in COLUMNS])
            if self._first:
                self._add(dict(self._first, t=0.0), writer, fh)
                self.pause(self.period)
            while not self.stop_event.is_set():
                now = self.clock() - t0
                if now >= self.limit:
                    self.reason = self.reason or "time"
                    break
                if not self.alive():
                    self.reason = "detached"
                    break
                if self.paused():
                    self.pause(self.period)
                    continue
                try:
                    got = locked(self.lock, self.read)
                except Exception:              # связь моргнула - пробуем дальше
                    got = None
                if got is BUSY:
                    continue
                if got and got.get("ect") is not None:
                    misses = 0
                    self._add(dict(got, t=round(self.clock() - t0, 1)), writer, fh)
                    why = done(self.rows)
                    if why:
                        self.reason = why
                        self.events.append(why)
                        break
                else:
                    misses += 1
                    if misses >= self.max_misses:
                        self.reason = "no_answer"
                        break
                self.pause(self.period)
        if self.journal is not None:
            res = analyze(list(self.rows), self.reason)
            self.journal({"t": time.time(), "kind": "warmup_test", "samples": len(self.rows),
                          "reason": self.reason, "verdicts": [k for k, _ in res.verdicts]})

    def progress(self) -> str:
        return progress(list(self.rows), self.limit) + "\nПодождать итог: job_status(wait_seconds=45); " \
                                                       "остановить: job_status(stop=True)."

    def result(self) -> str:
        res = analyze(list(self.rows), self.reason)
        return render(res) + f"\nЗамеров: {len(self.rows)}. Запись: {self.path}"


def _cell(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:g}".replace(".", ",")
    return str(v)
