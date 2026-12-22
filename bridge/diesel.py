"""Дизельный тест (common rail): задание против факта под нагрузкой.

Блок дизеля сам знает, сколько хочет: давление в рампе, наддув, положение турбины (VGT), EGR.
Если факт не догоняет задание именно под нагрузкой - это и есть «плохо едет»:
  рампа отстаёт      -> топливо: фильтр / парафин зимой, подкачка, ТНВД, регулятор (клапан ДМ/SCV),
                        перелив форсунок (тест обратки);
  наддув ниже задания -> утечки после турбины (патрубки, интеркулер), заклинила геометрия / актуатор,
                        открыт EGR на нагрузке, датчик наддува;
  наддув выше задания -> геометрия закисла в «закрытом», вакуумный клапан управления;
  EGR открыт, когда велено закрыть -> клапан EGR закис.
OBD-II (SAE J1979, дизели примерно с 2008-2010 по Евро/EPA): PID 6D рампа, 70 наддув, 71 VGT, 69 EGR.
Старые дизели (EDC15/EDC16 на K-line) этих PID не дают - там задание/факт только в параметрах марки."""
from __future__ import annotations

from itertools import groupby
from statistics import median
from typing import Callable, Dict, List, Optional

PIDS = (0x0C, 0x04, 0x49, 0x5A, 0x0B, 0x33, 0x23, 0x6D, 0x70, 0x71, 0x69, 0x05)


def _u16(d: bytes, i: int) -> int:
    return (d[i] << 8) | d[i + 1]


def decode(pid: int, d: bytes) -> Dict[str, float]:
    """Разобрать составной PID в {величина: значение}; поддержанное - по битам байта A."""
    out: Dict[str, float] = {}
    try:
        if pid == 0x6D and len(d) >= 11:              # рампа: задание / факт, кПа -> бар
            if d[0] & 0x01:
                out["rail_cmd"] = _u16(d, 1) * 10 / 100
            if d[0] & 0x02:
                out["rail"] = _u16(d, 3) * 10 / 100
        elif pid == 0x70 and len(d) >= 10:            # наддув A: задание / факт, абсолютный, кПа
            if d[0] & 0x01:
                out["boost_cmd"] = _u16(d, 1) * 0.03125
            if d[0] & 0x02:
                out["boost"] = _u16(d, 3) * 0.03125
        elif pid == 0x71 and len(d) >= 6:             # геометрия турбины A: задание / факт, %
            if d[0] & 0x01:
                out["vgt_cmd"] = d[1] * 100 / 255
            if d[0] & 0x02:
                out["vgt"] = d[2] * 100 / 255
        elif pid == 0x69 and len(d) >= 7:             # EGR A: задание / факт, %
            if d[0] & 0x01:
                out["egr_cmd"] = d[1] * 100 / 255
            if d[0] & 0x02:
                out["egr"] = d[2] * 100 / 255
        elif pid == 0x23 and len(d) >= 2:
            out["rail_only"] = _u16(d, 0) * 10 / 100     # бар
        elif pid == 0x0C and len(d) >= 2:
            out["rpm"] = _u16(d, 0) / 4
        elif pid == 0x04 and d:
            out["load"] = d[0] * 100 / 255
        elif pid in (0x49, 0x5A) and d:
            out["pedal"] = d[0] * 100 / 255
        elif pid == 0x0B and d:
            out["map"] = float(d[0])
        elif pid == 0x33 and d:
            out["baro"] = float(d[0])
        elif pid == 0x05 and d:
            out["ect"] = d[0] - 40.0
    except IndexError:
        return {}
    return out


def under_load(r: Dict[str, float]) -> bool:
    pedal, load = r.get("pedal"), r.get("load")
    return ((pedal is not None and pedal >= 75) or (load is not None and load >= 80)) and (r.get("rpm") or 0) >= 1500


def _time_sections(rows: List[Dict[str, float]]) -> List[int]:
    """Границы непрерывных участков. Старые записи без часов используют порядок точек."""
    times = [r.get("t") for r in rows]
    if not any(t is not None for t in times):
        return [0] * len(times)
    steps = [b - a if a is not None and b is not None else 0 for a, b in zip(times, times[1:])]
    positive = [step for step in steps if step > 0]
    max_step = 3 * median(positive) if positive else 0
    sections = [0]
    for row, step in zip(rows, steps):
        broken = not 0 < step <= max_step or row.keys() == {"t"}
        sections.append(sections[-1] + int(broken))
    return sections


def _episode(rows: List[Dict[str, float]], sections: List[int], command: str, actual: str,
             exceeds: Callable[[float, float], bool], unit: str) -> tuple[Optional[str], bool]:
    """Участок с самым сильным отклонением среди серий от трёх точек."""
    def deviates(point):
        _, row = point
        return under_load(row) and command in row and actual in row and exceeds(row[command], row[actual])

    def difference(point):
        _, row = point
        return abs(row[actual] - row[command])

    run, peak, score = [], {}, (0.0, 0)
    interrupted = False
    samples = ((index, row) for index, row in enumerate(rows, 1) if row.keys() != {"t"})
    for deviating, points in groupby(samples, key=deviates):
        if not deviating:
            continue
        series = list(points)
        if len(series) < 3:
            continue
        for _, connected in groupby(series, key=lambda p: sections[p[0] - 1]):
            candidate = list(connected)
            if len(candidate) < 3:
                interrupted = True
                continue
            worst = max(candidate, key=difference)
            ranking = (difference(worst), len(candidate))
            if ranking > score:
                run, peak, score = candidate, worst[1], ranking
    if not run:
        return None, interrupted
    begin, first = run[0]
    end, last = run[-1]
    window = (f"{first['t']:.2f}–{last['t']:.2f} с" if "t" in first and "t" in last
              else f"точки {begin}–{end}")
    return (f"{window} ({len(run)} замеров), на пике задание {peak[command]:.0f} {unit}, "
            f"факт {peak[actual]:.0f} {unit} при {peak['rpm']:.0f} об/мин"), False


def analyse(rows: List[Dict[str, float]]) -> dict:
    loaded = [r for r in rows if under_load(r)]
    idle = [r for r in rows if 0 < r.get("rpm", 0) < 1100 and r.get("pedal", 0) < 5]
    res: dict = {"n": len(rows), "loaded": len(loaded), "items": [], "causes": [], "codes": [],
                 "confirmed": [], "verdict": ""}
    if not loaded:
        res["verdict"] = "нет нагрузки"
        res["codes"] = ["no_load"]
        return res
    if len(loaded) < 5:
        res["verdict"] = "мало точек под нагрузкой"
        res["codes"] = ["few_samples"]
        return res

    counts = {}

    def pair(label: str, cmd: str, act: str, *, relative: bool = False, absolute: bool = False):
        pts = [(r[cmd], r[act]) for r in loaded
               if cmd in r and act in r and (not relative or r[cmd] > 0)]
        counts[label] = len(pts)
        if len(pts) < 5:
            return None
        gaps = [(c - a) / c if relative else c - a for c, a in pts]
        typical = median(map(abs, gaps)) if absolute else median(gaps)
        return median(c for c, _ in pts), median(a for _, a in pts), typical, max(c - a for c, a in pts)

    bad = False
    episodes = []
    sections = _time_sections(rows)
    uncertain = []
    rail = pair("рампа", "rail_cmd", "rail", relative=True)
    if rail:
        c, a, lag, worst = rail
        res["items"].append(f"Рампа под нагрузкой: задание {c:.0f} бар, факт {a:.0f} бар "
                            f"(медианы), типичное отставание по парам {max(0, lag) * 100:.0f} %, "
                            f"худшее отставание {max(0, worst):.0f} бар")
        event, split = _episode(rows, sections, "rail_cmd", "rail",
                                lambda cmd, act: cmd > 0 and cmd - act > cmd * 0.10, "бар")
        if split:
            uncertain.append("рампа")
        if event:
            res["items"].append(f"Участок отставания рампы: {event}")
            if lag <= 0.10:
                episodes.append("rail_transient")
        if lag > 0.10:
            bad = True
            res["codes"].append("rail_low")
            res["causes"] += [
                "топливо низкого давления: фильтр (зимой - парафин, вода), подкачка, подсос воздуха в магистрали",
                "перелив форсунок - тест обратки (мерные пробирки на холостом и на 2500)",
                "регулятор давления / клапан дозирования ТНВД, сам ТНВД - в последнюю очередь (дорого)"]
    else:
        only = [r["rail_only"] for r in loaded if "rail_only" in r]
        if only:
            res["items"].append(f"Рампа под нагрузкой (факт по PID 23): {median(only):.0f} бар, "
                                f"минимум {min(only):.0f} бар")
    idle_rail = [r.get("rail", r.get("rail_only")) for r in idle if ("rail" in r or "rail_only" in r)]
    if idle_rail:
        res["items"].append(f"Рампа на холостом: {median(idle_rail):.0f} бар")
    boost = pair("наддув", "boost_cmd", "boost")
    if boost:
        c, a, gap, worst = boost
        res["items"].append(f"Наддув под нагрузкой: задание {c:.0f} кПа, факт {a:.0f} кПа (абс.), "
                            f"худшее отставание {max(0, worst):.0f} кПа")
        for label, direction in (("отставания", lambda cmd, act: cmd - act > 15),
                                 ("передува", lambda cmd, act: act - cmd > 20)):
            event, split = _episode(rows, sections, "boost_cmd", "boost", direction, "кПа (абс.)")
            if split:
                uncertain.append(f"наддув ({label})")
            if event:
                res["items"].append(f"Участок {label} наддува: {event}")
                if -20 <= gap <= 15 and "boost_transient" not in episodes:
                    episodes.append("boost_transient")
        if gap > 15:
            bad = True
            res["codes"].append("boost_low")
            res["causes"] += [
                "утечка после турбины: патрубки, хомуты, интеркулер (опрессовка впуска)",
                "геометрия турбины (VGT) закисла / актуатор, вакуумный клапан управления",
                "EGR открыт на нагрузке, датчик наддува (сверить с атмосферой при выключенном моторе)"]
        elif gap < -20:
            bad = True
            res["codes"].append("boost_high")
            res["causes"].append("передув: геометрия закисла в «закрытом», клапан управления турбиной")
    vgt = pair("геометрия турбины", "vgt_cmd", "vgt", absolute=True)
    if vgt:
        c, a, error, _ = vgt
        res["items"].append(f"Геометрия турбины: медианы задания {c:.0f} % и факта {a:.0f} %, "
                            f"типичное абсолютное отклонение по парам {error:.0f} п.п.")
        if error > 15:
            bad = True
            res["codes"].append("vgt")
            res["causes"].insert(0, f"положение геометрии расходится с заданием на {error:.0f} п.п. "
                                    "по медиане — проверить ход актуатора и механизма")
    egr = pair("EGR", "egr_cmd", "egr")
    if egr:
        c, a, gap, _ = egr
        res["items"].append(f"EGR под нагрузкой: медианы задания {c:.0f} % и факта {a:.0f} %, "
                            f"факт минус задание по парам {-gap:+.0f} п.п.")
        if -gap > 10:
            bad = True
            res["codes"].append("egr_open")
            res["causes"].insert(0, "EGR открыт больше заданного — проверить обратную связь и ход клапана")
    unavailable = [f"{label} — {count}" for label, count in counts.items() if count < 5]
    if unavailable:
        res["items"].append("Для оценки нужно минимум 5 пар задания и факта. Число пар в записи (" +
                            ", ".join(unavailable) + ").")
    if not (rail or boost or vgt or egr):
        has_pairs = any(counts.values())
        res["verdict"] = "мало пар задания и факта" if has_pairs else "в записи нет пар задания и факта"
        res["codes"] = ["few_pairs" if has_pairs else "no_cmd"]
        return res
    res["verdict"] = "есть отставание от задания" if bad else "факт следует за заданием"
    if not bad and episodes:
        res["verdict"] = "есть отдельный участок отклонения под нагрузкой"
        res["codes"] = ["transient"]
        res["causes"].append("сверь указанный участок с моментом потери тяги и повтори замер тех же параметров")
    elif not bad and uncertain:
        res["codes"] = ["time_gap"]
        res["verdict"] = "длительность отклонения неизвестна"
    elif not bad:
        res["codes"] = ["ok"]
        if rail and rail[0] > 0:
            res["confirmed"].append("rail")
        if boost:
            res["confirmed"].append("boost")
        if egr and egr[0] <= 10 and abs(egr[2]) <= 10:
            res["confirmed"].append("egr")
        if unavailable:
            res["verdict"] += " по измеренным каналам"
    if uncertain:
        res["items"].append("Отклонения разделены разрывом записи — " + ", ".join(uncertain) + ".")
        res["causes"].append("запиши непрерывный участок потери тяги с заданными и фактическими величинами")
    res["codes"].extend(episodes)
    return res


def report(res: dict, ecu: str = "") -> str:
    lines = [f"ДИЗЕЛЬНЫЙ ТЕСТ: точек {res['n']}, под нагрузкой {res['loaded']}."]
    lines.append(f"Адрес ответа блока OBD — {ecu}." if ecu else "Адрес ответа блока в записи отсутствует.")
    if res["verdict"] == "нет нагрузки":
        lines.append("Нагрузки не было (педаль ≥ 75 % или нагрузка ≥ 80 %, от 1500 об/мин). Повтори: 3-я "
                     "передача с ~1500 об/мин педаль в пол до ~3500, пустая дорога или стенд, за ноутбуком "
                     "не водитель.")
        return "\n".join(lines)
    lines.append(f"Итог: {res['verdict'].upper()}.")
    lines += [f"  {x}" for x in res["items"]]
    if "few_samples" in res["codes"]:
        lines.append("Для сравнения нужно минимум 5 точек под нагрузкой.")
    if "no_cmd" in res["codes"]:
        lines.append("Сверь задание и факт в параметрах марки или в записи штатного сканера.")
    if res["causes"]:
        lines.append("Что проверить (от дешёвого к дорогому):")
        lines += [f"  {i}. {c}" for i, c in enumerate(res["causes"], 1)]
    return "\n".join(lines)
