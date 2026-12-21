"""Разбор неисправности для любой марки: от данных - к причинам и плану проверок.

На входе снимок машины (общий OBD-II: коды, живые параметры) и симптомы со слов
человека. На выходе - вероятные причины с доводами и кратчайший план проверок:
от быстрых и бесплатных к дорогим, у каждой - норма и что делать, если не так.

Здесь только общеизвестные закономерности бензинового двигателя и стандарт SAE
(общие коды P0xxx/U0xxx). Это подсказка для агента, а не приговор: финальное
решение агент принимает сам, с учётом марки, кодов других блоков и истории.
"""
from __future__ import annotations

import json
import re
import time
from uuid import uuid4
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import dtc_text, obd2

# ----------------------------------------------------------------------------------
# Каталог причин. Проверка: (цена 1..3, что сделать, норма, если не так)
Check = Tuple[int, str, str, str]

CAUSES: Dict[str, Tuple[str, List[Check]]] = {
    "vacuum_leak": ("Подсос воздуха после ДМРВ (шланги, прокладка впуска, вентиляция картера, "
                    "вакуумный усилитель)", [
        (1, "Осмотр и прослушка впуска на ХХ: шланги вентиляции картера, вакуумный усилитель, "
            "патрубок после ДМРВ", "шипения нет, шланги целые", "заменить найденное"),
        (1, "Тест смеси mixture_test(): ХХ и 2500 об/мин одним вызовом, коррекции рядом",
            "коррекция на 2500 падает к норме - это подсос", "растёт - смотри топливо и ДМРВ"),
        (2, "Дымогенератор во впуск", "дыма снаружи нет", "место выхода дыма = место подсоса"),
    ]),
    "fuel_delivery": ("Недолив топлива: насос, фильтр, регулятор давления, форсунки", [
        (2, "Давление топлива манометром на ХХ и под нагрузкой (перегазовка)", "по норме марки и не падает под нагрузкой",
            "падает под нагрузкой - насос/фильтр/сетка; низкое везде - регулятор/насос"),
        (3, "Баланс/производительность форсунок", "разброс в норме", "заменить/промыть форсунки"),
    ]),
    "maf_under": ("ДМРВ занижает расход воздуха", [
        (1, "Отключить разъём ДМРВ на прогретом и посмотреть коррекцию",
            "коррекция не меняется", "коррекция пришла в норму - чистить/менять ДМРВ"),
    ]),
    "rich": ("Переобогащение: подтекающие форсунки, высокое давление топлива, открыт клапан "
             "адсорбера, ДМРВ завышает", [
        (1, "Пережать шланг продувки адсорбера на ХХ", "коррекция не меняется",
            "коррекция ушла к нулю - клапан продувки (заменить)"),
        (2, "Давление топлива и удержание после выключения", "в норме, держится",
            "высокое - регулятор; падает - подтекают форсунки или обратный клапан насоса"),
    ]),
    "o2_sensor": ("Датчик кислорода до катализатора (или его подогрев/проводка)", [
        (1, "Тест лямбд o2_test(): прогретый, 2500 об/мин и три сброса газа - размах, частота, отклик на отсечку",
            "прыгает 0.1-0.9 В, на отсечке в бедную за доли секунды", "застыл или вялый - датчик"),
        (1, "Подогрев и проводка: сопротивление нагревателя, питание, масса",
            "по норме марки (обычно единицы Ом)", "обрыв подогрева - заменить датчик"),
    ]),
    "thermostat": ("Термостат открыт или врёт датчик температуры ОЖ", [
        (1, "Тест прогрева warmup_test() с холодного пуска: кривая ОЖ, где открылся термостат и как держит",
            "открылся при 80-95 °C и держит 85-100 °C",
            "встал ниже 75 °C или на ходу падает - термостат; расходится с воздухом на холодном - датчик"),
        (1, "Сравнить показание датчика с пирометром на корпусе термостата",
            "сходится в пределах ~5 °C", "не сходится - датчик/проводка"),
    ]),
    "overheat": ("Перегрев: термостат не открывается, вентилятор радиатора, помпа, воздушная пробка, "
                 "радиатор, прокладка ГБЦ", [
        (1, "Тест прогрева warmup_test(): открывается ли термостат и включается ли вентилятор при 95-105 °C",
            "открылся при 80-95 °C, вентилятор включился",
            "растёт без полки - термостат/помпа; открылся, но уходит вверх на ХХ - вентилятор/радиатор"),
        (1, "На холодном: уровень ОЖ, течи, пузыри или запах выхлопа в бачке (тест на CO2)",
            "уровень в норме, газов нет", "газы в ОЖ - прокладка ГБЦ"),
        (2, "Радиатор пирометром на горячем: вход и выход, холодные зоны по сотам",
            "равномерно, выход на 10-20 °C холоднее входа", "холодные зоны - радиатор забит"),
    ]),
    "charging": ("Зарядка: генератор, ремень, клеммы, массы", [
        (1, "Напряжение на клеммах АКБ на работающем, затем с фарами и печкой",
            "13.5-14.7 В и держится", "ниже - генератор/ремень/провода; выше 14.9 - регулятор"),
        (1, "Падение напряжения на плюсе генератор-АКБ и на массе под нагрузкой",
            "меньше 0.3 В", "почистить/обжать соединение"),
    ]),
    "battery": ("Слабая АКБ", [
        (1, "Тестер АКБ или нагрузочная вилка, напряжение покоя", "покой 12.5-12.8 В, тест в норме",
            "зарядить и повторить; не держит - менять"),
    ]),
    "misfire_random": ("Случайные пропуски: подсос, низкое давление топлива, общее зажигание", [
        (1, "Тест пропусков misfire_test(): в каких цилиндрах и когда - на ХХ или на 2500",
            "пропуски в одном цилиндре", "размазаны - смесь (mixture_test), подсос, давление топлива"),
        (1, "Свечи (износ, зазор, нагар) и состояние высоковольтной части",
            "свечи по регламенту", "заменить"),
    ]),
    "catalyst": ("Катализатор (или задний датчик кислорода)", [
        (1, "Сначала устранить пропуски и ошибки смеси: они губят и обманывают катализатор",
            "других кодов нет", "сначала они"),
        (1, "Тест лямбд o2_test(): на 2500 задняя против передней, отклик задней на отсечку",
            "задняя ровная, передняя прыгает", "задняя повторяет переднюю - катализатор"),
        (1, "Подсос выхлопа до заднего датчика (прокладки, гофра, трещины) - даёт ложный P0420",
            "герметично", "устранить и проверить снова"),
        (1, "После ремонта: diagnose ещё раз после поездки - самопроверка катализатора в режиме 06 "
            "должна пройти", "в пределах", "катализатор менять"),
    ]),
    "comm": ("Связь между блоками (CAN): питание/масса блока, проводка шины", [
        (1, "Питание и массы блока, который пропал из связи", "напряжение как на АКБ",
            "восстановить питание/массу"),
        (1, "Сопротивление между пинами 6 и 14 OBD (зажигание выключено)", "около 60 Ом",
            "120 Ом - обрыв одного терминатора/ветки; ~0 - замыкание шины"),
    ]),
    "ckp_cmp": ("Датчики положения коленвала/распредвала или метки ГРМ", [
        (2, "Разъём, питание, сигнал датчика (осциллограф при прокрутке)", "сигнал чистый",
            "заменить датчик/починить проводку"),
        (3, "Метки ГРМ, растяжение цепи", "метки совпадают", "ремонт ГРМ"),
    ]),
    "vvt": ("Фазорегулятор: масло, клапан, цепь", [
        (1, "Уровень и состояние масла", "уровень по щупу, масло не убитое", "заменить масло"),
        (2, "Клапан фазорегулятора: сопротивление, сеточка, работа от команды",
            "по норме марки", "почистить/заменить клапан"),
        (3, "Метки и растяжение цепи", "в норме", "ремонт ГРМ"),
    ]),
    "evap": ("Система улавливания паров: крышка бака, клапан продувки, шланги", [
        (1, "Крышка бензобака и её уплотнение", "закрыта, щёлкает", "закрыть/заменить"),
        (2, "Дымогенератор в систему EVAP", "утечек нет", "заменить найденное"),
    ]),
    "egr": ("Клапан EGR и каналы (нагар)", [
        (2, "Снять и осмотреть клапан и каналы", "чисто, ход свободный", "почистить/заменить"),
    ]),
    "knock": ("Датчик детонации и его цепь", [
        (1, "Момент затяжки датчика, разъём, проводка", "затянут по норме, контакты чистые",
            "затянуть/починить"),
    ]),
    "maf_circuit": ("ДМРВ и его проводка", [
        (1, "Разъём, питание и масса ДМРВ; расход воздуха на ХХ и при перегазовке (obd_live 10)",
            "растёт плавно с оборотами", "провал/скачки - датчик или проводка"),
    ]),
    "idle": ("Холостой ход: загрязнённый дроссель, подсос", [
        (1, "Осмотр и чистка дроссельной заслонки, затем адаптация по марке",
            "заслонка чистая", "почистить и адаптировать"),
    ]),
    "vss": ("Датчик скорости / ABS-датчики", [
        (1, "Скорость в живых данных против спидометра; коды блока ABS",
            "совпадает", "датчик/проводка/венец"),
    ]),
    "o2_rear": ("Задний датчик кислорода (после катализатора), его подогрев или проводка", [
        (1, "Тест лямбд o2_test(): задняя на 2500 ровная 0.5-0.8 В, на сбросе газа падает к 0.1 В",
            "реагирует на сброс газа", "застыл - датчик/проводка"),
        (1, "Подогрев: сопротивление нагревателя, питание и масса на разъёме",
            "по норме марки (обычно единицы Ом)", "обрыв - заменить датчик"),
        (2, "Подсос выхлопа до заднего датчика (прокладки, трещины)", "герметично",
            "устранить - иначе датчик врёт"),
    ]),
    "sec_air": ("Вторичный воздух: насос, клапан, шланги", [
        (1, "На холодном пуске: насос гудит первые ~60 с, шланги целые", "работает",
            "предохранитель/реле/насос/шланг"),
        (2, "Обратный клапан и каналы (нагар)", "проходимы", "почистить/заменить"),
    ]),
    "fuel_system": ("Смесь вне пределов адаптации: подсос, давление топлива, ДМРВ, форсунки", [
        (1, "Тест смеси mixture_test(): ХХ и 2500 об/мин одним вызовом, коррекции рядом",
            "коррекции в пределах ±10 %", "падает на оборотах - подсос; растёт - топливо/ДМРВ"),
        (2, "Давление топлива манометром на ХХ и под нагрузкой", "по норме марки",
            "насос/фильтр/регулятор"),
    ]),
    "boost": ("Наддув: утечки после турбины, перепускной клапан/актуатор, датчик давления наддува", [
        (1, "Осмотр патрубков интеркулера и хомутов, масло в патрубках", "целые, сухие",
            "заменить патрубок/хомут"),
        (2, "Опрессовка впуска 1-1.5 бар", "давление держится", "место утечки - заменить"),
        (2, "Актуатор/клапан управления турбиной: ход, вакуум или команда", "двигается полностью",
            "заменить/отрегулировать"),
    ]),
    "nox": ("Система снижения NOx: AdBlue/SCR или накопительный нейтрализатор, датчики NOx", [
        (1, "Уровень и качество AdBlue, коды блока SCR", "в норме", "заменить жидкость/датчик"),
        (2, "Датчики NOx до и после нейтрализатора", "показания разумные", "заменить датчик"),
    ]),
    "dpf": ("Сажевый фильтр: забит, датчик перепада давления, трубки датчика", [
        (1, "Трубки датчика перепада: целые, не перепутаны, не забиты", "в порядке", "заменить трубки"),
        (2, "Перепад давления на ХХ и 2500 и сажа в живых данных марки", "по норме марки",
            "регенерация/промывка/замена"),
    ]),
    "misfire_cyl": ("Пропуски в одном цилиндре", [
        (1, "Тест пропусков misfire_test(): растут ли счётчики этого цилиндра и когда (ХХ или 2500)",
            "не растут - пропуски плавающие", "растут - перестановки по плану теста"),
        (1, "Поменять катушку и свечу этого цилиндра с соседним и стереть коды",
            "ошибка осталась на цилиндре", "ошибка переехала - менять переехавшую деталь"),
        (2, "Компрессия цилиндра", "ровная по цилиндрам", "низкая - механика (кольца, клапаны)"),
        (2, "Форсунка цилиндра: поменять местами или баланс", "в норме", "заменить форсунку"),
    ]),
}

# --------------------- самопроверки ЭБУ (режим 06) -> причина ------------------------
def _mid_cause(mid: int) -> Optional[str]:
    if 0x01 <= mid <= 0x10:
        return "o2_sensor" if (mid - 0x01) % 4 == 0 else "o2_rear"
    if 0x41 <= mid <= 0x50:
        return "o2_sensor" if (mid - 0x41) % 4 == 0 else "o2_rear"
    if 0x21 <= mid <= 0x24 or 0x61 <= mid <= 0x64:
        return "catalyst"
    if 0x31 <= mid <= 0x34:
        return "egr"
    if 0x35 <= mid <= 0x38:
        return "vvt"
    if 0x39 <= mid <= 0x3D:
        return "evap"
    if 0x71 <= mid <= 0x74:
        return "sec_air"
    if 0x81 <= mid <= 0x84:
        return "fuel_system"
    if 0x85 <= mid <= 0x86:
        return "boost"
    if 0x90 <= mid <= 0x91 or 0x98 <= mid <= 0x99:
        return "nox"
    if 0xB0 <= mid <= 0xB1:
        return "dpf"
    return None


# ---------------------------- коды SAE (общие) ---------------------------------------
def _code_causes(code: str) -> List[Tuple[str, int, str]]:
    """(причина, вес, пояснение) для общего кода вида P0171."""
    m = re.match(r"^([PCBU])([0-3])([0-9A-F]{3})", code.upper())
    if not m:
        return []
    letter, digit, rest = m.group(1), m.group(2), m.group(3)
    if letter == "U":
        return [("comm", 3, "код связи между блоками")]
    if letter != "P" or digit != "0":
        return []                                    # коды производителя: смысл знает агент марки
    try:
        n = int(rest, 16) if not rest.isdigit() else int(rest)
    except ValueError:
        return []
    if code[1:5] in ("0171", "0174"):
        return [("vacuum_leak", 3, "бедная смесь"), ("fuel_delivery", 2, "бедная смесь"),
                ("maf_under", 2, "бедная смесь")]
    if code[1:5] in ("0172", "0175"):
        return [("rich", 3, "богатая смесь"), ("o2_sensor", 1, "богатая смесь")]
    if code[1:5] == "0300":
        return [("misfire_random", 3, "случайные пропуски"), ("vacuum_leak", 1, "пропуски"),
                ("fuel_delivery", 1, "пропуски")]
    if 301 <= n <= 312:
        return [("misfire_cyl", 4, f"пропуски в цилиндре {n - 300}")]
    if code[1:5] in ("0420", "0430"):
        return [("catalyst", 3, "эффективность катализатора")]
    if 100 <= n <= 104:
        return [("maf_circuit", 3, "цепь/сигнал ДМРВ"), ("vacuum_leak", 1, "ДМРВ не сходится")]
    if n == 128 or 115 <= n <= 119 or n == 125 or 597 <= n <= 599:
        return [("thermostat", 3, "температура ОЖ" if n < 597 else "управление электронным термостатом")]
    if n == 217:
        return [("overheat", 4, "перегрев двигателя")]
    if 480 <= n <= 485:
        return [("overheat", 3, "вентилятор охлаждения")]
    if 130 <= n <= 167:
        return [("o2_sensor", 3, "датчик кислорода")]
    if 400 <= n <= 409:
        return [("egr", 3, "EGR")]
    if 440 <= n <= 457:
        return [("evap", 3, "улавливание паров")]
    if 325 <= n <= 334:
        return [("knock", 3, "датчик детонации")]
    if 335 <= n <= 349:
        return [("ckp_cmp", 3, "датчик положения вала")]
    if 16 <= n <= 19:
        return [("ckp_cmp", 2, "рассогласование валов"), ("vvt", 2, "рассогласование валов")]
    if 10 <= n <= 15 or 20 <= n <= 25:
        return [("vvt", 3, "фазорегулятор")]
    if 500 <= n <= 503:
        return [("vss", 3, "датчик скорости")]
    if 505 <= n <= 507:
        return [("idle", 3, "холостой ход")]
    if 560 <= n <= 563:
        return [("charging", 3, "напряжение бортсети")]
    return []


SYMPTOMS = [
    (r"троит|трясёт|трясет|пропуск", [("misfire_random", 1), ("misfire_cyl", 1)]),
    (r"плава|скач.*обор|глохнет", [("idle", 2), ("vacuum_leak", 1)]),
    (r"не завод|долго завод|плохо завод", [("ckp_cmp", 2), ("fuel_delivery", 2), ("battery", 1)]),
    (r"не тянет|тупит|провал", [("fuel_delivery", 2), ("maf_under", 1), ("vacuum_leak", 1)]),
    (r"расход|чёрный дым|черный дым|бензином пахнет", [("rich", 2)]),
    (r"не греется|печка холод|долго гре|долго прогрева", [("thermostat", 3)]),
    (r"перегр|кипит|закипа|стрелка темп", [("overheat", 3)]),
    (r"аккумулятор|разряжа|сел", [("battery", 2), ("charging", 2)]),
]


# ---------------------------------- данные ------------------------------------------
@dataclass
class Snapshot:
    ts: float
    stage: str                        # 'idle' / '2500' / 'off'
    vin: str = ""
    stored: List[str] = field(default_factory=list)
    pending: List[str] = field(default_factory=list)
    live: Dict[str, float] = field(default_factory=dict)     # ключи - PID hex: '0C'
    o2_samples: List[float] = field(default_factory=list)
    fuel_status: Optional[int] = None                        # PID 03, байт A
    symptoms: str = ""
    misfires: Dict[str, List[int]] = field(default_factory=dict)   # цилиндр -> [за цикл, среднее]
    freeze: Dict[str, float] = field(default_factory=dict)         # стоп-кадр: PID hex -> значение
    freeze_code: str = ""                                          # код, записавший стоп-кадр
    selftests: List[List[int]] = field(default_factory=list)       # режим 06: [ЭБУ, MID, TID, ед., знач, мин, макс]
    visit: str = ""                   # имя журнала текущего подключения, у старых снимков пусто
    freeze_ecu: Optional[int] = None  # адрес источника стоп-кадра по CAN

    def get(self, pid: int) -> Optional[float]:
        return self.live.get(f"{pid:02X}")

    def save(self, folder: Path) -> Path:
        folder.mkdir(parents=True, exist_ok=True)
        if self.stage not in ("idle", "2500", "off"):
            raise ValueError("режим снимка: idle, 2500 или off")
        stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(self.ts))
        path = folder / f"{stamp}_{self.stage}_{uuid4().hex[:12]}.json"
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.__dict__, ensure_ascii=False, indent=1), "utf-8")
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)
        return path

    @staticmethod
    def load(path: Path) -> "Snapshot":
        return Snapshot(**json.loads(path.read_text("utf-8")))


def freeze_text(snap: Snapshot) -> str:
    parts = []
    for pid, title in (("0C", "{:g} об/мин"), ("04", "нагрузка {:g} %"), ("05", "ОЖ {:g} °C"),
                       ("0D", "{:g} км/ч")):
        value = snap.freeze.get(pid)
        if value is not None:
            parts.append(title.format(value))
    if "06" in snap.freeze and "07" in snap.freeze:
        parts.append(f"коррекции {snap.freeze['06']:+g} / {snap.freeze['07']:+g} %")
    if snap.freeze_ecu is not None:
        parts.append(f"блок {snap.freeze_ecu:X}")
    heading = "стоп-кадр" + (f" {snap.freeze_code}" if snap.freeze_code else "")
    return heading + (": " + ", ".join(parts) if parts else "")


@dataclass
class Report:
    causes: List[Tuple[str, int, List[str]]]     # (ключ, баллы, доводы)
    facts: List[str]
    plan: List[Check]


def analyze(snap: Snapshot, other: Optional[Snapshot] = None) -> Report:
    score: Dict[str, int] = {}
    misfire_cyls: List[int] = [int(c[1:]) - 300 for c in snap.stored + snap.pending
                               if re.fullmatch(r"P03(0[1-9]|1[0-2])", c)]
    why: Dict[str, List[str]] = {}
    facts: List[str] = []

    def add(key: str, pts: int, reason: str) -> None:
        score[key] = score.get(key, 0) + pts
        why.setdefault(key, [])
        if reason not in why[key]:
            why[key].append(reason)

    for code in snap.stored + snap.pending:
        kind = "сохранён" if code in snap.stored else "ожидающий"
        for key, pts, txt in _code_causes(code):
            add(key, pts if kind == "сохранён" else max(1, pts - 1), f"код {code} ({txt}, {kind})")

    low = snap.symptoms.lower()
    for pattern, items in SYMPTOMS:
        if re.search(pattern, low):
            for key, pts in items:
                add(key, pts, f"симптом: «{snap.symptoms.strip()[:60]}»")

    rpm = snap.get(0x0C) or 0
    ect = snap.get(0x05)
    running = rpm > 400
    warm = ect is not None and ect >= 70
    closed = snap.fuel_status is not None and snap.fuel_status & 0x02

    # --- состав смеси ---
    def total(bank: int) -> Optional[float]:
        st, lt = snap.get(0x06 if bank == 1 else 0x08), snap.get(0x07 if bank == 1 else 0x09)
        return None if st is None or lt is None else round(st + lt, 1)

    t1, t2 = total(1), total(2)
    if running and warm:
        for bank, tot in ((1, t1), (2, t2)):
            if tot is None:
                continue
            facts.append(f"суммарная коррекция ряд {bank}: {tot:+.1f}% (норма примерно ±10)")
            if tot > 10:
                add("vacuum_leak", 2, f"бедно: коррекция ряд {bank} {tot:+.0f}%")
                add("fuel_delivery", 1, f"бедно: коррекция ряд {bank} {tot:+.0f}%")
                add("maf_under", 1, f"бедно: коррекция ряд {bank} {tot:+.0f}%")
            elif tot < -10:
                add("rich", 2, f"богато: коррекция ряд {bank} {tot:+.0f}%")
        if t1 is not None and t2 is not None and abs(t1 - t2) > 8:
            facts.append("ряды заметно различаются - искать причину на одном ряду "
                         "(подсос, форсунка, подсос выхлопа до датчика)")
    if other is not None and t1 is not None:
        o1 = analyze_total(other)
        if o1 is not None:
            idle, high = (t1, o1) if snap.stage == "idle" else (o1, t1)
            facts.append(f"коррекция ряд 1: ХХ {idle:+.1f}%, 2500 об/мин {high:+.1f}%")
            if idle > 10 and high < idle - 5:
                add("vacuum_leak", 3, "коррекция падает с ростом оборотов - типично для подсоса")
            elif idle > 10 and high >= idle - 2:
                add("fuel_delivery", 2, "коррекция не падает с оборотами - недолив топлива")
                add("maf_under", 2, "коррекция не падает с оборотами - ДМРВ")

    # --- датчик кислорода ---
    if running and warm and closed and len(snap.o2_samples) >= 4:
        spread = max(snap.o2_samples) - min(snap.o2_samples)
        facts.append(f"датчик кислорода Б1Д1: {min(snap.o2_samples):.2f}-{max(snap.o2_samples):.2f} В")
        if spread < 0.1 and max(snap.o2_samples) <= 1.0:
            add("o2_sensor", 3, "сигнал датчика кислорода стоит на месте")

    # --- температура ---
    runtime = snap.get(0x1F) or 0
    if ect is not None:
        facts.append(f"температура ОЖ: {ect:g} °C")
        if ect <= -39:
            add("thermostat", 2, "датчик ОЖ показывает -40: обрыв цепи датчика")
        elif ect >= 110:
            add("overheat", 3, f"ОЖ {ect:g} °C - перегрев: заглушить мотор, проверить охлаждение")
        elif running and runtime >= 600 and ect < 75:
            add("thermostat", 3, f"после {runtime / 60:.0f} мин работы только {ect:g} °C")

    # --- стоп-кадр: при каких условиях записался код ---
    if snap.freeze or snap.freeze_code:
        facts.append(freeze_text(snap))
        f_rpm, f_load, f_ect = snap.freeze.get("0C"), snap.freeze.get("04"), snap.freeze.get("05")
        lean = snap.freeze_code in ("P0171", "P0174")
        if lean and f_rpm is not None:
            if 400 < f_rpm < 1100 and not snap.freeze.get("0D") and (f_load is None or f_load < 40):
                add("vacuum_leak", 2, "код записан на холостом: бедно на ХХ - типично для подсоса")
            elif f_rpm > 400 and f_load is not None and f_load > 60:
                add("fuel_delivery", 3, "код записан под нагрузкой: проверить давление и подачу топлива")
        if f_ect is not None and f_ect < 50 and snap.freeze_code:
            facts.append(f"код записан на холодном двигателе ({f_ect:g} °C): проверять на холодную")

    # --- счётчики пропусков по цилиндрам (режим 06) ---
    if snap.misfires:
        counts = {int(c): v[0] + v[1] for c, v in snap.misfires.items()}
        total_mf = sum(counts.values())
        listing = ", ".join(f"ц{c}: {snap.misfires[str(c)][0]} (ср. {snap.misfires[str(c)][1]})"
                            for c in sorted(counts))
        facts.append(f"пропуски по цилиндрам (за цикл, среднее): {listing}")
        if total_mf > 0:
            worst = sorted(counts, key=lambda c: -counts[c])
            top = [c for c in worst if counts[c] >= 0.25 * total_mf]
            if len(top) <= 2:
                misfire_cyls = top + [c for c in misfire_cyls if c not in top]
                cyl = " и ".join(str(c) for c in top)
                add("misfire_cyl", 4, f"счётчик пропусков: почти все в цилиндре {cyl}")
            else:
                add("misfire_random", 2, "пропуски размазаны по многим цилиндрам")

    # --- самопроверки ЭБУ (режим 06): блок сам измерил и сравнил с пределами ---
    if snap.selftests:
        bad: List[str] = []
        edge: List[str] = []
        passed = not_run = 0
        for _ecu, mid, tid, unit, val, lo, hi in snap.selftests:
            verdict = obd2.test_verdict(unit, val, lo, hi)
            if verdict == "not_run":
                not_run += 1
                continue
            if verdict == "ok":
                passed += 1
                continue
            line = (f"{obd2.mid_name(mid)} / {obd2.tid_name(tid)}: {obd2.scaled(unit, val)} "
                    f"(предел {obd2.limits_text(unit, lo, hi)})")
            key = _mid_cause(mid)
            if verdict == "fail":
                bad.append(line)
                if key:
                    add(key, 4, f"самопроверка ЭБУ не прошла: {obd2.mid_name(mid)}")
            else:
                edge.append(line)
                if key:
                    add(key, 1, f"самопроверка ЭБУ на грани: {obd2.mid_name(mid)}")
        summary = f"самопроверки ЭБУ (режим 06): прошли {passed}, не прошли {len(bad)}, на грани {len(edge)}"
        if not_run:
            summary += f", ещё не выполнялись {not_run} (нужен полный ездовой цикл)"
        facts.append(summary)
        facts += ["  НЕ ПРОШЛА: " + b for b in bad[:6]]
        facts += ["  на грани: " + e for e in edge[:4]]

    # --- напряжение ---
    volts = snap.get(0x42)
    if volts is not None:
        facts.append(f"напряжение блока: {volts:.1f} В")
        if running and volts < 13.2:
            add("charging", 3, f"на работающем всего {volts:.1f} В")
        elif running and volts > 14.9:
            add("charging", 2, f"перезаряд {volts:.1f} В")
        elif not running and volts < 12.2:
            add("battery", 2, f"на заглушенном {volts:.1f} В")

    # --- ДАД на прогретом ХХ (только атмосферный бензиновый, замкнутая петля) ---
    mapk = snap.get(0x0B)
    if running and warm and closed and mapk is not None and rpm < 1100 and mapk > 50:
        facts.append(f"давление во впуске на ХХ {mapk:g} кПа (у атмосферника обычно 25-45)")
        add("vacuum_leak", 1, "высокое давление во впуске на ХХ")
    if snap.fuel_status is not None and snap.fuel_status & 0x08:
        facts.append("блок работает без датчика кислорода из-за неисправности (open loop fault)")

    causes = sorted(((k, v, why[k]) for k, v in score.items()), key=lambda x: -x[1])[:4]
    plan: List[Check] = []
    seen = set()
    for rank, (key, pts, _) in enumerate(causes):
        for chk in CAUSES[key][1]:
            if chk[1] not in seen:
                seen.add(chk[1])
                plan.append(chk + (rank,))  # type: ignore[operator]
    plan.sort(key=lambda c: (c[0] + c[4], c[4]))   # дёшево и вероятно - первым
    if misfire_cyls:                                 # назвать цилиндр прямо в плане
        name = " и ".join(str(c) for c in misfire_cyls[:2])
        plan = [(c[0], c[1].replace("этого цилиндра", f"цилиндра {name}")
                 .replace("Компрессия цилиндра", f"Компрессия (цилиндр {name} против остальных)")
                 .replace("Форсунка цилиндра", f"Форсунка цилиндра {name}"), c[2], c[3], c[4])
                for c in plan]
    return Report(causes, facts, [c[:4] for c in plan][:7])


def analyze_total(snap: Snapshot) -> Optional[float]:
    st, lt = snap.get(0x06), snap.get(0x07)
    return None if st is None or lt is None else round(st + lt, 1)


def render(snap: Snapshot, rep: Report, before: Optional[Snapshot] = None) -> str:
    out = [f"Снимок ({snap.stage}), VIN {snap.vin or '?'}",
           "Коды: " + (", ".join(snap.stored) or "сохранённых нет") +
           ("; ожидающие: " + ", ".join(snap.pending) if snap.pending else "")]
    for code in sorted(set(snap.stored + snap.pending)):
        out.append(f"  {dtc_text.with_text(code)}")
    if before is not None:
        gone = sorted(set(before.stored + before.pending) - set(snap.stored + snap.pending))
        new = sorted(set(snap.stored + snap.pending) - set(before.stored + before.pending))
        out.append("ПОСЛЕ РЕМОНТА: ушли коды " + (", ".join(gone) or "-") +
                   "; новые " + (", ".join(new) or "-"))
        b, a = analyze_total(before), analyze_total(snap)
        if a is not None and b is not None:
            out.append(f"коррекция ряд 1: было {b:+.1f}%, стало {a:+.1f}%")
    out += ["Факты: " + f for f in rep.facts]
    if not rep.causes:
        out.append("Явных причин по общим данным не видно. Нужны коды блоков марки, "
                   "снимок на 2500 об/мин или подробнее симптомы.")
        return "\n".join(out)
    out.append("ВЕРОЯТНЫЕ ПРИЧИНЫ:")
    for i, (key, pts, reasons) in enumerate(rep.causes, 1):
        out.append(f"  {i}. {CAUSES[key][0]} (баллы {pts}): " + "; ".join(reasons[:4]))
    out.append("ПЛАН ПРОВЕРОК (от быстрого и дешёвого):")
    for i, (cost, what, good, bad) in enumerate(rep.plan, 1):
        price = {1: "быстро", 2: "с прибором", 3: "долго/дорого"}[cost]
        out.append(f"  {i}. [{price}] {what}. Норма: {good}. Если нет: {bad}.")
    return "\n".join(out)
