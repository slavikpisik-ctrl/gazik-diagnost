"""Умный мост: следующий шаг диагностики.

Мост помнит, что уже сделано на этой машине в этой сессии (журнал: разбор diagnose и выводы
тестов), держит гипотезы с баллами и после каждого теста пересчитывает их: тест подтвердил
причину - баллы вверх, снял - вниз. Следующим предлагается ОДИН шаг: самый дешёвый тест,
который лучше всех разделяет главные гипотезы, с фразой для человека. Когда тест смеси указывает
на подсос как ведущую причину или подходящих тестов не осталось, предлагается ручная проверка.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# тест -> (минут, что сказать человеку, какие причины он проверяет)
TESTS: Dict[str, Tuple[int, str, Tuple[str, ...]]] = {
    "mixture_test": (2, "мотор прогрет: 15 с холостой, потом плавно 2500 и держать 15 с",
                     ("vacuum_leak", "fuel_delivery", "maf_under", "rich", "fuel_system", "idle", "misfire_random")),
    "misfire_test": (2, "мотор прогрет: 15 с холостой, потом ровно 2500 и держать 15 с",
                     ("misfire_cyl", "misfire_random", "ckp_cmp")),
    "o2_test": (1, "мотор прогрет: держать 2500, три раза бросить газ до холостого",
                ("o2_sensor", "o2_rear", "catalyst")),
    "battery_test": (2, "Мотор заглушен, зажигание включено. Через 3 секунды после начала замера заведи мотор",
                     ("battery", "charging")),
    "warmup_test": (15, "холодный мотор: завести и оставить на холостом, не газовать (фоном до 40 мин)",
                    ("thermostat", "overheat")),
    "diesel_test": (8, "дизель прогрет; заезд: пустая дорога или стенд, за ноутбуком не водитель; 3-я "
                       "передача с ~1500 педаль в пол до ~3500",
                    ("fuel_delivery", "boost", "egr", "fuel_system")),
    "ve_test": (8, "заезд: пустая дорога или стенд, за ноутбуком не водитель; 2-я/3-я передача, с ~1500 "
                   "педаль в пол до ~5500 (нужен объём мотора, л)",
                ("catalyst", "maf_under", "vvt", "boost", "fuel_system")),
}

# (тест, вывод теста) -> изменение баллов причин
EFFECT: Dict[Tuple[str, str], Dict[str, int]] = {
    ("mixture_test", "vacuum_leak"): {"vacuum_leak": 5, "fuel_delivery": -2, "maf_under": -1},
    ("mixture_test", "fuel_delivery"): {"fuel_delivery": 4, "maf_under": 3, "vacuum_leak": -2},
    ("mixture_test", "rich"): {"rich": 5, "vacuum_leak": -3, "fuel_delivery": -3},
    ("mixture_test", "ok"): {"vacuum_leak": -4, "fuel_delivery": -4, "rich": -4, "fuel_system": -3, "maf_under": -2},
    ("mixture_test", "o2_sensor"): {"o2_sensor": 4},
    ("misfire_test", "one"): {"misfire_cyl": 5, "misfire_random": -3},
    ("misfire_test", "pair_coil"): {"misfire_cyl": 4, "misfire_random": -2},
    ("misfire_test", "adjacent"): {"misfire_cyl": 4, "misfire_random": -2},
    ("misfire_test", "two"): {"misfire_cyl": 4},
    ("misfire_test", "random"): {"misfire_random": 4, "vacuum_leak": 1, "fuel_delivery": 1, "misfire_cyl": -2},
    ("misfire_test", "none"): {"misfire_cyl": -3, "misfire_random": -3},
    ("misfire_test", "history"): {"misfire_cyl": 1},
    ("o2_test", "o2_dead"): {"o2_sensor": 5}, ("o2_test", "o2_lazy"): {"o2_sensor": 4},
    ("o2_test", "wb_slow"): {"o2_sensor": 4}, ("o2_test", "o2_ok"): {"o2_sensor": -4},
    ("o2_test", "cat_weak"): {"catalyst": 5}, ("o2_test", "rear_dead"): {"o2_rear": 5},
    ("o2_test", "rear_lazy"): {"o2_rear": 3}, ("o2_test", "rear_ok"): {"o2_rear": -3, "catalyst": -2},
    ("battery_test", "battery_low"): {"battery": 5}, ("battery_test", "battery_weak"): {"battery": 4},
    ("battery_test", "charging"): {"charging": 5}, ("battery_test", "overcharge"): {"charging": 5},
    ("battery_test", "ok"): {"battery": -4, "charging": -4},
    ("warmup_test", "thermostat_open"): {"thermostat": 5}, ("warmup_test", "thermostat_early"): {"thermostat": 3},
    ("warmup_test", "thermostat_low"): {"thermostat": 4}, ("warmup_test", "thermostat_ok"): {"thermostat": -4},
    ("warmup_test", "overheat"): {"overheat": 5},
    ("ve_test", "exhaust"): {"catalyst": 4, "vvt": 2}, ("ve_test", "maf_under"): {"maf_under": 5, "vacuum_leak": 1},
    ("ve_test", "maf_over"): {"maf_under": -3, "rich": 1}, ("ve_test", "boost_low"): {"boost": 4},
    ("ve_test", "ok"): {"catalyst": -3, "maf_under": -3, "vvt": -2, "boost": -2},
    ("diesel_test", "rail_low"): {"fuel_delivery": 5, "fuel_system": 2}, ("diesel_test", "boost_low"): {"boost": 5},
    ("diesel_test", "boost_high"): {"boost": 4}, ("diesel_test", "vgt"): {"boost": 4},
    ("diesel_test", "egr_open"): {"egr": 5, "boost": 1},
    ("diesel_test", "rail_transient"): {"fuel_delivery": 2},
    ("diesel_test", "boost_transient"): {"boost": 2},
    ("diesel_test", "rail_ok"): {"fuel_delivery": -3},
    ("diesel_test", "boost_ok"): {"boost": -3},
    ("diesel_test", "egr_ok"): {"egr": -2},
}


@dataclass
class State:
    symptoms: str = ""
    causes: Dict[str, int] = field(default_factory=dict)        # из последнего diagnose
    done: List[Tuple[str, List[str]]] = field(default_factory=list)   # (тест, выводы)
    diagnosed: bool = False
    diesel: bool = False                                           # дизельный тест - только дизелю
    battery_load_after: float = 0.0    # задержка включения нагрузки при последней проверке АКБ


DIESEL_WORDS = ("дизел", "diesel", "crdi", "tdi", "dci", "hdi", "cdi", "jtd", "d4ea", "d4cb", "d4hb", "солярк")
ONLY_DIESEL = {"diesel_test"}
ONLY_PETROL = {"mixture_test", "o2_test", "misfire_test"}     # коррекции, лямбды, пропуски - у бензина


def read_journal(path: Optional[Path]) -> State:
    st = State()
    if path is None or not path.is_file():
        return st
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e.get("kind", "")
        if kind == "diagnose":
            st.diagnosed = True
            st.symptoms = e.get("symptoms", "") or st.symptoms
            st.causes = {k: int(v) for k, v in e.get("causes", [])}
            if any(w in st.symptoms.lower() for w in DIESEL_WORDS):
                st.diesel = True
        elif kind == "fuel" and str(e.get("type", "")).lower().startswith("diesel"):
            st.diesel = True
        elif kind in TESTS:
            verdicts = list(e.get("verdicts") or ([e["verdict"]] if e.get("verdict") else []))
            if kind == "diesel_test":
                confirmed = e.get("confirmed") or ()
                verdicts += [f"{name}_ok" for name in ("rail", "boost", "egr") if name in confirmed]
            st.done.append((kind, verdicts))
            if kind == "battery_test":
                delay = e.get("load_after")
                st.battery_load_after = delay if type(delay) in (int, float) and 0 < delay <= 30 else 0.0
    return st


def scores(st: State) -> Dict[str, int]:
    sc = dict(st.causes)
    for test, verdicts in st.done:
        for v in verdicts:
            for cause, d in EFFECT.get((test, v), {}).items():
                sc[cause] = sc.get(cause, 0) + d
    return sc


def pick(st: State, can_obd: bool = True) -> Tuple[Optional[str], List[Tuple[str, int]]]:
    sc = scores(st)
    top = [(k, v) for k, v in sorted(sc.items(), key=lambda kv: -kv[1]) if v > 0][:3]
    latest = dict(st.done)
    if not can_obd:
        return None, top
    # Когда свежий замер указывает на подсос, место утечки ищут осмотром впуска.
    # При спорном результате по рядам или равных баллах продолжаем сравнивать версии.
    mixture_faults = set(latest.get("mixture_test", ())) - {"ok"}
    if (mixture_faults == {"vacuum_leak"} and top and top[0][0] == "vacuum_leak"
            and (len(top) == 1 or top[0][1] > top[1][1])):
        return None, top
    best, best_val = None, 0.0
    # После единственной попытки без результата тест АКБ снова участвует в обычном выборе.
    battery_attempts = [verdicts for test, verdicts in st.done if test == "battery_test"]
    if len(battery_attempts) == 1 and battery_attempts[0] in ([], ["incomplete"]):
        del latest["battery_test"]
    for test, (cost, _say, covers) in TESTS.items():
        if test in latest or (test in ONLY_DIESEL and not st.diesel) or (test in ONLY_PETROL and st.diesel):
            continue
        val = sum(v for k, v in top if k in covers)
        if val <= 0:
            continue
        rank = val / (1 + cost / 5)
        if rank > best_val:
            best, best_val = test, rank
    return best, top


def render(st: State, names: Dict[str, str], plans: Dict[str, List[str]], can_obd: bool = True,
           notes: Optional[List[str]] = None, checks: Optional[Dict[str, list]] = None,
           home=None, brand: str = "", plan_out: Optional[list] = None) -> str:
    if not st.diagnosed:
        return ("СЛЕДУЮЩИЙ ШАГ: diagnose(symptoms='<жалоба своими словами>') - коды, живые данные и "
                "разбор; после него next_step скажет, какой тест дальше.")
    test, top = pick(st, can_obd)
    lines = []
    if top:
        lines.append("Главные причины сейчас: " + "; ".join(f"{names.get(k, k)} ({v})" for k, v in top))
    if st.done:
        lines.append("Уже сделано: " + "; ".join(f"{t}: {', '.join(v) or 'без вывода'}" for t, v in st.done))
    if notes:
        lines.append("Опыт прошлых машин: " + " | ".join(notes[:3]))
    if test:
        cost, say, covers = TESTS[test]
        sep = [names.get(k, k) for k, _ in top if k in covers]
        call = f"{test}()"
        if test == "battery_test" and any(kind == test for kind, _ in st.done):
            say = "Предыдущий замер неполный. Проверь связь с адаптером. " + say
            if st.battery_load_after:
                delay = f"{st.battery_load_after:g}"
                call = f"battery_test(load_after={delay})"
                say += f". Через {delay} с после пуска включи фары, обогрев и вентилятор"
        lines.append(f"СЛЕДУЮЩИЙ ШАГ: {call} (~{cost} мин). Скажи человеку: «{say}», потом вызывай.")
        lines.append("Зачем: проверит " + " / ".join(sep) + ".")
    elif top:
        key = top[0][0]
        steps = plans.get(key, [])
        if checks:
            from . import effort
            steps = [item[1] for item in effort.plan_items(top[:1], checks, home, brand, limit=1)]
        lines.append(f"СЛЕДУЮЩИЙ ШАГ: проверка руками: {names.get(key, key)}."
                     + (f" Сначала: {steps[0]}." if steps else ""))
        lines.append("Когда найдёшь - case_note(что нашли и что помогло): мост запомнит на будущее.")
    else:
        lines.append("СЛЕДУЮЩИЙ ШАГ: явных причин нет - уточни жалобу (когда проявляется: холодный/горячий, "
                     "ХХ/нагрузка) и снова diagnose, или запись поездки live_record(seconds=600).")
    if checks and top:
        from . import effort
        steps, total = effort.plan(top, checks, names, home, brand)
        if plan_out is not None:
            plan_out += [[it[1], it[2]] for it in effort.plan_items(top, checks, home, brand)]
        if steps:
            head = "ПЛАН РУКАМИ" + (" после теста" if test else "")
            lines.append(f"{head} (выгоднее всего сначала: время / вероятность):")
            lines += steps
            lines.append(f"Если пройти всё: ~{total} мин" + (f" + тест ~{TESTS[test][0]} мин" if test else "")
                         + ". Нашёл на каком-то шаге - дальше не надо: case_note(что нашли).")
    return "\n".join(lines)
