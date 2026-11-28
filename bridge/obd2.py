"""Стандартный OBD-II (SAE J1979 / ISO 15031-5): одинаков на всех марках.

Режимы: 01 живые данные, 03 сохранённые ошибки, 07 ожидающие, 0A постоянные,
09 сведения об автомобиле (VIN), 04 стирание.
"""
from __future__ import annotations

from typing import Callable, Dict, List, Optional, Tuple

from .uds import dtc2_to_sae

FUNCTIONAL_ID = 0x7DF

# pid: (название, единица, декодер)
PidDef = Tuple[str, str, Callable[[bytes], float]]


def _pct(d: bytes) -> float:
    return round(d[0] * 100 / 255, 1)


def _temp(d: bytes) -> float:
    return d[0] - 40


def _trim(d: bytes) -> float:
    return round((d[0] - 128) * 100 / 128, 1)


def _u16(d: bytes) -> int:
    return (d[0] << 8) | d[1]


PIDS: Dict[int, PidDef] = {
    0x04: ("расчётная нагрузка", "%", _pct),
    0x05: ("температура ОЖ", "°C", _temp),
    0x06: ("краткосрочная коррекция, банк 1", "%", _trim),
    0x07: ("долгосрочная коррекция, банк 1", "%", _trim),
    0x08: ("краткосрочная коррекция, банк 2", "%", _trim),
    0x09: ("долгосрочная коррекция, банк 2", "%", _trim),
    0x0A: ("давление топлива", "кПа", lambda d: d[0] * 3),
    0x0B: ("давление во впуске (ДАД)", "кПа", lambda d: d[0]),
    0x0C: ("обороты", "об/мин", lambda d: _u16(d) / 4),
    0x0D: ("скорость", "км/ч", lambda d: d[0]),
    0x0E: ("угол опережения зажигания", "°", lambda d: d[0] / 2 - 64),
    0x0F: ("температура воздуха на впуске", "°C", _temp),
    0x10: ("массовый расход воздуха (ДМРВ)", "г/с", lambda d: _u16(d) / 100),
    0x11: ("положение дросселя", "%", _pct),
    0x14: ("датчик кислорода Б1Д1", "В", lambda d: round(d[0] / 200, 3)),
    0x15: ("датчик кислорода Б1Д2", "В", lambda d: round(d[0] / 200, 3)),
    0x1F: ("время с запуска", "с", lambda d: _u16(d)),
    0x21: ("пробег с горящей лампой", "км", lambda d: _u16(d)),
    0x23: ("давление в рампе", "кПа", lambda d: _u16(d) * 10),
    0x2C: ("заданный EGR", "%", _pct),
    0x2E: ("заданная продувка адсорбера", "%", _pct),
    0x2F: ("уровень топлива", "%", _pct),
    0x30: ("прогревов после сброса", "", lambda d: d[0]),
    0x31: ("пробег после сброса ошибок", "км", lambda d: _u16(d)),
    0x4D: ("время с лампой неисправности", "мин", lambda d: _u16(d)),
    0x4E: ("время после сброса ошибок", "мин", lambda d: _u16(d)),
    0x33: ("атмосферное давление", "кПа", lambda d: d[0]),
    0x3C: ("температура катализатора Б1Д1", "°C", lambda d: round(_u16(d) / 10 - 40, 1)),
    0x42: ("напряжение блока", "В", lambda d: round(_u16(d) / 1000, 2)),
    0x43: ("абсолютная нагрузка", "%", lambda d: round(_u16(d) * 100 / 255, 1)),
    0x44: ("заданная лямбда", "λ", lambda d: round(_u16(d) / 32768, 3)),
    0x45: ("относительное положение дросселя", "%", _pct),
    0x46: ("температура окружающего воздуха", "°C", _temp),
    0x49: ("педаль газа D", "%", _pct),
    0x4C: ("заданное положение дросселя", "%", _pct),
    0x5C: ("температура масла", "°C", _temp),
    0x5E: ("расход топлива", "л/ч", lambda d: round(_u16(d) / 20, 2)),
}
for _p in range(0x16, 0x1C):                                  # остальные узкополосные (раскладка PID 13)
    PIDS[_p] = (f"датчик кислорода Б{1 + (_p - 0x14) // 4}Д{1 + (_p - 0x14) % 4}", "В",
                lambda d: round(d[0] / 200, 3))
for _base in (0x24, 0x34):                                    # широкополосные: λ в первых двух байтах
    for _p in range(_base, _base + 8):
        PIDS[_p] = (f"лямбда ШДК Б{1 + (_p - _base) // 4}Д{1 + (_p - _base) % 4}", "λ",
                    lambda d: round(_u16(d) * 2 / 65536, 3))
PID_BYTES: Dict[int, int] = {
    0x0C: 2, 0x10: 2, 0x1F: 2, 0x21: 2, 0x23: 2, 0x31: 2, 0x3C: 2,
    0x42: 2, 0x43: 2, 0x44: 2, 0x5E: 2,
}
for _p in list(range(0x24, 0x2C)) + list(range(0x34, 0x3C)):
    PID_BYTES[_p] = 2

DEFAULT_LIVE = [0x0C, 0x0D, 0x05, 0x0F, 0x04, 0x0B, 0x10, 0x11, 0x06, 0x07, 0x0E, 0x42]

# настоящая длина данных PID в ответе (нужна, чтобы разобрать ответ на несколько PID сразу)
PID_LEN: Dict[int, int] = {0x01: 4, 0x02: 2, 0x03: 2, 0x0C: 2, 0x10: 2, 0x1F: 2, 0x21: 2, 0x22: 2,
                           0x23: 2, 0x31: 2, 0x32: 2, 0x3C: 2, 0x3D: 2, 0x3E: 2, 0x3F: 2, 0x41: 4,
                           0x42: 2, 0x43: 2, 0x44: 2, 0x4D: 2, 0x4E: 2, 0x50: 4, 0x53: 2, 0x54: 2,
                           0x55: 2, 0x56: 2, 0x57: 2, 0x58: 2, 0x59: 2, 0x5D: 2, 0x5E: 2}
# дизельные «задание / факт» (SAE J1979-DA; длины сверены с таблицей OBD-II PIDs)
PID_LEN.update({0x69: 7, 0x6A: 5, 0x6B: 5, 0x6C: 5, 0x6D: 11, 0x6E: 9, 0x6F: 3, 0x70: 10, 0x71: 6,
                0x72: 5, 0x73: 5, 0x74: 5})
for _p in range(0x14, 0x1C):
    PID_LEN[_p] = 2                       # узкополосные лямбды: напряжение + коррекция
for _p in list(range(0x24, 0x2C)) + list(range(0x34, 0x3C)):
    PID_LEN[_p] = 4                       # широкополосные лямбды


def pid_len(pid: int) -> int:
    return PID_LEN.get(pid, 1)


def parse_multi_pid(resp: Optional[bytes], asked: List[int]) -> Optional[Dict[int, bytes]]:
    """Ответ на запрос нескольких PID сразу (01 0C 06 07 ...): 41 PID данные PID данные...
    Блок не обязан отдать все - неподдержанные пропускает. None - ответ не разобрать."""
    if not resp or resp[0] != 0x41:
        return None
    out: Dict[int, bytes] = {}
    i = 1
    while i < len(resp):
        pid = resp[i]
        if pid not in asked or pid in out:
            break                             # дальше добивка или мусор
        n = pid_len(pid)
        if i + 1 + n > len(resp):
            return None
        out[pid] = resp[i + 1:i + 1 + n]
        i += 1 + n
    return out or None

READINESS_COMMON = [(0x01, "пропуски"), (0x02, "топливная система"), (0x04, "компоненты")]


def decode_pid(pid: int, data: bytes) -> Optional[Tuple[str, float, str]]:
    """(название, значение, единица) или None, если PID не знаем / мало данных."""
    spec = PIDS.get(pid)
    if spec is None or len(data) < PID_BYTES.get(pid, 1):
        return None
    name, unit, fn = spec
    return name, fn(data), unit


def supported_pids(base: int, bitmap: bytes) -> List[int]:
    """Ответ на PID 00/20/40/60: битовая маска поддерживаемых PID."""
    out = []
    for i in range(min(len(bitmap), 4) * 8):
        if bitmap[i // 8] & (0x80 >> (i % 8)):
            out.append(base + i + 1)
    return out


def decode_dtc_payload(payload: bytes, is_can: bool) -> List[str]:
    """Ответ режимов 03/07/0A -> список кодов P0xxx.

    На CAN после байта режима идёт счётчик кодов, на K-line/J1850 его нет.
    """
    if not payload or payload[0] not in (0x43, 0x47, 0x4A):
        return []
    body = payload[2:] if is_can else payload[1:]
    codes = []
    for i in range(0, len(body) - 1, 2):
        b0, b1 = body[i], body[i + 1]
        if b0 == 0 and b1 == 0:
            continue
        codes.append(dtc2_to_sae(b0, b1))
    return codes


def decode_vin(payloads: List[bytes], is_can: bool) -> Optional[str]:
    """Ответ(ы) на 09 02 -> VIN."""
    chars = bytearray()
    for p in payloads:
        if len(p) < 3 or p[0] != 0x49 or p[1] != 0x02:
            continue
        chars.extend(p[3:])         # p[2] - число элементов (CAN) или номер строки
        if is_can:
            break
    text = bytes(b for b in chars if 0x20 < b < 0x7F).decode("ascii", "ignore")
    return text[-17:] if len(text) >= 17 else (text or None)


def cleared_assess(distance_km, warmups, minutes, not_ready_count):
    """Похоже ли, что коды недавно стёрты. -> (предупреждать, [причины])."""
    reasons = []
    if distance_km is not None and distance_km < 80:
        reasons.append(f"пробег после сброса {distance_km} км")
    if warmups is not None and warmups < 3:
        reasons.append(f"прогревов после сброса {warmups}")
    if minutes is not None and minutes < 60:
        reasons.append(f"с момента сброса {minutes} мин")
    warn = bool(reasons) and (not_ready_count > 0 or len(reasons) >= 2)
    return warn, reasons


def decode_monitor_status(data: bytes) -> Dict[str, object]:
    """PID 01: лампа, число кодов, готовность мониторов (общая часть)."""
    if len(data) < 4:
        return {}
    not_ready = [name for bit, name in READINESS_COMMON
                 if data[1] & bit and data[1] & (bit << 4)]
    return {
        "mil": bool(data[0] & 0x80),
        "dtc_count": data[0] & 0x7F,
        "diesel": bool(data[1] & 0x08),
        "not_ready_common": not_ready,
        "not_ready_other": bin(data[2] & data[3]).count("1"),
    }


# --- расшифровка производителя по VIN (WMI): только общеизвестные --------------
WMI_BRANDS: List[Tuple[str, str, str]] = [
    # (префикс, марка, папка в brands/)
    ("WAU", "Audi", "vag"), ("WA1", "Audi", "vag"), ("WUA", "Audi Sport", "vag"),
    ("TRU", "Audi (Венгрия)", "vag"),
    ("WVW", "Volkswagen", "vag"), ("WVG", "Volkswagen", "vag"),
    ("WV1", "Volkswagen Commercial", "vag"), ("WV2", "Volkswagen Commercial", "vag"),
    ("3VW", "Volkswagen (Мексика)", "vag"), ("1VW", "Volkswagen (США)", "vag"),
    ("XW8", "Volkswagen/Skoda (Калуга)", "vag"),
    ("TMB", "Skoda", "vag"), ("VSS", "Seat", "vag"),
    ("WP0", "Porsche", "porsche"), ("WP1", "Porsche", "porsche"),
    ("XSI", "Эмулятор", "sim"),
    ("WBA", "BMW", "bmw"), ("WBS", "BMW M", "bmw"), ("WBY", "BMW i", "bmw"),
    ("WMW", "MINI", "bmw"), ("4US", "BMW (США)", "bmw"), ("5UX", "BMW X (США)", "bmw"),
    ("5YM", "BMW X M (США)", "bmw"), ("X4X", "BMW (Автотор)", "bmw"), ("LBV", "BMW (Китай, BMW Brilliance)", "bmw"),
    ("WDB", "Mercedes-Benz", "mercedes"), ("WDD", "Mercedes-Benz", "mercedes"),
    ("WDC", "Mercedes-Benz", "mercedes"), ("W1K", "Mercedes-Benz", "mercedes"),
    ("WDF", "Mercedes-Benz (фургоны)", "mercedes"), ("W1N", "Mercedes-Benz (SUV)", "mercedes"),
    ("W1V", "Mercedes-Benz (фургоны)", "mercedes"), ("4JG", "Mercedes-Benz (США)", "mercedes"),
    ("55S", "Mercedes-Benz (США)", "mercedes"),
    ("W0L", "Opel (GM)", "gm"), ("W0V", "Opel (GM; модели с 2017 на базе PSA - словарь psa)", "gm"),
    ("1G1", "Chevrolet", "gm"), ("1GC", "Chevrolet (грузовые)", "gm"), ("1GN", "Chevrolet (SUV)", "gm"),
    ("1GT", "GMC", "gm"), ("1GK", "GMC", "gm"), ("1G4", "Buick", "gm"), ("1G6", "Cadillac", "gm"),
    ("1GY", "Cadillac", "gm"), ("2G1", "Chevrolet (Канада)", "gm"), ("3G1", "Chevrolet (Мексика)", "gm"),
    ("3GN", "Chevrolet (Мексика)", "gm"), ("KL1", "Chevrolet (GM Korea)", "gm"),
    ("KL7", "Chevrolet/Daewoo (GM Korea)", "gm"), ("KL8", "Chevrolet (GM Korea)", "gm"),
    ("KLA", "Daewoo", "gm"), ("KL4", "Buick (GM Korea)", "gm"),
    ("XUF", "Chevrolet/Opel (GM Россия)", "gm"), ("XUU", "Chevrolet/Opel/Cadillac (Автотор)", "gm"),
    ("XWB", "Daewoo/Ravon/Chevrolet (Узбекистан)", "gm"), ("X9L", "Chevrolet Niva (GM-АвтоВАЗ)", "lada"),
    ("WF0", "Ford (Германия)", "ford"), ("X9F", "Ford (Россия)", "ford"),
    ("1FA", "Ford (США)", "ford"), ("1FM", "Ford (США)", "ford"), ("1FT", "Ford (США)", "ford"),
    ("2FM", "Ford (Канада)", "ford"), ("3FM", "Ford (Мексика)", "ford"),
    ("Z94", "Hyundai/Kia (Россия)", "hyundai-kia"),
    ("KMH", "Hyundai", "hyundai-kia"), ("KNA", "Kia", "hyundai-kia"), ("KND", "Kia", "hyundai-kia"),
    ("XTA", "Lada", "lada"), ("VF1", "Renault", "renault"), ("X7L", "Renault (Россия)", "renault"),
    ("UU1", "Dacia", "renault"),
    ("JTD", "Toyota", "toyota"), ("JTM", "Toyota", "toyota"), ("JTE", "Toyota", "toyota"),
    ("JTN", "Toyota", "toyota"), ("JTH", "Lexus", "toyota"), ("JTJ", "Lexus", "toyota"),
    ("SB1", "Toyota (Великобритания)", "toyota"), ("VNK", "Toyota (Франция)", "toyota"),
    ("NMT", "Toyota (Турция)", "toyota"), ("XW7", "Toyota (Россия)", "toyota"),
    ("4T1", "Toyota (США)", "toyota"), ("5TD", "Toyota (США)", "toyota"), ("2T3", "Toyota (Канада)", "toyota"),
    # Китай: коды из статьи Wikipedia «Vehicle identification number» (список WMI)
    ("LGW", "Great Wall / Haval", "china"), ("X9X", "Great Wall / Haval (Россия)", "china"),
    ("Y7C", "Great Wall (KrASZ)", "china"),
    ("LVV", "Chery", "china"), ("LVM", "Chery Commercial", "china"),
    ("L6T", "Geely", "china"), ("LB3", "Geely", "china"), ("Y4K", "Geely (BelGee, Беларусь)", "china"),
    ("LS5", "Changan", "changan"),
    ("LC0", "BYD", "china"), ("LA9", "BYD", "china"), ("LGX", "BYD", "china"), ("LPE", "BYD", "china"),
    ("LFP", "FAW", "china"), ("LJ1", "JAC", "china"), ("LGJ", "Dongfeng Fengshen", "china"),
    ("LFV", "FAW-Volkswagen", "vag"), ("LFM", "FAW Toyota", "toyota"), ("LTV", "FAW Toyota", "toyota"),
    ("LJD", "Dongfeng Yueda Kia", "hyundai-kia"),
    ("JN1", "Nissan", "nissan"), ("Z8N", "Nissan (Россия)", "nissan"), ("JN8", "Nissan", "nissan"),
    ("1N4", "Nissan (США)", "nissan"), ("5N1", "Nissan (США)", "nissan"), ("SJN", "Nissan (Великобритания)", "nissan"),
    ("JNK", "Infiniti", "nissan"),
    ("JHM", "Honda", "honda"), ("JHL", "Honda", "honda"), ("SHH", "Honda (Великобритания)", "honda"),
    ("1HG", "Honda (США)", "honda"), ("2HG", "Honda (Канада)", "honda"), ("5J6", "Honda (США)", "honda"),
    ("JH4", "Acura", "honda"),
    ("VF3", "Peugeot", "psa"), ("VR3", "Peugeot", "psa"), ("VF7", "Citroen", "psa"),
    ("VR7", "Citroen", "psa"), ("VR1", "DS", "psa"),
    ("JF1", "Subaru", "subaru"), ("JF2", "Subaru", "subaru"), ("JF3", "Subaru", "subaru"),
    ("4S3", "Subaru (США)", "subaru"), ("4S4", "Subaru (США)", "subaru"), ("4S6", "Subaru (США)", "subaru"),
    ("1C3", "Chrysler/Dodge", "chrysler"), ("2C3", "Chrysler/Dodge", "chrysler"),
    ("1C4", "Jeep/Chrysler/Dodge", "chrysler"), ("2C4", "Chrysler/Dodge", "chrysler"),
    ("3C4", "Jeep/Chrysler", "chrysler"), ("1C6", "RAM", "chrysler"), ("3C6", "RAM", "chrysler"),
    ("3C7", "RAM", "chrysler"), ("1J4", "Jeep", "chrysler"), ("1J8", "Jeep", "chrysler"),
    ("1D7", "Dodge (грузовые)", "chrysler"), ("3D7", "Dodge RAM", "chrysler"),
    ("1D3", "Dodge", "chrysler"), ("2D3", "Dodge", "chrysler"), ("2D4", "Dodge", "chrysler"),
    ("1B3", "Dodge", "chrysler"), ("2B3", "Dodge", "chrysler"), ("ZAC", "Jeep (Италия)", "chrysler"),
    ("JMZ", "Mazda", "mazda"), ("JM1", "Mazda", "mazda"), ("JMB", "Mitsubishi", "mitsubishi"), ("JMY", "Mitsubishi", "mitsubishi"),
    ("JA3", "Mitsubishi", "mitsubishi"), ("JA4", "Mitsubishi", "mitsubishi"),
    ("4A3", "Mitsubishi (США)", "mitsubishi"), ("4A4", "Mitsubishi (США)", "mitsubishi"),
    ("Z8T", "Mitsubishi (ПСМА Рус, Калуга)", "mitsubishi"),
]


def brand_from_vin(vin: Optional[str]) -> Tuple[str, str]:
    """(марка, папка) по первым трём знакам VIN. Таблица неполная."""
    if not vin or len(vin) < 3:
        return "не определена", ""
    wmi = vin[:3].upper()
    for prefix, brand, folder in WMI_BRANDS:
        if wmi == prefix:
            return brand, folder
    return f"не определена (WMI {wmi})", ""



# ---------------- режим 06: результаты самопроверок (только CAN, SAE J1979) ----------------
MISFIRE_MIDS = list(range(0xA2, 0xAE))          # A2 - цилиндр 1 ... AD - цилиндр 12
MISFIRE_EWMA, MISFIRE_CYCLE = 0x0B, 0x0C        # TID: среднее за 10 циклов / за текущий цикл


def decode_mode06(payload: bytes) -> List[Tuple[int, int, int, int, int, int]]:
    """46 [MID TID UASID знач(2) мин(2) макс(2)]... -> [(mid, tid, uasid, знач, мин, макс)]."""
    out = []
    body = payload[1:] if payload[:1] == b"\x46" else b""
    for i in range(0, len(body) - 8, 9):
        mid, tid, unit = body[i], body[i + 1], body[i + 2]
        val, lo, hi = (int.from_bytes(body[i + k:i + k + 2], "big") for k in (3, 5, 7))
        out.append((mid, tid, unit, val, lo, hi))
    return out


def supported_mids(payload: bytes, base: int) -> List[int]:
    """46 base [4 байта маски] -> какие MID с base+1 по base+0x20 поддержаны."""
    if len(payload) < 6 or payload[0] != 0x46 or payload[1] != base:
        return []
    mask = int.from_bytes(payload[2:6], "big")
    return [base + 1 + i for i in range(32) if mask & (1 << (31 - i))]


# ---------- режим 06 целиком: все самопроверки, которые ЭБУ сам прогнал (SAE J1979) ----------
MID_BASES = (0x00, 0x20, 0x40, 0x60, 0x80, 0xA0, 0xC0, 0xE0)


def _bank_sensor(i: int) -> str:
    return f"ряд {i // 4 + 1}, датчик {i % 4 + 1}"


def physical_tx(rx: int) -> Optional[int]:
    """Адрес запроса к блоку по адресу его ответа на общий запрос (7E8 -> 7E0, 18DAF110 -> 18DA10F1)."""
    if 0x7E8 <= rx <= 0x7EF:
        return rx - 8
    if rx >> 16 == 0x18DA and rx & 0xFF00 == 0xF100:
        return 0x18DA00F1 | ((rx & 0xFF) << 8)
    return None


def mid_name(mid: int) -> str:
    """Что проверяет монитор MID - по-русски."""
    if 0x01 <= mid <= 0x10:
        return "датчик кислорода " + _bank_sensor(mid - 0x01)
    if 0x21 <= mid <= 0x24:
        return f"катализатор ряд {mid - 0x20}"
    if 0x31 <= mid <= 0x34:
        return f"EGR ряд {mid - 0x30}"
    if 0x35 <= mid <= 0x38:
        return f"фазорегулятор (VVT) ряд {mid - 0x34}"
    evap = {0x39: "EVAP: утечка 0.150\" (~4 мм)", 0x3A: "EVAP: утечка 0.090\" (~2 мм)",
            0x3B: "EVAP: утечка 0.040\" (~1 мм)", 0x3C: "EVAP: утечка 0.020\" (~0.5 мм)",
            0x3D: "EVAP: поток продувки адсорбера"}
    if mid in evap:
        return evap[mid]
    if 0x41 <= mid <= 0x50:
        return "подогрев датчика кислорода " + _bank_sensor(mid - 0x41)
    if 0x61 <= mid <= 0x64:
        return f"подогреваемый катализатор ряд {mid - 0x60}"
    if 0x71 <= mid <= 0x74:
        return f"вторичный воздух {mid - 0x70}"
    if 0x81 <= mid <= 0x84:
        return f"топливная система ряд {mid - 0x80}"
    if 0x85 <= mid <= 0x86:
        return f"наддув ряд {mid - 0x84}"
    if 0x90 <= mid <= 0x91:
        return f"накопительный нейтрализатор NOx ряд {mid - 0x8F}"
    if 0x98 <= mid <= 0x99:
        return f"катализатор NOx (SCR) ряд {mid - 0x97}"
    if mid == 0xA1:
        return "пропуски воспламенения (общие)"
    if 0xA2 <= mid <= 0xAD:
        return f"пропуски цилиндр {mid - 0xA1}"
    if 0xB0 <= mid <= 0xB1:
        return f"сажевый фильтр ряд {mid - 0xAF}"
    return f"монитор MID {mid:02X}"


TID_NAMES = {0x01: "порог богато->бедно", 0x02: "порог бедно->богато",
             0x03: "низкое напряжение для времени переключения",
             0x04: "высокое напряжение для времени переключения",
             0x05: "время переключения богато->бедно", 0x06: "время переключения бедно->богато",
             0x07: "минимальное напряжение", 0x08: "максимальное напряжение",
             0x09: "время между переключениями", 0x0A: "период сигнала",
             0x0B: "пропуски, среднее за 10 циклов", 0x0C: "пропуски за текущий цикл"}


def tid_name(tid: int) -> str:
    return TID_NAMES.get(tid, f"тест производителя {tid:02X}")


# единицы и масштаб (Unit and Scaling ID, SAE J1979 прил. E) - только надёжно известные
UNIT_SCALE: Dict[int, Tuple[float, float, str]] = {   # id -> (множитель, сдвиг, единица)
    0x01: (1, 0, ""), 0x02: (0.1, 0, ""), 0x03: (0.01, 0, ""), 0x04: (0.001, 0, ""),
    0x07: (0.25, 0, "об/мин"), 0x08: (0.01, 0, "км/ч"), 0x09: (1, 0, "км/ч"),
    0x0A: (0.000122, 0, "В"), 0x0B: (0.001, 0, "В"), 0x0C: (0.01, 0, "В"),
    0x0D: (0.00390625, 0, "мА"), 0x0E: (0.001, 0, "А"), 0x0F: (0.01, 0, "А"),
    0x10: (1, 0, "мс"), 0x11: (100, 0, "мс"), 0x12: (1, 0, "с"),
    0x13: (1, 0, "мОм"), 0x14: (1, 0, "Ом"), 0x15: (1, 0, "кОм"),
    0x16: (0.1, -40, "°C"), 0x17: (0.01, 0, "кПа"), 0x1A: (1, 0, "кПа"),
    0x1C: (0.01, 0, "°"), 0x1D: (0.5, 0, "°"), 0x20: (0.0039062, 0, ""),
    0x22: (1, 0, "Гц"), 0x24: (1, 0, "отсч."), 0x25: (1, 0, "км"),
    0x27: (0.01, 0, "г/с"), 0x2F: (0.01, 0, "%"), 0x34: (1, 0, "мин"), 0x35: (10, 0, "мс"),
    0x81: (1, 0, ""), 0x82: (0.1, 0, ""), 0x83: (0.01, 0, ""), 0x84: (0.001, 0, ""),
    0x8A: (0.000122, 0, "В"), 0x8B: (0.001, 0, "В"), 0x8C: (0.01, 0, "В"),
    0x8E: (0.001, 0, "А"), 0x90: (1, 0, "мс"), 0x96: (0.1, 0, "°C"),
    0x9C: (0.01, 0, "°"), 0x9D: (0.5, 0, "°"), 0xAF: (0.01, 0, "%"),
}


def _signed(unit: int, raw: int) -> int:
    return raw - 0x10000 if unit >= 0x80 and raw >= 0x8000 else raw


def scaled(unit: int, raw: int) -> str:
    """Сырое значение режима 06 -> текст с единицей (если масштаб неизвестен - сырое)."""
    v = _signed(unit, raw)
    if unit not in UNIT_SCALE:
        return f"{v} (ед. {unit:02X})"
    mul, off, name = UNIT_SCALE[unit]
    num = v * mul + off
    text = f"{num:.0f}" if mul >= 1 and off == 0 else f"{num:.3f}".rstrip("0").rstrip(".")
    return f"{text} {name}".strip()


def test_verdict(unit: int, val: int, lo: int, hi: int) -> str:
    """'fail' - вне пределов; 'edge' - в пределах, но у самой границы (10 %);
    'ok' - в норме; 'not_run' - ЭБУ ещё не прогонял тест (всё по нулям)."""
    if val == lo == hi == 0:
        return "not_run"
    v, a, b = _signed(unit, val), _signed(unit, lo), _signed(unit, hi)
    if v < a or v > b:
        return "fail"
    floor, ceil = (-0x8000, 0x7FFF) if unit >= 0x80 else (0, 0xFFFF)
    low_on, high_on = a != floor, b != ceil
    if low_on and high_on:
        margin = 0.1 * (b - a)
    else:
        margin = 0.1 * abs(b if high_on else a)
    if margin <= 0:
        return "ok"
    if (high_on and v >= b - margin) or (low_on and v <= a + margin):
        return "edge"
    return "ok"


def limits_text(unit: int, lo: int, hi: int) -> str:
    a, b = _signed(unit, lo), _signed(unit, hi)
    floor, ceil = (-0x8000, 0x7FFF) if unit >= 0x80 else (0, 0xFFFF)
    if a != floor and b != ceil:
        return f"{scaled(unit, lo)} ... {scaled(unit, hi)}"
    if b != ceil:
        return f"не больше {scaled(unit, hi)}"
    if a != floor:
        return f"не меньше {scaled(unit, lo)}"
    return "без пределов"
