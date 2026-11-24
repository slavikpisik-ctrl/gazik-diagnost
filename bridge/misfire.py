"""Тест пропусков по цилиндрам: холостой и 2500 об/мин в одном разборе.

Блок двигателя сам считает пропуски воспламенения по каждому цилиндру и отдаёт счётчики
по SAE J1979, режим 06: MID A2 - цилиндр 1 ... AD - цилиндр 12; TID 0C - за текущую поездку,
TID 0B - среднее за 10 прошлых поездок. Мост читает их во время холостого и 2500 и смотрит,
в каком цилиндре и когда они растут.

Правила диагностов:
- Пропуски в одном цилиндре - переставить катушку на соседний цилиндр: пропуски ушли за
  катушкой - катушка; нет - свеча, потом форсунка; не ушли ни за чем - компрессия и клапаны.
- Только на оборотах (под нагрузкой давление в цилиндре выше) - чаще искра: катушка, свеча,
  наконечник пробивает мимо.
- Только на холостом - смесь именно у этого цилиндра: форсунка, подсос у его впускного канала,
  клапан (компрессия).
- Два соседних цилиндра - прокладка ГБЦ между ними; пара 1-4 или 2-3 у 4-цилиндрового -
  общий выход сдвоенной катушки (модуль на два цилиндра) или провода этой пары.
- Размазаны по многим цилиндрам - общая причина: подсос, давление топлива, EGR, смесь,
  фазы ГРМ, общая катушка, топливо.
Пропуски греют и губят катализатор: сначала устранить пропуски, потом судить о катализаторе.

Здесь только разбор: обороты и снимки счётчиков -> вывод. Опрос машины - в server.misfire_test.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .mixture import phase_of

SNAP_EVERY = 2.0        # как часто читать счётчики, с
MIN_COUNT = 3           # меньше - случайность, не вывод
ONE_SHARE = 0.7         # доля самого «пропускающего» цилиндра, чтобы назвать его одним
PAIR_SHARE = 0.85       # доля двух самых, чтобы назвать пару
PHASE_NAMES = {"idle": "ХХ", "high": "2500", "": "на переходе"}

Sample = Dict[str, float]     # {"t": с, "rpm":, "load":, "ect":}


@dataclass
class Snapshot:
    t: float
    cur: Dict[int, int]                       # цилиндр -> пропуски за текущую поездку (TID 0C)
    avg: Dict[int, int] = field(default_factory=dict)   # цилиндр -> среднее за 10 поездок (TID 0B)


@dataclass
class Phase:
    seconds: float = 0.0
    revs: float = 0.0                         # оборотов коленвала за фазу
    counts: Dict[int, int] = field(default_factory=dict)

    def total(self) -> int:
        return sum(self.counts.values())

    def rate(self, cyl: int) -> Optional[float]:
        """Доля пропущенных зажиганий цилиндра, % (цилиндр вспыхивает раз за 2 оборота)."""
        if self.revs < 20:
            return None
        return round(100.0 * self.counts.get(cyl, 0) / (self.revs / 2), 1)


@dataclass
class Result:
    cylinders: List[int]
    phases: Dict[str, Phase]                  # "idle", "high", "" (переходы)
    history: Dict[int, int]                   # среднее за 10 поездок
    verdict: str                              # none / history / one / pair_coil / adjacent / two / random / no_data
    title: str
    plan: List[str]
    culprits: List[int] = field(default_factory=list)
    when: str = ""                            # idle / high / both
    notes: List[str] = field(default_factory=list)


def _rpm_at(samples: List[Sample], a: float, b: float) -> List[Sample]:
    return [s for s in samples if a <= s["t"] <= b and s.get("rpm") is not None]


def split(samples: List[Sample], snaps: List[Snapshot]) -> Dict[str, Phase]:
    """Прирост счётчиков между соседними снимками -> в фазу, в которой мотор был весь промежуток."""
    phases = {"idle": Phase(), "high": Phase(), "": Phase()}
    for a, b in zip(snaps, snaps[1:]):
        inside = _rpm_at(samples, a.t, b.t)
        kinds = {phase_of(s["rpm"]) for s in inside}
        key = kinds.pop() if len(kinds) == 1 else ""
        ph = phases[key]
        for c, v in b.cur.items():
            prev = a.cur.get(c)
            if prev is None:
                continue
            d = v - prev if v >= prev else v       # счётчик сбросился (новая поездка) - считаем с нуля
            if d:
                ph.counts[c] = ph.counts.get(c, 0) + d
        span = b.t - a.t
        ph.seconds += span
        if inside:
            mean = sum(s["rpm"] for s in inside) / len(inside)
            ph.revs += mean / 60.0 * span
    return phases


def done(samples: List[Sample], hold: float) -> bool:
    from .mixture import done as both_phases
    return both_phases(samples, hold)


def _neighbour(cyl: int, cyls: List[int]) -> int:
    for c in (cyl + 1, cyl - 1):
        if c in cyls:
            return c
    return next((c for c in cyls if c != cyl), cyl)


def _when(phases: Dict[str, Phase], cyls: List[int]) -> str:
    idle = sum(phases["idle"].counts.get(c, 0) for c in cyls)
    high = sum(phases["high"].counts.get(c, 0) for c in cyls)
    if idle and not high:
        return "idle"
    if high and not idle:
        return "high"
    return "both" if idle or high else ""


WHEN_TEXT = {"idle": "только на холостом", "high": "только на оборотах (2500)", "both": "и на холостом, и на 2500",
             "": "на переходах (газ / сброс)"}


def _plan_one(cyl: int, cyls: List[int], when: str) -> List[str]:
    m = _neighbour(cyl, cyls)
    swap = (f"Мотор заглушить, поменять местами катушки цилиндров {cyl} и {m}, завести и повторить "
            f"misfire_test (новый пуск - счётчик «за поездку» с нуля). Пропуски ушли в {m} - менять катушку.")
    plug = (f"Остались в {cyl} - свеча {cyl}: нагар, масло, трещина изолятора, зазор; "
            "поставить заведомо исправную (или поменять со свечой соседа).")
    injector = (f"Остались - форсунку {cyl} поменять местами с соседней (сопротивление высокоомной "
                "обычно 12-16 Ом); пропуски ушли за форсункой - менять её.")
    comp = (f"Не ушли ни за чем - компрессия цилиндра {cyl} против соседей (разница больше 10-15 % - "
            "клапан, кольца, прокладка ГБЦ), тест утечки, гидрокомпенсатор.")
    if when == "idle":
        return [f"На холостом пропуски одного цилиндра - чаще смесь именно у него: форсунка {cyl} "
                f"(подтекает или забита) и подсос у его впускного канала (прокладка коллектора).",
                injector.replace("Остались - ф", "Ф"), swap, plug, comp]
    if when == "high":
        return ["Под нагрузкой пропуски одного цилиндра - чаще искра: катушка, свеча, наконечник.",
                swap, plug, injector, comp]
    return [swap, plug, injector, comp]


def _plan_random() -> List[str]:
    return ["Сначала смесь: mixture_test() - подсос (бедно на ХХ, норма на 2500) или недолив топлива/ДМРВ.",
            "Подсос: вакуумные шланги, прокладка впуска, вентиляция картера, залипший открытым EGR.",
            "Давление топлива на рампе и его просадка под нагрузкой (насос, фильтр, регулятор).",
            "Общее зажигание: модуль катушек на все цилиндры или провода, свечи по пробегу.",
            "Фазы ГРМ (растянута цепь, сдвинут ремень) - особенно если есть P0016-P0019; потом топливо."]


def _plan_two(a: int, b: int, kind: str) -> List[str]:
    if kind == "pair_coil":
        return [f"Цилиндры {a} и {b} - пара одного выхода сдвоенной катушки (модуль на 2 цилиндра) или "
                "провода этой пары: поменять провода/модуль с другой парой и повторить misfire_test.",
                f"Свечи {a} и {b}: нагар, масло, зазор.",
                f"Не помогло - компрессия {a} и {b} против соседей."]
    if kind == "adjacent":
        return [f"Соседние цилиндры {a} и {b}: компрессия обоих - низкая у обоих - прокладка ГБЦ между ними "
                "(уходит ли антифриз, пузыри в бачке, белый выхлоп).",
                f"Компрессия в норме - поменять катушки {a} и {b} с крайними цилиндрами и повторить misfire_test.",
                "Остались - форсунки этих цилиндров и подсос у их впускных каналов."]
    return [f"Два цилиндра, {a} и {b}: по каждому - перестановка катушки, свечи, форсунки с соседом "
            "и повтор misfire_test.", f"Компрессия {a} и {b} против остальных."]


def analyze(samples: List[Sample], snaps: List[Snapshot], cylinders: List[int]) -> Result:
    history = dict(snaps[-1].avg) if snaps else {}
    if len(snaps) < 2:
        return Result(cylinders, {"idle": Phase(), "high": Phase(), "": Phase()}, history, "no_data",
                      "счётчики пропусков прочитать не удалось", [])
    phases = split(samples, snaps)
    totals: Dict[int, int] = {}
    for ph in phases.values():
        for c, v in ph.counts.items():
            totals[c] = totals.get(c, 0) + v
    total = sum(totals.values())
    notes: List[str] = []
    for key, label in (("idle", "холостой"), ("high", "2500")):
        if phases[key].seconds < 3:
            notes.append(f"Фаза «{label}» не поймана (или слишком короткая) - вывод только по остальному.")
    ects = [s["ect"] for s in samples if s.get("ect") is not None]
    if ects and min(ects) < 60:
        notes.append(f"Мотор холодный (ОЖ {min(ects):g} °C): часть блоков на холодном пропуски не считает.")
    if total < MIN_COUNT:
        hist = sorted(((v, c) for c, v in history.items() if v > 0), reverse=True)
        if hist:
            names = ", ".join(f"ц{c}: {v}" for v, c in hist[:3])
            return Result(cylinders, phases, history, "history",
                          f"сейчас пропусков нет, но за прошлые поездки блок их видел ({names}) - плавающие",
                          ["Плавающие пропуски: повторить misfire_test на холодную (первые минуты), в сырость "
                           "или под нагрузкой (подъём, 3-я передача, полный газ на 2000-3000) - ловить, когда растут.",
                           f"Цилиндр {hist[0][1]}: осмотр катушки и свечи (трещины, следы пробоя, влага/масло в колодце)."],
                          [hist[0][1]], "", notes)
        return Result(cylinders, phases, history, "none",
                      "пропусков нет: блок не насчитал ни одного ни на холостом, ни на 2500",
                      ["Если мотор всё же трясёт - подушки двигателя, неровные обороты ХХ (дроссель, РХХ), "
                       "а пропуски ловить там, где жалоба: на холодную или под нагрузкой (повторить тест там)."],
                      [], "", notes)
    ranked = sorted(totals.items(), key=lambda kv: -kv[1])
    top_c, top_v = ranked[0]
    when = _when(phases, [c for c, _ in ranked])
    if top_v / total >= ONE_SHARE:
        when = _when(phases, [top_c])
        return Result(cylinders, phases, history, "one",
                      f"пропуски в цилиндре {top_c} - {WHEN_TEXT[when]}",
                      _plan_one(top_c, cylinders, when), [top_c], when, notes)
    if len(ranked) >= 2 and (top_v + ranked[1][1]) / total >= PAIR_SHARE:
        a, b = sorted((top_c, ranked[1][0]))
        if len(cylinders) == 4 and (a, b) in ((1, 4), (2, 3)):
            kind = "pair_coil"
            title = f"пропуски в цилиндрах {a} и {b} - пара одного выхода сдвоенной катушки"
        elif b - a == 1:
            kind = "adjacent"
            title = f"пропуски в соседних цилиндрах {a} и {b}"
        else:
            kind = "two"
            title = f"пропуски в цилиндрах {a} и {b}"
        return Result(cylinders, phases, history, kind, f"{title} - {WHEN_TEXT[when]}",
                      _plan_two(a, b, kind), [a, b], when, notes)
    return Result(cylinders, phases, history, "random",
                  f"пропуски размазаны по цилиндрам - общая причина, {WHEN_TEXT[when]}",
                  _plan_random(), [c for c, _ in ranked[:3]], when, notes)


def render(res: Result) -> str:
    if res.verdict == "no_data":
        return "Тест пропусков: " + res.title + "."
    lines = ["ТЕСТ ПРОПУСКОВ (счётчики ЭБУ по цилиндрам, режим 06):"]
    for key in ("idle", "high", ""):
        ph = res.phases[key]
        if key == "" and not ph.total():
            continue
        if ph.seconds <= 0:
            continue
        parts = []
        for c in res.cylinders:
            n = ph.counts.get(c, 0)
            rate = ph.rate(c) if n else None
            parts.append(f"ц{c}: {n}" + (f" ({rate:g} %)" if rate is not None else ""))
        revs = f", ~{ph.revs:.0f} об" if ph.revs else ""
        lines.append(f"  {PHASE_NAMES[key]} {ph.seconds:.0f} с{revs}: " + ", ".join(parts))
    if any(res.history.values()):
        lines.append("  среднее за 10 прошлых поездок: "
                     + ", ".join(f"ц{c}: {res.history.get(c, 0)}" for c in res.cylinders))
    lines.append("ВЫВОД: " + res.title + ".")
    worst = max((ph.rate(c) or 0.0 for ph in res.phases.values() for c in res.culprits), default=0.0)
    if worst >= 2:
        lines.append(f"Пропущено до {worst:g} % вспышек цилиндра - катализатор перегревается: "
                     "долго так не ездить, катализатор оценивать после ремонта.")
    for n in res.notes:
        lines.append("Внимание: " + n)
    if res.plan:
        lines.append("ПЛАН:")
        lines += [f"{i}. {p}" for i, p in enumerate(res.plan, 1)]
    return "\n".join(lines)


def counters_from(records: List[Tuple[int, int, int, int, int, int]], mid: int) -> Tuple[Optional[int], Optional[int]]:
    """Записи режима 06 одного MID -> (за поездку, среднее за 10 поездок)."""
    vals = {tid: val for m, tid, _u, val, _lo, _hi in records if m == mid}
    return vals.get(0x0C), vals.get(0x0B)
