"""Тест наполнения (объёмный КПД, VE) на полном газу.

Сколько воздуха мотор реально прокачал (ДМРВ, г/с) против того, сколько мог по объёму:
теоретически за 2 оборота каждый цилиндр набирает свой объём воздуха плотности впуска.
    теор. г/с = объём (л) / 1000 * об/мин / 120 * плотность (кг/м3) * 1000
    плотность = давление (Па) / (287,05 * (t впуска + 273,15))
Атмосферник в пике - 80-90 %; на полном газу по оборотам примерно 70 % (1500-3000), 85 % (~3500),
80 % (4000-5000) - нормы из практики (MOTOR, Driveability Corner, 12.2003).
Главный признак: если воздух реально не идёт (забит катализатор, впуск, фазы), коррекции в норме;
если ДМРВ врёт - мотор дышит нормально, а коррекции уезжают (+ - датчик занижает, - - завышает)."""
from __future__ import annotations

from statistics import median
from typing import Dict, List, Optional, Tuple

R_AIR = 287.05
NORMS: List[Tuple[int, float]] = [(1500, 0.70), (3000, 0.70), (3500, 0.85), (4000, 0.80), (5000, 0.80),
                                  (6500, 0.75)]
PIDS = (0x0C, 0x10, 0x0B, 0x0F, 0x33, 0x11, 0x04, 0x43, 0x06, 0x07, 0x0D)
KEYS = {0x0C: "rpm", 0x10: "maf", 0x0B: "map", 0x0F: "iat", 0x33: "baro", 0x11: "tps", 0x04: "load",
        0x43: "absload", 0x06: "stft", 0x07: "ltft", 0x0D: "speed"}


def theoretical_gs(disp_l: float, rpm: float, kpa: float, iat_c: float) -> float:
    rho = kpa * 1000.0 / (R_AIR * (iat_c + 273.15))
    return disp_l / 1000.0 * rpm / 120.0 * rho * 1000.0


def norm_at(rpm: float) -> float:
    """Ожидаемый VE атмосферника на полном газу при этих оборотах (линейно между точками)."""
    pts = NORMS
    if rpm <= pts[0][0]:
        return pts[0][1]
    for (r1, v1), (r2, v2) in zip(pts, pts[1:]):
        if rpm <= r2:
            return v1 + (v2 - v1) * (rpm - r1) / (r2 - r1)
    return pts[-1][1]


def is_wot(r: Dict[str, float]) -> bool:
    tps, load = r.get("tps"), r.get("load")
    return (tps is not None and tps >= 70) or (load is not None and load >= 90)


def analyse(rows: List[Dict[str, float]], disp_l: float, turbo: Optional[bool] = None) -> dict:
    """rows: [{'rpm','maf','map','iat','baro','tps','load','absload','stft','ltft'}] -> итог."""
    baro_vals = [r["baro"] for r in rows if r.get("baro")]
    baro = median(baro_vals) if baro_vals else 101.3
    maps = [r["map"] for r in rows if r.get("map") is not None]
    boost = bool(maps) and max(maps) > baro + 10
    if turbo is None:
        turbo = boost
    wot = [r for r in rows if is_wot(r) and (r.get("rpm") or 0) >= 1500 and r.get("maf")]
    trims = [(r.get("stft") or 0) + (r.get("ltft") or 0) for r in rows
             if r.get("ltft") is not None and not is_wot(r) and (r.get("rpm") or 0) > 1200]
    trim = median(trims) if trims else None
    out = {"baro": baro, "turbo": turbo, "boost": boost, "wot_samples": len(wot), "trim": trim,
           "bins": [], "peak": None, "verdict": "", "causes": [], "map_wot": None}
    if len(wot) < 5:
        out["verdict"] = "нет полного газа"
        out["codes"] = ["no_wot"]
        return out
    by_bin: Dict[int, List[Tuple[float, float]]] = {}
    for r in wot:
        iat = r.get("iat") if r.get("iat") is not None else 25.0
        p = r["map"] if (turbo and r.get("map")) else baro
        ve = r["maf"] / theoretical_gs(disp_l, r["rpm"], p, iat)
        by_bin.setdefault(int(r["rpm"] // 500 * 500), []).append((ve, r["maf"]))
    for b in sorted(by_bin):
        ves = [v for v, _ in by_bin[b]]
        out["bins"].append({"rpm": b, "ve": median(ves), "maf": median(m for _, m in by_bin[b]),
                            "norm": norm_at(b + 250), "n": len(ves)})
    peak = max(out["bins"], key=lambda x: x["ve"])
    out["peak"] = peak
    map_wot = [r["map"] for r in wot if r.get("map") is not None]
    out["map_wot"] = median(map_wot) if map_wot else None
    absl = [r["absload"] for r in wot if r.get("absload") is not None]
    out["absload_wot"] = median(absl) if absl else None
    low_bins = [b for b in out["bins"] if b["ve"] < b["norm"] * 0.85]
    top = [b for b in out["bins"] if b["rpm"] >= 4000]
    falls = bool(top) and peak["rpm"] < 4000 and min(b["ve"] for b in top) < peak["ve"] * 0.8
    causes: List[str] = []
    if not turbo and peak["ve"] > 1.10:
        out["verdict"] = "слишком много воздуха"
        causes.append("ДМРВ завышает" + (f" (коррекции {trim:+.0f} % - мотор убирает топливо)" if trim is not None
                                           and trim < -8 else ""))
        causes.append("или объём мотора указан неверно")
    elif low_bins or falls:
        out["verdict"] = "наполнение низкое" + (" на высоких оборотах" if falls and not
                                                 [b for b in low_bins if b["rpm"] < 3500] else "")
        if trim is not None and trim > 10:
            causes.append(f"ДМРВ занижает: коррекции {trim:+.0f} % - мотор добавляет топливо к воздуху, "
                          "которого «нет»; сначала датчик (грязь, подсос после ДМРВ)")
        if not turbo and out["map_wot"] is not None and out["map_wot"] < baro * 0.9:
            causes.append(f"впуск зажат: ДАД на полном газу {out['map_wot']:.0f} из {baro:.0f} кПа - фильтр, "
                          "патрубок, заслонка не открывается до конца (педаль/дроссель)")
        if falls or (trim is not None and abs(trim) <= 10):
            causes.append("выпуск: забит катализатор / глушитель (наполнение падает к верху оборотов, "
                          "коррекции в норме) - замер противодавления до катализатора, осмотр")
            causes.append("фазы ГРМ: перескок / растяжение цепи, фазовращатели - сверка валов "
                          "(ошибки P0016-P0019), разрежение на ХХ")
        if turbo:
            causes.append("наддув: давление ниже задания (вестгейт, утечка после турбины) - сверить ДАД "
                          "с заданием на полном газу")
    else:
        out["verdict"] = "наполнение в норме"
        if trim is not None and abs(trim) > 10:
            causes.append(f"но коррекции {trim:+.0f} %: воздух идёт нормально, смесь правит топливная "
                          "часть (давление топлива, форсунки) или подсос после ДМРВ")
    out["causes"] = causes
    codes: List[str] = []                      # для умного моста (brain): что показал тест
    if out["verdict"] == "наполнение в норме":
        codes.append("ok")
    elif out["verdict"] == "слишком много воздуха":
        codes.append("maf_over")
    else:
        if trim is not None and trim > 10:
            codes.append("maf_under")
        if not turbo and out["map_wot"] is not None and out["map_wot"] < baro * 0.9:
            codes.append("intake")
        if falls or (trim is not None and abs(trim) <= 10):
            codes.append("exhaust")
        if turbo:
            codes.append("boost_low")
    out["codes"] = codes
    return out


def report(res: dict, disp_l: float) -> str:
    lines = [f"ТЕСТ НАПОЛНЕНИЯ: мотор {disp_l:g} л, {'турбо' if res['turbo'] else 'атмосферный'}, "
             f"атм. давление {res['baro']:.0f} кПа, точек на полном газу {res['wot_samples']}."]
    if res["verdict"] == "нет полного газа":
        lines.append("Полного газа не было (дроссель ≥ 70 % или нагрузка ≥ 90 % от 1500 об/мин). Повтори: "
                     "2-я или 3-я передача, с ~1500 об/мин педаль в пол до ~5500, на пустой дороге или стенде, "
                     "за ноутбуком - не водитель.")
        return "\n".join(lines)
    lines.append(f"Итог: {res['verdict'].upper()}. Пик {res['peak']['ve'] * 100:.0f} % на "
                 f"{res['peak']['rpm']}-{res['peak']['rpm'] + 500} об/мин.")
    lines.append("Обороты      VE    норма  ДМРВ")
    for b in res["bins"]:
        mark = "  <- мало" if b["ve"] < b["norm"] * 0.85 else ""
        lines.append(f"  {b['rpm']:>4}-{b['rpm'] + 500:<4} {b['ve'] * 100:4.0f} % {b['norm'] * 100:4.0f} %  "
                     f"{b['maf']:5.1f} г/с{mark}")
    if res.get("map_wot") is not None:
        lines.append(f"ДАД на полном газу: {res['map_wot']:.0f} кПа" + (
            f" (наддув до {res['map_wot'] - res['baro']:.0f} кПа)" if res["turbo"] else ""))
    if res.get("absload_wot") is not None:
        lines.append(f"Абсолютная нагрузка блока на полном газу: {res['absload_wot']:.0f} % "
                     "(у атмосферника она и есть наполнение по мнению блока)")
    if res["trim"] is not None:
        lines.append(f"Коррекции топлива (вне полного газа): {res['trim']:+.0f} %")
    if res["causes"]:
        lines.append("Что проверить (по порядку):")
        lines += [f"  {i}. {c}" for i, c in enumerate(res["causes"], 1)]
    if res["turbo"]:
        lines.append("Турбо: наполнение считано от давления во впуске (ДАД); без ДАД - только сравнение заездов.")
    return "\n".join(lines)
