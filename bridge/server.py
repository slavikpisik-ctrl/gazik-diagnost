"""MCP-сервер "gazik": инструменты, которыми Claude работает с машиной.

Запуск:  python -m bridge.server      (stdio; так его запускает Claude)

Инструменты делятся на две группы:
  * чтение  - ничего не меняют в машине;
  * опасные - меняют состояние блока (clear_dtcs, uds_change). У них стоит
    отметка, по которой Claude каждый раз спрашивает человека.
Прошивка и запись памяти запрещены совсем (см. safety.py).
"""
from __future__ import annotations

import json
import os
import sys
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote_from_bytes
from typing import Dict, List, Optional, Tuple

from mcp.server.mcpserver import MCPServer
from mcp.types import Icon, ToolAnnotations

from . import diesel as diesel_mod, ve as ve_mod, fastpoll, __version__, obd2
from . import procedures as procs
from . import dtc_text, history, tp20
from .tp20 import Tp20Transport
from .brands import BrandError, BrandTable, Module, available_brands
from .capture import capture_name, decode_frames, load_capture, render
from .jobs import BLOCKING_MAX, BUSY, Job, locked, mmss
from .procedures import ProcedureError
from .safety import Risk, classify
from .session import CaptureJob, Session, ToolError
from .transports.base import NoResponse, Transport, TransportError
from .uds import (IDENT_DIDS, decode_dtcs_19_02, decode_text, dtc2_to_sae, describe_request, hexs,
                  parse_hex, parse_response)

INSTRUCTIONS = (
    "ЦЕЛЬ: точная диагностика и в итоге - самая вероятная причина и кратчайший план "
    "устранения (что проверить первым, чем, что значит результат). Отвечай по-русски коротко. "
    "Мост к автомобилю через диагностический адаптер (ELM327, J2534) или эмулятор. "
    "Порядок: adapters -> connect -> obd_scan / scan_modules / read_dtcs / uds_read. "
    "Сервисные функции выполняются процедурами (procedure_list / procedure_check / "
    "procedure_run); новая процедура появляется из записи чужого сканера "
    "(capture_start -> capture_stop -> procedure_draft). "
    "Опасные инструменты (procedure_run, clear_dtcs, uds_change) меняют состояние "
    "машины: вызывать только когда человек прямо попросил и понимает, что произойдёт. "
    "Байты команд никогда не придумывать. Блоки в расширенной сессии мост "
    "удерживает сам, пока их не вернут в обычную сессию (10 01). "
    "Поведение во времени (коррекции на ХХ и 2500, просадки) - live_record: "
    "запись в CSV и мин/среднее/макс. Тесты по шагам мастера с выводом и планом: mixture_test "
    "(смесь), battery_test (АКБ и зарядка), o2_test (лямбды и катализатор), warmup_test "
    "(прогрев и термостат). "
    "Вызов дольше ~60 с Claude Desktop обрывает, поэтому долгое идёт фоном (warmup_test, "
    "live_record дольше 50 с): ход и итог - job_status(wait_seconds=45). "
    "VW/Skoda/Audi/Seat примерно 2004-2012 (по UDS отвечают только двигатель и коробка): "
    "connect(..., protocol='tp20') через J2534, блоки - адресом VAG ('01', '03', '17'). "
    "Человек может работать и сам: ярлык «Газик Диагност» на рабочем столе - окно с кнопками; "
    "адаптер за раз держит кто-то один (окно или ты)."
)

_MARK = (Path(__file__).resolve().parents[1] / "docs" / "icon.svg").read_bytes()
server = MCPServer("gazik", title="Газик Диагност", instructions=INSTRUCTIONS, version=__version__,
                   icons=[Icon(src="data:image/svg+xml," + quote_from_bytes(_MARK), mimeType="image/svg+xml")])
session = Session()

READ = ToolAnnotations(read_only_hint=True)
LOCAL_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)
DANGER = ToolAnnotations(read_only_hint=False, destructive_hint=True)
ASK_HUMAN = {"anthropic/requiresUserInteraction": True}


def _safe(fn=None, *, lock: bool = True):
    """Любую ожидаемую ошибку превращаем в понятный текст для агента.
    lock=False - инструмент не трогает адаптер и может ждать, не мешая фоновому замеру."""
    import functools

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs) -> str:
            got = False
            try:
                if not lock:
                    return fn(*args, **kwargs)
                got = session.io.acquire(timeout=IO_WAIT)     # один разговор с адаптером за раз
                if not got:
                    return "ЗАНЯТО: " + _busy_text()
                return fn(*args, **kwargs)
            except (ToolError, BrandError, ProcedureError) as exc:
                return f"ОШИБКА: {exc}"
            except NoResponse as exc:
                return f"НЕТ ОТВЕТА: {exc}"
            except TransportError as exc:
                return f"ОШИБКА СВЯЗИ: {exc}"
            except ValueError as exc:
                return f"ОШИБКА В ЗАПРОСЕ: {exc}"
            finally:
                if got:
                    session.io.release()
        @functools.wraps(fn)
        def observed(*args, **kwargs):
            activity = session.activity
            operation = activity.start(fn.__name__)
            try:
                result = wrapper(*args, **kwargs)
            except Exception:
                activity.end(fn.__name__, operation, "ОШИБКА: вызов прерван")
                raise
            activity.end(fn.__name__, operation, result)
            return result
        return observed
    return deco(fn) if fn is not None else deco


# Сколько инструмент ждёт адаптер, если его держит фоновая работа (процедура, запись).
# Дольше нельзя: приложение Claude обрывает вызов через ~60 с, а мост после обрыва перезапускают.
IO_WAIT = 25.0


def _busy_text() -> str:
    job = session.job
    if job is not None and getattr(job, "active", False) and not job.finished.is_set():
        what = getattr(job, "title", "") or "фоновая работа"
        return (f"адаптер занят: {what}. Ход - job_status(), остановить - job_status(stop=True); "
                "или подожди и повтори.")
    return "адаптер занят другим запросом. Подожди минуту и повтори."


def _volts(transport: Transport) -> str:
    v = transport.voltage()
    if v is None:
        return "напряжение бортсети: адаптер не сообщает"
    warn = "  <- НИЗКОЕ, подключи зарядное" if v < 11.8 else ""
    return f"напряжение бортсети: {v:.1f} В{warn}"


def _tp20(t: Transport) -> bool:
    return getattr(t, "kind", "") == "tp20"


def _kline(t: Transport) -> bool:
    return getattr(t, "kind", "") == "kline"


KWP_READ_DTCS = b"\x18\x02\xFF\x00"
KWP_READ_DTCS_ALL = b"\x18\x02\xFF\xFF"     # так спрашивают BMW и часть других: группа FFFF
KWP_CLEAR_DTCS = b"\x14\xFF\x00"


def _kwp_codes(resp: bytes) -> List[str]:
    """58 n [hi lo статус]... -> коды SAE с расшифровкой (KWP2000 на K-line, не VAG)."""
    out = []
    body = resp[2:]
    for i in range(0, len(body) - 2, 3):
        if body[i:i + 2] in (b"\x00\x00", b"\xFF\xFF"):
            continue
        code = dtc2_to_sae(body[i], body[i + 1])
        out.append(f"{dtc_text.with_text(code)} (статус 0x{body[i + 2]:02X})")
    return out


def _target(t: Transport, m: Module) -> Tuple[int, int]:
    """Куда слать запрос: пара CAN-адресов, а в режиме TP2.0 - адрес VAG (01, 03, 17...)."""
    if _tp20(t):
        if not m.addr:
            raise ToolError(f"{m.name}: у блока нет адреса VAG, в режиме TP2.0 его не позвать")
        return int(m.addr, 16), 0
    return m.tx, m.rx


def _name(t: Transport, m: Module) -> str:
    if _tp20(t):
        return f"[{m.addr}] {m.name}"
    return m.label_as((m.tx, m.rx) in getattr(session, "kwp_seen", set()))


def _resolve(brand: str, module: str) -> Tuple[BrandTable, Module]:
    table = session.table(brand)
    return table, table.find(module)


# =============================== подключение ====================================
@server.tool(annotations=READ)
@_safe
def adapters() -> str:
    """Показать адаптеры на этом компьютере: COM-порты (ELM327), ELM327 по Bluetooth LE (поиск ~4 с),
    устройства J2534, эмулятор."""
    from concurrent.futures import ThreadPoolExecutor
    from . import extras, hw_hints
    from .transports import ble, elm327, j2534

    devices = j2534.list_devices()
    with ThreadPoolExecutor(max_workers=2) as pool:      # поиски независимы: ждём самый долгий, а не сумму
        near_job = pool.submit(ble.list_devices) if ble.available() else None
        survey_job = pool.submit(hw_hints.windows_survey, session.home,
                                 j2534_ready=any(d["usable"] for d in devices))
        near = near_job.result() if near_job else []
        survey = survey_job.result()

    lines = ["ELM327 (COM-порты):"]
    ports = elm327.list_serial_ports()
    lines += [f"  {p['port']} - {p['description']}" for p in ports] or ["  не найдено"]
    lines.append("ELM327 по Bluetooth LE (без COM-порта):")
    if near_job is None:
        lines.append("  не видно: нет пакета bleak - " + (extras.describe("bleak") or
                                                          "запусти SETUP заново (нужен интернет)"))
    elif ble.LAST_ERROR:
        lines.append(f"  {ble.LAST_ERROR}")
    else:
        lines += [f"  {d['name'] or 'без имени'} - port='ble:{d['address']}'" for d in near if d["elm"]] or \
            [f"  {ble.strangers(near)}"]
    if survey is not None:
        lines.append("ELM327 в Windows (сейчас и раньше):")
        if survey.answered:
            lines += [f"  {x}" for x in survey.elm] or ["  следов нет: ни USB-переходника, ни сопряжённого Bluetooth "
                                                        "(Bluetooth LE без сопряжения следов не оставляет)"]
        else:
            lines.append("  Windows не успела ответить - вызови adapters() ещё раз")
    lines.append("J2534:")
    for d in devices:
        fit = ("подходит" + (f" (через {d['dll_bits']}-битного помощника)" if d.get("helper") else "")
               if d["usable"] else
               f"НЕ подходит: драйвер {d['dll_bits']} бит, Python {j2534.python_bits()} бит - "
               + (extras_note() or "запусти SETUP.bat"))
        lines.append(f"  '{d['name']}' ({d['vendor']}) - {fit}; драйвер {d['dll']}")
    if not devices:
        lines.append("  не найдено (нет драйвера или это не Windows)")
    if survey is not None and survey.hints:
        lines.append("Что поправить:")
        lines += [f"  {h}" for h in survey.hints]
    if survey is not None and survey.answered:
        lines.append("USB (что видит Windows, без встроенного железа ноутбука):")
        lines += [f"  {u}" for u in survey.usb] or ["  ничего - адаптер не дошёл до Windows (кабель, разъём USB, питание "
                                             "адаптера от OBD)"]
    if survey is not None and survey.answered and any("scanmatik" in (d.get("vendor", "") + d.get("name", "")).lower() for d in devices):
        lines.append("Сканматик в Windows:")
        lines += [f"  {x}" for x in survey.scanmatik] or ["  ни устройства, ни USB-драйвера Сканматика Windows не знает"]
    lines.append("Эмулятор (без машины): connect(adapter='sim') - выдуманная машина; "
                 "connect(adapter='sim', port='vw') - VW (или 'audi'); port='kia' - Kia; "
                 "port='leak' / 'pump' / 'lambda' / 'thermostat' / 'charging' / 'misfire' / 'catalyst' - типовые поломки; "
                 "port='vw-old' - VW ~2008 на TP2.0.")
    lines.append("Старые VW/Skoda/Audi (~2004-2012): connect(adapter='j2534', protocol='tp20').")
    lines.append("Ethernet (DoIP, машины ~2019+, кабель ENET/DoIP): connect(adapter='doip') - найдёт машину в "
                 "сети сам; эмулятор шлюза - connect('doip', 'sim').")
    lines.append("Словари марок: " + (", ".join(available_brands(session.home)) or "нет"))
    return "\n".join(lines)


def _auto_transport(bitrate: int, proto: str) -> Transport:
    """Найти адаптер самому: сначала J2534 (умеет больше), потом ELM327 на COM-портах.
    Ошибка объясняет одной фразой, какого звена не хватает."""
    from .transports import elm327, j2534
    notes: List[str] = []
    for d in j2534.list_devices():
        if not d["usable"]:
            notes.append(f"J2534 {d['name']}: драйвер {d['dll_bits']} бит, а мост 64 бит" +
                         (f" - {extras_note()}" if extras_note() else ""))
            continue
        base = j2534.J2534Transport(device_name=d["name"], bitrate=bitrate)
        t: Transport = Tp20Transport(j2534.J2534RawCan(base)) if proto == "tp20" else base
        try:
            t.open()
            return t
        except TransportError as exc:
            notes.append(f"J2534 {d['name']}: {exc}")
    if proto == "tp20":
        raise ToolError("для старых VAG (TP2.0) нужен J2534, а он не найден или не открылся. "
                        + "; ".join(notes))
    ports = elm327.list_serial_ports()
    # USB-переходники и Bluetooth-порты - вперёд, прочее (модемы и т.п.) - в конец
    ports.sort(key=lambda p: 0 if any(k in p["description"].lower() for k in
                                       ("usb", "ch340", "ftdi", "cp210", "bluetooth", "elm", "obd")) else 1)
    for p in ports:
        t = elm327.Elm327Transport(p["port"])
        try:
            t.open()
            return t
        except TransportError as exc:
            if t.version:                      # адаптер ответил, молчит машина
                raise ToolError(f"ELM327 на {p['port']} ({t.version}) отвечает, но машина молчит: "
                                f"{exc}. Включи зажигание и проверь, что адаптер плотно в разъёме OBD.")
            notes.append(f"{p['port']}: не ELM327 или занят ({exc})")
    from .transports import ble
    near: List[dict] = []
    if ble.available():
        near = ble.list_devices()
        for d in [d for d in near if d["elm"]][:2]:
            t = elm327.Elm327Transport(f"ble:{d['address']}", baudrate=38400, serial_factory=ble.ble_factory)
            try:
                t.open()
                if d["name"]:
                    t.port = f"ble:{d['address']} ({d['name']})"
                return t
            except TransportError as exc:
                if t.version:
                    raise ToolError(f"ELM327 по Bluetooth LE ({d['name']}, {t.version}) отвечает, но машина молчит: "
                                    f"{exc}. Включи зажигание и проверь, что адаптер плотно в разъёме OBD.")
                notes.append(f"BLE {d['name'] or d['address']}: {exc}")
    if not notes:
        from .hw_hints import windows_hints
        hints = windows_hints(home=session.home)
        raise ToolError("Адаптер не найден: к ноутбуку не подключено ни одного. " +
                        (" ".join(hints) + " " if hints else "") +
                        "ELM327 USB - воткни в USB; "
                        "ELM327 Bluetooth - сначала привяжи его в «Параметры - Bluetooth» (PIN обычно 1234); "
                        "если COM-порта так и нет - это Bluetooth LE: отвяжи от телефона, мост найдёт его сам"
                        + ("" if ble.available() else " (нужен пакет bleak - запусти SETUP заново)") + ", "
                        "Сканматик/Openport - поставь драйвер J2534 и воткни в USB.")
    from .hw_hints import windows_survey
    survey = windows_survey(session.home, j2534_ready=any(n.startswith("J2534 ") for n in notes))
    raise ToolError(_unplugged_hint(notes, survey) + _elm_hint(ports, near, survey) +
                    "Адаптер не найден. Проверено: " + "; ".join(notes))


def _elm_hint(ports: List[dict], near: List[dict], survey) -> str:
    """Драйвер Сканматика стоит всегда, поэтому про ELM327 говорим отдельно: мастер мог подключить его."""
    from .transports import ble
    if ports:
        return ""                                        # порты уже опрошены, причина - в «Проверено»
    text = "ELM327: COM-портов нет"
    if survey is not None and survey.elm:
        text += "; Windows помнит: " + "; ".join(survey.elm[:3])
        text += "".join(f". {h.rstrip('.')}" for h in survey.hints if "ереходник" in h)
    if ble.available():
        text += f"; Bluetooth LE: {ble.LAST_ERROR or ble.strangers(near)}"
    return text + ". "


def _unplugged_hint(notes: List[str], survey=None) -> str:
    """J2534 есть в Windows, но открыть нечего: адаптер не дошёл до USB. Сказать, что проверить руками."""
    j = [n for n in notes if n.startswith("J2534 ")]
    if not j or not any("не подключён к компьютеру" in n for n in j):
        return ""
    if survey is None or not survey.answered:
        seen = ""
    elif survey.usb:
        seen = f" (на USB вижу только: {'; '.join(survey.usb)})"
    else:
        seen = " (на USB у ноута сейчас ничего внешнего)"
    return ("ДРАЙВЕР ЕСТЬ, АДАПТЕРА НЕТ: Windows не видит J2534-адаптер по USB" + seen + ". Проверь: адаптер "
            "в разъёме OBD машины и горит индикатор (питание от машины - если не горит, предохранитель "
            "прикуривателя/OBD, 16-й пин), USB-кабель прямо в ноут без хаба, другой порт или кабель "
            "(бывают только для зарядки). ")


@server.tool(annotations=READ)
@_safe
def connect(adapter: str = "auto", port: str = "", bitrate: int = 500000, protocol: str = "",
            auto_check: str = "auto") -> str:
    """Подключиться к адаптеру.

    adapter: 'auto' (по умолчанию: мост сам ищет J2534, потом ELM327 на USB/Bluetooth, потом
             Bluetooth LE), 'elm327', 'ble' (ELM327 по Bluetooth LE), 'j2534', 'doip' (Ethernet,
             машины примерно с 2019: кабель ENET/DoIP с линией активации на пине 8; port - IP шлюза
             или пусто - найти в сети, 'sim' - эмулятор шлюза) или 'sim' (эмулятор).
    port: для elm327 - COM-порт (например COM5) или 'ble' / 'ble:ScanX' / 'ble:AA:BB:CC:DD:EE:FF' -
          Bluetooth LE без COM-порта (Rokodil ScanX, Vgate iCar Pro BLE и др.; адреса - в adapters);
          для j2534 - часть имени устройства
          (можно пусто, если адаптер один); для sim - 'demo', 'vw', 'audi', 'kia',
          'vw-old' (VW ~2008 на TP2.0) или неисправность 'leak', 'pump', 'lambda', 'thermostat', 'charging', 'misfire', 'catalyst'.
    bitrate: скорость CAN, обычно 500000.
    auto_check: 'auto' - на настоящем адаптере (не эмулятор) мост сразу сам начинает полную проверку
          фоном (опознание, коды всех блоков, разбор): итог - job_status(wait_seconds=45), а
          full_check(symptoms) подхватит её; 'no' - не начинать; 'yes' - начать и на эмуляторе.
    protocol: пусто - обычный режим (OBD-II и UDS); 'tp20' - старые VW/Skoda/Audi/Seat
          примерно 2004-2012 (VW TP2.0 + KWP2000), нужен J2534. В этом режиме
          блоки зовутся адресом VAG (01 двигатель, 03 ABS, 17 приборка), общий OBD-II недоступен.
          'kline' / 'kline-5baud' / 'iso9141' - K-line (нужен J2534); 'kline:8' - K-line на пине 8
          (у Hyundai/Kia и др. бывают K-линии на пинах 3, 8, 9, 11, 12, 13 - только по распиновке машины).
          'j1850vpw' (GM, Chrysler ~1996-2007, пин 2) / 'j1850pwm' (Ford ~1996-2004, пины 2 и 10) -
          старые американцы, нужен J2534 с J1850; эмулятор - adapter='sim'.
    """
    kind = adapter.strip().lower()
    proto = protocol.strip().lower().replace(".", "").replace(" ", "")
    pin = 7
    if ":" in proto:                         # 'kline:8' - K-line на другом пине разъёма (J2534-2)
        proto, _, pin_s = proto.partition(":")
        try:
            pin = int(pin_s)
        except ValueError:
            raise ToolError("пин K-line - число, например protocol='kline:8'") from None
    kline = {"kline": "fast", "kline-fast": "fast", "kline-5baud": "5baud", "iso9141": "iso9141"}
    j1850 = {"j1850vpw": "vpw", "vpw": "vpw", "j1850pwm": "pwm", "pwm": "pwm"}
    if proto in j1850:
        from .transports.j2534 import J2534J1850, J2534Transport
        if kind == "sim":
            from .transports.sim import SimJ1850Api
            transport_j: Transport = J2534J1850(J2534Transport(api=SimJ1850Api(j1850[proto]),
                                                               label="ЭМУЛЯТОР J1850"), j1850[proto])
        elif kind in ("j2534", "auto"):
            transport_j = J2534J1850(J2534Transport(device_name=port if kind == "j2534" else ""), j1850[proto])
        else:
            raise ToolError("J1850 через этот мост - только адаптер J2534 (Сканматик, Openport, Mongoose)")
        session.attach(transport_j)
        return (f"Подключено: {transport_j.describe()}\n{_volts(transport_j)}\n"
                "J1850: общий OBD (obd_scan, diagnose, obd_live) работает; блок - адресом J1850, "
                "например uds_read('', '10:10', '22 11 0C') - мотор (GM/Ford: 10). Сырой шины нет.")
    if proto not in ("", "uds", "tp20") and proto not in kline:
        raise ToolError("protocol: пусто (CAN), 'tp20' (старые VAG), 'kline' / 'kline-5baud' / 'iso9141' (K-line), "
                        "с другим пином - 'kline:8'; 'j1850vpw' / 'j1850pwm' (старые американцы)")
    if pin != 7 and proto not in kline:
        raise ToolError("пин указывается только для K-line: protocol='kline:8'")
    if kind == "doip":
        from .transports.doip import DoipTransport, discover
        spec = port.strip()
        if spec.lower().startswith("sim"):
            from .transports.sim_doip import SimDoipGateway
            gw = SimDoipGateway()
            transport_d = DoipTransport("127.0.0.1", gw.port,
                                        discover_fn=lambda: discover(0.5, ("127.0.0.1",), gw.port))
            transport_d.on_close.append(gw.close)
            transport_d.gateway = gw                       # type: ignore[attr-defined]
        else:
            host, _, port_s = spec.partition(":")
            transport_d = DoipTransport(host, int(port_s) if port_s else 13400)
        session.attach(transport_d)
        return (f"Подключено: {transport_d.describe()}\n"
                "DoIP: общий OBD (obd_scan, diagnose) и UDS работают как на CAN; блок - парой логических "
                "адресов 'TA:SA', например uds_read('', '0010:0010', ...), или из словаря марки, если там "
                "адреса DoIP. Блоки без словаря - find_modules() (ищет за шлюзом). Сырой шины нет.")
    if proto in kline:
        from .transports.j2534 import J2534KLine, J2534Transport
        if kind == "sim" or port.strip().lower() == "lada-kline":
            from .transports.sim import SimKLineApi, lada_kline_bus
            transport_k: Transport = J2534KLine(J2534Transport(api=SimKLineApi(lada_kline_bus()),
                                                               label="ЭМУЛЯТОР K-line"), kline[proto],
                                                pin=pin)
        elif kind in ("j2534", "auto"):
            transport_k = J2534KLine(J2534Transport(device_name=port if kind == "j2534" else ""),
                                     kline[proto], pin=pin)
        else:
            raise ToolError("K-line через этот мост - только адаптер J2534 (Сканматик, Openport); "
                            "через ELM327 на K-line доступен общий OBD: connect('elm327') без protocol")
        session.attach(transport_k)
        return (f"Подключено: {transport_k.describe()}\n{_volts(transport_k)}\n"
                "K-line: общий OBD (obd_scan, diagnose) работает; блок - адресом KWP, например "
                "read_dtcs('lada', '10:F1').")
    if kind == "auto":
        transport: Transport = _auto_transport(bitrate, proto)
    elif kind == "sim":
        from .transports.sim import SimRawCan, SimTransport, old_vw_bus
        if proto == "tp20" or port.strip().lower() in ("vw-old", "old-vw", "vw2008"):
            transport: Transport = Tp20Transport(SimRawCan(old_vw_bus()))
        else:
            transport = SimTransport(profile=port or "demo")
    elif kind in ("elm327", "ble"):
        if proto == "tp20":
            raise ToolError("ELM327 не держит канал TP2.0: для старых VAG подключи J2534 "
                            "(Сканматик, Openport) с protocol='tp20'")
        from .transports import ble
        from .transports.elm327 import Elm327Transport, list_serial_ports
        if kind == "ble" and not ble.is_ble_port(port):
            port = f"ble:{port}" if port else "ble"
        if ble.is_ble_port(port):
            if not ble.available():
                raise ToolError("ELM327 по Bluetooth LE: не установлен пакет bleak - запусти SETUP заново (нужен интернет)")
            transport = Elm327Transport(port, baudrate=38400, serial_factory=ble.ble_factory)
        elif not port:
            ports = list_serial_ports()
            if len(ports) != 1:
                raise ToolError("укажи COM-порт ELM327 (список: инструмент adapters)")
            port = ports[0]["port"]
            transport = Elm327Transport(port)
        else:
            transport = Elm327Transport(port)
    elif kind == "j2534":
        from .transports.j2534 import J2534RawCan, J2534Transport
        base = J2534Transport(device_name=port, bitrate=bitrate)
        transport = Tp20Transport(J2534RawCan(base)) if proto == "tp20" else base
    else:
        raise ToolError("adapter должен быть 'auto', 'elm327', 'ble', 'j2534', 'doip' или 'sim'")
    session.attach(transport, already_open=kind == "auto")
    extra = ""
    if _tp20(transport):
        extra = ("\nРежим старых VAG: scan_modules / read_dtcs / uds_read / clear_dtcs "
                 "с брендом 'vag', блок - адресом (01, 03, 17...). Общий OBD-II тут не работает.")
    want = auto_check.strip().lower()
    if want == "yes" or (want == "auto" and kind != "sim" and not proto):
        job = session.job
        if job is None or not job.active:
            job = FullCheckJob("", "")
            session.job = job
            job.start()
            extra += ("\nПолная проверка пошла сама, фоном (опознание, коды всех блоков, разбор). "
                      "Итог - job_status(wait_seconds=45); жалобу - потом в diagnose/next_step.")
    return f"Подключено: {transport.describe()}\n{_volts(transport)}{extra}"


@server.tool(annotations=READ)
@_safe
def disconnect() -> str:
    """Отключиться от адаптера. Если человек согласился делиться опытом - обезличенный пакет
    того, чему мост научился, уходит в общую базу (фоном, не задерживает)."""
    session.detach()
    from . import share
    home = session.home
    if share.consent(home):
        import threading
        threading.Thread(target=lambda: share.send(home, share.bundle(home)),
                         daemon=True).start()
        return "Отключено. Опыт этой работы (обезличенно) уходит в общую базу."
    return "Отключено."


@server.tool(annotations=READ)
@_safe
def status() -> str:
    """Состояние моста: версия, что подключено, напряжение, идёт ли запись шины."""
    return f"Мост Газик Диагност {__version__}, запущен {STARTED} {_launch_mode()}.\n" + _status_body()


def _status_body() -> str:
    if session.transport is None:
        from .transports import elm327, j2534
        seen = [f"J2534 {d['name']}" for d in j2534.list_devices() if d["usable"]]
        seen += [f"{p['port']} ({p['description'] or 'COM-порт'})" for p in elm327.list_serial_ports()]
        if not seen:
            from .hw_hints import windows_hints
            hints = windows_hints(home=session.home)
            from . import extras
            ble_note = extras.describe("bleak")
            return ("Адаптер не подключён и не виден: ни J2534, ни COM-портов. " +
                    (" ".join(hints) + " " if hints else "") +
                    "Воткни ELM327 в USB (или привяжи Bluetooth-адаптер в Windows); Bluetooth LE "
                    "(Rokodil ScanX и т.п.) ищет adapters()" +
                    (f" - модуль для него {ble_note}" if ble_note else "") + "; затем connect().")
        return "Адаптер не подключён. Вижу: " + ", ".join(seen) + ". Подключиться: connect() - сам выберет."
    lines = [f"Подключено: {session.transport.describe()}"]
    if session.capture is not None and session.capture.active:
        job = session.capture
        lines.append(f"ИДЁТ ЗАПИСЬ ШИНЫ: {job.path.name}, кадров {job.writer.count}, "
                     f"прошло {time.time() - job.started:.0f} из {job.seconds:.0f} с")
    else:
        lines.append(_volts(session.transport))
    lines += session.keepalive.describe()
    if getattr(session.transport, "recovered", 0):
        lines.append(f"Блок бросал канал TP2.0, связь восстановлена: {session.transport.recovered} раз.")
    if session.journal_path is not None:
        lines.append(f"Журнал обмена: logs/sessions/{session.journal_path.name}")
    return "\n".join(lines)


# ================================ общий OBD-II ===================================
def _obd(transport: Transport, payload: bytes, timeout: float = 1.0) -> List[Tuple[int, bytes]]:
    try:
        return transport.request_functional(obd2.FUNCTIONAL_ID, payload, timeout)
    except NoResponse:
        return []


@server.tool(annotations=READ)
@_safe
def obd_scan() -> str:
    """Стандартный OBD-II для любой марки. VIN, лампа, коды и блоки без полного ответа."""
    return _obd_scan(session.need())[0]


@dataclass
class _ObdBasics:
    visit: Optional[Path]
    vin: Optional[str]
    codes: Dict[int, List[str]]


def _obd_scan_pid_pages(t: Transport, first: List[Tuple[int, bytes]]) -> Dict[int, Dict[int, set[int]]]:
    pages: Dict[int, Dict[int, set[int]]] = {}
    replies = first
    for base in (0x00, 0x20, 0x40, 0x60):
        continues = False
        for cid, payload in replies:
            if len(payload) < 6 or not payload.startswith(bytes([0x41, base])):
                continue
            supported = set(obd2.supported_pids(base, payload[2:6]))
            pages.setdefault(cid, {}).setdefault(base, set()).update(supported)
            continues |= base + 0x20 in supported
        if not continues or base == 0x60:
            break
        replies = _obd(t, bytes([0x01, base + 0x20]))
    return pages


def _obd_pid_possible(pid: int, pages: Dict[int, set[int]]) -> bool:
    """При неизвестной странице оставляем запрос, если блок объявил продолжение."""
    base = (pid - 1) & ~0x1F
    if base in pages:
        return pid in pages[base]
    for previous in range(base - 0x20, -1, -0x20):
        if previous in pages:
            return previous + 0x20 in pages[previous]
    return True


def _obd_scan(t: Transport) -> Tuple[str, Optional[_ObdBasics]]:
    first = [(cid, p) for cid, p in _obd(t, b"\x01\x00", 1.5) if len(p) >= 6 and p.startswith(b"\x41\x00")]
    if not first:
        return ("На общий OBD-II никто не ответил. Проверь зажигание. "
                "(Электромобили и машины до ~2001 г. могут не отвечать вовсе.)"), None
    ecus = sorted({cid for cid, _ in first})
    lines: List[str] = []
    vin = session.vin if t is session.transport else None
    if not vin:
        vin = obd2.decode_vin([p for _, p in _obd(t, b"\x09\x02", 2.0)], t.is_can)
    brand, folder = obd2.brand_from_vin(vin)
    has_dict = folder in available_brands(session.home)
    hint = f"словарь марки: {folder}" if has_dict else "словаря этой марки пока нет"
    lines.append(f"VIN: {vin or 'не отдаёт'} - {brand} ({hint})")
    if vin:
        from . import experience, vininfo
        session.vin = vin
        info = vininfo.text(session.home, folder, vin)
        if info:
            lines.append(f"По VIN: {info}.")
        known = experience.known_text(experience.seen(session.home, vin, adapter=t.describe(), brand=folder))
        if known:
            lines.append(known)
        best = (vininfo.lookup(session.home, folder, vin) or [{}])[0]
        eng = best.get("engine", "")
        if best.get("fuel") == "diesel":
            session.write_journal({"t": time.time(), "kind": "fuel", "type": "diesel", "how": "по VIN"})
        if eng and has_dict:
            sore = experience.brand_notes(session.home, folder, eng, 3)
            if sore:
                lines.append(f"Известное про {eng}:")
                lines += [f"  - {experience.note_text(n)}" for n in sore]
        notes = experience.brand_notes(session.home, folder, limit=10000) if has_dict else []
        if notes:
            web = sum(1 for n in notes if n.get("source"))
            lines.append(f"Выводы по марке: {len(notes) - web} с машин, {web} из открытых источников "
                         f"(garage(brand='{folder}', about='мотор или модель')).")
    if t.is_can:
        lines.append("Блоки, отвечающие на OBD: " + ", ".join(f"{e:03X}" for e in ecus))
    observed_ecus = set(ecus)
    readiness: Dict[int, Tuple[int, List[str]]] = {}
    for cid, payload in _obd(t, b"\x01\x01"):
        if not payload.startswith(b"\x41\x01"):
            continue
        st = obd2.decode_monitor_status(payload[2:])
        if st and st.get("diesel"):
            session.write_journal({"t": time.time(), "kind": "fuel", "type": "diesel", "how": "OBD 01 01"})
        if st:
            observed_ecus.add(cid)
            who = f"блок {cid:03X}: " if len(ecus) > 1 else ""
            lines.append(f"{who}лампа неисправности {'ГОРИТ' if st['mil'] else 'не горит'}, "
                         f"кодов по счётчику: {st['dtc_count']}")
            nr = len(st.get("not_ready_common", [])) + int(st.get("not_ready_other", 0))
            readiness[cid] = (nr, list(st.get("not_ready_common", [])))
    all_codes: List[str] = []
    complete_codes: Dict[int, List[str]] = {}
    for mode, title in ((0x03, "Сохранённые"), (0x07, "Ожидающие"), (0x0A, "Постоянные")):
        replies = _obd(t, bytes([mode]))
        matching = [(cid, p) for cid, p in replies if p[:1] == bytes([mode + 0x40])]
        observed_ecus.update(cid for cid, _ in matching)
        codes = list(dict.fromkeys(code for _, payload in matching
                                   for code in obd2.decode_dtc_payload(payload, t.is_can)))
        positive = {cid for cid, payload in matching
                    if not t.is_can or len(payload) >= 2 and len(payload) >= 2 + 2 * payload[1]}
        if mode in (0x03, 0x07):
            all_codes += codes
            if positive.issuperset(ecus):
                complete_codes[mode] = codes
        if codes:
            lines.append(f"{title} коды ({len(codes)}):")
            lines += [f"  {dtc_text.with_text(c)}" for c in sorted(codes)]
        elif positive:
            lines.append(f"{title} коды: нет в полученных ответах")
        else:
            status = "блоки не дали полного положительного ответа" if replies else "ответов не было"
            lines.append(f"{title} коды: {status}")
        missing = sorted(set(ecus) - positive)
        if t.is_can and missing and (positive or codes):
            lines.append("  Без полного ответа: " + ", ".join(f"{cid:X}" for cid in missing))
    all_codes = sorted(set(all_codes))
    pages = _obd_scan_pid_pages(t, first)
    observed_ecus.update(pages)

    def _per(pid: int) -> Dict[int, float]:
        if t.is_can and not any(_obd_pid_possible(pid, pages.get(cid, {})) for cid in observed_ecus):
            return {}
        res: Dict[int, float] = {}
        for cid, d in _pid_per_ecu(t, pid, 1.0):
            got = obd2.decode_pid(pid, d)
            if got:
                res[cid] = got[1]
        return res
    dist, warm, mins = _per(0x31), _per(0x30), _per(0x4E)
    cleared = []
    for cid in sorted(set(dist) | set(mins), key=lambda c: (c != 0x7E8, c)):
        parts = []
        if cid in dist:
            parts.append(f"{dist[cid]:,.0f} км назад".replace(",", " "))
        if cid in mins:
            parts.append(f"{mins[cid] / 60:.0f} ч работы назад" if mins[cid] < 65535 else "давно")
        if cid in warm:
            parts.append(f"прогревов после: {warm[cid]:g}" + ("+" if warm[cid] >= 255 else ""))
        cleared.append(f"{_ecu_name(cid)} - " + ", ".join(parts))
    if cleared:
        lines.append("Ошибки последний раз стирали: " + "; ".join(cleared) + ".")
    reset_evidence = []
    for cid in sorted(set(dist) | set(warm) | set(mins)):
        count, names = readiness.get(cid, (0, []))
        warn, reasons = obd2.cleared_assess(dist.get(cid), warm.get(cid), mins.get(cid), count)
        if warn:
            if names:
                reasons.append("мониторы не готовы: " + ", ".join(names))
            label = f"{_ecu_name(cid)}: " if len(observed_ecus) > 1 else ""
            reset_evidence.append(label + ", ".join(reasons))
    not_ready_total = max((count for count, _ in readiness.values()), default=0)
    if reset_evidence:
        lines.append("ВНИМАНИЕ: коды, похоже, недавно стёрты (" + "; ".join(reset_evidence) + "). "
                     "Неисправность может быть временно скрыта - так бывает при подборе б/у или после "
                     "чужого сервиса. Чтобы блоки снова показали всё: проехать цикл готовности "
                     "(холодный пуск, прогрев, город+трасса, разгон и торможение двигателем) и "
                     "повторить obd_scan - если коды вернутся, смотреть по ним.")
    elif not_ready_total and not all_codes:
        lines.append(f"Мониторы не готовы ({not_ready_total}) - самопроверки ещё не прошли, "
                     "коды могли быть недавно сброшены; дай машине цикл готовности и проверь снова.")
    if all_codes and has_dict:
        from . import experience as _exp
        cn = _exp.notes_for_codes(session.home, folder, all_codes)
        if cn:
            lines.append("Выводы по этим кодам (марка/форумы):")
            lines += [f"  - {_exp.note_text(n)}" for n in cn]
    pids = {}
    for cid, masks in pages.items():
        total = sum(pid % 0x20 != 0 for block in masks.values() for pid in block)
        missing_page = any(base + 0x20 in block and base + 0x20 not in masks for base, block in masks.items())
        pids[cid] = f"{total} (часть списка)" if missing_page else str(total)
    ordered = sorted(pids, key=lambda cid: (cid != 0x7E8, cid))
    live = ", ".join(f"{_ecu_name(cid)} — {pids[cid]}" for cid in ordered) if len(ordered) > 1 else pids[ecus[0]]
    lines.append(f"Поддерживаемых параметров живых данных: {live}")
    lines.append(_volts(t))
    return "\n".join(lines), _ObdBasics(session.journal_path, vin, complete_codes)


@server.tool(annotations=READ)
@_safe
def obd_live(pids: str = "") -> str:
    """Живые данные двигателя по стандартному OBD-II.

    pids: номера параметров в hex через запятую, например '0C,0D,05'.
          Пусто - основной набор (обороты, скорость, температуры, коррекции...).
    Для двигателя 7E8 полный список поддерживаемых PID используется повторно в этом подключении.
    """
    t = session.need()
    wanted = [int(x, 16) for x in pids.replace(" ", "").split(",") if x] or obd2.DEFAULT_LIVE
    got: Dict[int, bytes] = {}
    if not session.obd_functional_mode01:
        try:                                # адресно блоку мотора и по 6 PID за запрос - быстрее
            reader = _EngineReader(t, reuse_map=True)
            if not reader.functional_mode01:
                got = reader.read([p for p in wanted if p in reader.supported])
        except (ToolError, TransportError):
            pass
        if not got:
            session.obd_pid_map = None
    lines = []
    for pid in wanted:
        data = got.get(pid)
        others: List[Tuple[int, bytes]] = []
        if data is None or session.obd_functional_mode01:
            # В общем режиме сохраняем ответы мотора и остальных блоков.
            per = _pid_per_ecu(t, pid, 0.4)
            data = per[0][1] if per else None
            others = [(cid, d) for cid, d in per[1:] if d != data]
        if data is None:
            lines.append(f"  {pid:02X}: не поддерживается")
            continue
        decoded = obd2.decode_pid(pid, data)
        if decoded is None:
            lines.append(f"  {pid:02X}: {hexs(data)} (расшифровки нет)")
        else:
            name, value, unit = decoded
            extra = ""
            if others:
                alt = []
                for cid, d in others:
                    dec = obd2.decode_pid(pid, d)
                    alt.append(f"{_ecu_name(cid)}: " + (f"{dec[1]:g} {dec[2]}".rstrip() if dec else hexs(d)))
                extra = " (" + "; ".join(alt) + ")"
            lines.append(f"  {name}: {value:g} {unit}".rstrip() + extra)
    return "Живые данные (OBD-II):\n" + "\n".join(lines)


def _ecu_name(cid: int) -> str:
    """Кто ответил на общий OBD: 7E8 - мотор, 7E9 - коробка (ISO 15765-4), остальные - адресом."""
    return {0x7E8: "мотор", 0x7E9: "коробка"}.get(cid, f"блок {cid:03X}")


def _pid_per_ecu(t: Transport, pid: int, timeout: float = 0.4) -> List[Tuple[int, bytes]]:
    """Ответы на 01 <pid> от каждого блока: [(адрес, данные)], мотор (7E8) первым.
    Раньше брался первый пришедший ответ - на Changan им оказалась коробка («пробег после
    сброса» коробки выдавался за моторный)."""
    out: Dict[int, bytes] = {}
    for cid, p in _obd(t, bytes([0x01, pid]), timeout):
        if len(p) >= 3 and p[0] == 0x41 and p[1] == pid and cid not in out:
            out[cid] = p[2:]
    return sorted(out.items(), key=lambda kv: (kv[0] != 0x7E8, kv[0]))


LIVE_DIR = "live"


def _num(v: object) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _live_sampler(t: Transport, what: str, brand: str, module: str):
    """Что опрашивать за один круг: функция -> [(столбец, значение)] и подпись для файла."""
    from . import learn
    items = [x for x in what.replace(" ", "").replace(";", ",").split(",") if x]
    if not module:
        if _tp20(t):
            raise ToolError("в режиме TP2.0 укажи brand='vag' и module (например '01')")
        pids = [int(x, 16) for x in items] or obd2.DEFAULT_LIVE
        try:                                # быстро: адресно блоку мотора и по 6 PID за запрос
            reader: Optional[_EngineReader] = _EngineReader(t)
        except (ToolError, TransportError):
            reader = None
        fast = [p for p in pids if reader is not None and p in reader.supported]
        state = {"first": True, "silent": set()}

        def sample() -> List[Tuple[str, object]]:
            got = reader.read(fast) if reader is not None and fast else {}
            row = []
            for pid in pids:
                data = got.get(pid)
                if data is None and pid not in fast and pid not in state["silent"]:
                    replies = _pid_per_ecu(t, pid)
                    data = replies[0][1] if replies else None
                    if data is None and state["first"]:
                        state["silent"].add(pid)      # никто не ответил - дальше не ждём его каждый круг
                decoded = obd2.decode_pid(pid, data) if data is not None else None
                if decoded is None:
                    col, val = f"PID {pid:02X}", hexs(data) if data is not None else None
                else:
                    name, val, unit = decoded
                    col = f"{name}, {unit}" if unit else name
                row.append((col, val))
            state["first"] = False
            return row
        return fastpoll.timed(sample), "obd"
    table = session.table(brand)
    table.apply(t)
    m = table.find(module)
    tx, rx = _target(t, m)
    if _kline(t):
        lids = [int(x, 16) for x in items]
        if not lids:
            raise ToolError("на K-line укажи what - номера блоков данных KWP (запрос 21 xx) в hex, "
                            "например '30,36,3B,2E'")

        known = (getattr(table, "kline_live", {}) or {}).get(f"{m.tx:02X}", {}).get("lids", {})

        def named(key: str, raw: int) -> Tuple[str, object]:
            spec = known.get(key)
            if not spec:
                return key, raw
            name, scale, offset, unit = spec[0], float(spec[1]), float(spec[2]), spec[3]
            value = raw - 0x10000 if len(spec) > 4 and spec[4] == "s" and raw >= 0x8000 else raw
            return f"{name}, {unit} [{key}]" if unit else f"{name} [{key}]", round(value * scale + offset, 3)

        def sample() -> List[Tuple[str, object]]:
            row: List[Tuple[str, object]] = []
            for lid in lids:
                try:
                    resp = t.request(tx, rx, bytes([0x21, lid]), 1.0)
                except NoResponse:
                    continue
                if resp[:2] != bytes([0x61, lid]):
                    continue
                data = resp[2:]
                taught = learn.params_for(session.home, brand, m.tx, f"21 {lid:02X}")
                if taught:
                    row += [(learn.column(sp, f"21 {lid:02X}"), learn.value(sp, data)) for sp in taught]
                    continue
                if len(data) == 2:
                    row.append(named(f"21 {lid:02X}", int.from_bytes(data, "big")))
                elif data and len(data) % 2 == 0:
                    for i in range(0, len(data), 2):
                        key = f"21 {lid:02X}.{i // 2 + 1}"
                        if known and key not in known:
                            continue                     # известный ЭБУ: пишем только опознанные слова
                        row.append(named(key, int.from_bytes(data[i:i + 2], "big")))
                else:
                    row.append((f"21 {lid:02X}", data.hex(" ").upper()))
            return row
        return fastpoll.timed(sample), f"kwp{m.tx:02X}"
    if _tp20(t):
        groups = [int(x) for x in items] or [1, 2, 3]

        def sample() -> List[Tuple[str, object]]:
            row = []
            for g in groups:
                try:
                    resp = t.request(tx, rx, tp20.group_request(g), 1.0)
                except NoResponse:
                    continue
                for i, (val, unit) in enumerate(tp20.decode_group(resp), 1):
                    row.append((f"гр{g:03d}.{i}, {unit}" if unit else f"гр{g:03d}.{i}", val))
            return row
        return fastpoll.timed(sample), f"{m.addr}"
    dids = [int(x, 16) for x in items]
    if not dids:
        raise ToolError("для блока по UDS укажи what - номера DID в hex, например 'F40C,F40D'")
    batch = fastpoll.DidBatch(lambda req: t.request(tx, rx, req, 1.0), dids)

    def sample() -> List[Tuple[str, object]]:
        row = []
        for did, data in batch.read().items():     # после первого круга - пачкой одним запросом
            taught = learn.params_for(session.home, brand, m.tx, f"22 {did:04X}") if data is not None else []
            if taught:
                row += [(learn.column(sp, f"22 {did:04X}"), learn.value(sp, data)) for sp in taught]
                continue
            row.append((f"DID {did:04X}", hexs(data) if data is not None else None))
        return row
    fast_sample = fastpoll.timed(sample)
    fast_sample.batch = batch                       # type: ignore[attr-defined]
    return fast_sample, m.key


def _cell(v: object) -> str:
    if v is None:
        return ""
    n = _num(v)
    return f"{n:g}".replace(".", ",") if n is not None else str(v)


@server.tool(annotations=LOCAL_WRITE)
@_safe
def live_record(seconds: float = 30, what: str = "", brand: str = "", module: str = "",
                period: float = 0.3) -> str:
    """Записать живые данные в файл CSV (открывается в Excel) и показать мин / среднее / макс.

    Без brand и module - стандартный OBD-II: what - PID в hex через запятую ('0C,05,06'),
    пусто - основной набор.
    Старые VAG (режим tp20): brand='vag', module='01', what - номера групп ('1,2,3'), пусто - 1-3.
    UDS (новые машины): brand, module и what - DID в hex ('F40C,F40D'); значения пишутся как есть.
    K-line (KWP2000): brand, module адресом ('12:F1') и what - номера блоков 21 xx в hex ('30,36,3B,2E');
    блок из нескольких слов пишется столбцами '21 2E.1', '21 2E.2'...
    seconds: сколько писать (1-1800). До 50 с - ответ сразу итогом; дольше - запись идёт ФОНОМ
    (Claude Desktop обрывает вызов через ~60 с), итог - job_status(wait_seconds=45).
    period: пауза между кругами опроса, с (0 - как можно чаще, для разгонов).
    Скорость: OBD - адресно блоку мотора по 6 PID за запрос; UDS - после первого круга несколько
    DID одним запросом (блок не умеет - по одному). В итоге - сколько длится круг (цель 0,5 с).
    Пример: человек держит 2500 об/мин - запиши 20 с и сравни коррекции с холостым;
    поездка с плавающей неисправностью - live_record(seconds=600) фоном.
    """
    t = session.need()
    seconds = max(1.0, min(float(seconds), 1800.0))
    sample, label = _live_sampler(t, what, brand, module)
    if seconds > BLOCKING_MAX:
        _no_job_running()
        job = LiveJob(sample, label, seconds, max(0.0, float(period)), t)
        session.job = job
        job.start()
        return (f"Запись пошла фоном на {seconds:g} с (вызов дольше ~60 с Claude Desktop обрывает). "
                "Ход и итог - job_status(wait_seconds=45); остановить раньше - job_status(stop=True). "
                "Пока пишет, другие инструменты работают.")
    cols: List[str] = []
    rows: List[Tuple[float, Dict[str, object]]] = []
    start = time.monotonic()
    while True:
        now = time.monotonic() - start
        values = dict(sample())
        for c in values:
            if c not in cols:
                cols.append(c)
        rows.append((round(now, 2), values))
        if time.monotonic() - start >= seconds:
            break
        time.sleep(max(0.0, period))
    return _live_finish(rows, cols, label, sample)


def _live_finish(rows: List[Tuple[float, Dict[str, object]]], cols: List[str], label: str,
                 sample=None) -> str:
    """CSV для Excel и сводка мин / среднее / макс."""
    import csv
    import datetime as dt
    if not cols:
        return "Ни один параметр не ответил - записывать нечего."
    folder = session.home / "logs" / LIVE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{dt.datetime.now():%Y%m%d_%H%M%S}_{label}.csv"
    path = folder / name
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:     # BOM - чтобы Excel понял кириллицу
        w = csv.writer(fh, delimiter=";")
        w.writerow(["время, с"] + cols)
        for when, values in rows:
            w.writerow([_cell(when)] + [_cell(values.get(c)) for c in cols])
    lines = [f"Записано {len(rows)} кругов за {rows[-1][0]:g} с: {path}",
             "Параметр: мин / среднее / макс"]
    for c in cols:
        nums = [n for n in (_num(v.get(c)) for _, v in rows) if n is not None]
        if nums:
            lines.append(f"  {c}: {min(nums):g} / {sum(nums) / len(nums):.4g} / {max(nums):g}")
        else:
            last = next((v.get(c) for _, v in reversed(rows) if v.get(c) is not None), None)
            lines.append(f"  {c}: {last if last is not None else 'нет ответа'}")
    batch = getattr(sample, "batch", None)
    speed = fastpoll.round_text(getattr(sample, "took", None), batch.requests if batch else 0)
    if speed:
        if batch is not None and batch.multi:
            speed += "; блок отдаёт параметры пачкой - одним запросом"
        lines.append(speed)
    return "\n".join(lines)


class LiveJob(Job):
    """Долгая запись живых данных фоном: круг опроса под замком моста, итог - как у live_record."""

    kind, title = "live", "запись живых данных"

    def __init__(self, sample, label: str, seconds: float, period: float, t: Transport) -> None:
        super().__init__()
        self.sample, self.label, self.seconds, self.period, self.t = sample, label, seconds, period, t
        self.rows: List[Tuple[float, Dict[str, object]]] = []
        self.cols: List[str] = []
        self.text = ""
        self.clock = getattr(t, "sim_clock", time.monotonic)
        self.pause = getattr(t, "sim_sleep", time.sleep)
        self._now = 0.0

    def run(self) -> None:
        t0 = self.clock()
        while not self.stop_event.is_set():
            if session.transport is not self.t:
                self.reason = "detached"
                break
            if session.capture is not None and session.capture.active:
                self.pause(max(self.period, 0.5))
                continue
            try:
                got = locked(session.io, lambda: dict(self.sample()))
            except (TransportError, NoResponse, ToolError):
                got = None
            if got is BUSY:
                continue
            self._now = self.clock() - t0
            if got:
                for c in got:
                    if c not in self.cols:
                        self.cols.append(c)
                self.rows.append((round(self._now, 2), got))
            if self._now >= self.seconds:
                self.reason = "time"
                break
            self.pause(self.period)
        self.text = _live_finish(self.rows, self.cols, self.label, self.sample) if self.rows else \
            "Ни один параметр не ответил - записывать нечего."
        if self.reason == "stop":
            self.text = "Запись остановлена по команде. " + self.text
        elif self.reason == "detached":
            self.text = "Адаптер отключили - запись прервана. " + self.text

    def progress(self) -> str:
        last = self.rows[-1][1] if self.rows else {}
        shown = ", ".join(f"{c} {_cell(v)}" for c, v in list(last.items())[:4] if v is not None)
        return (f"Запись живых данных идёт: {mmss(self._now)} из {mmss(self.seconds)}, кругов {len(self.rows)}"
                + (f"; сейчас: {shown}" if shown else "")
                + ". Итог: job_status(wait_seconds=45); остановить: job_status(stop=True).")

    def result(self) -> str:
        return self.text


def extras_note() -> str:
    """Что мост сейчас доставляет себе для J2534 (Python 32 бит) - пусто, если ничего."""
    from . import extras
    return extras.describe("python32")


def _no_job_running() -> None:
    job = session.job
    if job is not None and job.active:
        raise ToolError(f"уже идёт {job.title}: job_status() - ход, job_status(stop=True) - остановить")


DIAG_PIDS = [0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0B, 0x0C, 0x0D, 0x0E, 0x0F,
             0x10, 0x11, 0x1F, 0x42]


class _EngineReader:
    """Быстрый опрос блока двигателя: адресно (не общим запросом) и по нескольку PID за раз.
    Общий запрос ждёт ответов всех блоков до конца таймаута - для теста смеси это слишком медленно."""

    def __init__(self, t: Transport, *, reuse_map: bool = False) -> None:
        self.t = t
        cacheable = reuse_map and t.is_can and session.transport is t
        cached = session.obd_pid_map if cacheable else None
        first = None
        if cached is not None:
            self.ecu, saved_pids = cached
        else:
            answers = [(cid, p) for cid, p in _obd(t, b"\x01\x00", 0.4) if p[:2] == b"\x41\x00"]
            if not answers:
                raise ToolError("блок двигателя не отвечает на OBD (01 00): зажигание включено, мотор заведён?")
            self.ecu, first = min(answers, key=lambda answer: (answer[0] != 0x7E8, answer[0]))
            saved_pids = frozenset()
        self.tx = obd2.physical_tx(self.ecu) if t.is_can else None
        self.functional_mode01 = session.transport is t and self.ecu in session.obd_functional_mode01
        self.multi = self.tx is not None
        self.supported: set[int] = set(saved_pids)
        if cached is not None:
            return
        for base in (0x00, 0x20, 0x40, 0x60):             # 61-80 - дизельные задание/факт
            payload = first if base == 0 else self._one(bytes([0x01, base]))
            if payload is None or len(payload) < 6 or payload[:2] != bytes([0x41, base]):
                break
            sup = obd2.supported_pids(base, payload[2:6])
            self.supported.update(sup)
            if base == 0x60 or base + 0x20 not in sup:
                if cacheable and self.ecu == 0x7E8 and not self.functional_mode01:
                    session.obd_pid_map = (self.ecu, frozenset(self.supported))
                break

    def _one(self, req: bytes) -> Optional[bytes]:
        if self.tx is not None and not (req[0] == 0x01 and self.functional_mode01):
            try:
                reply = self.t.request(self.tx, self.ecu, req, 0.5)
            except (NoResponse, TransportError):
                return None
            if len(req) != 2 or req[0] != 0x01 or reply[:3] != b"\x7F\x01\x11":
                return reply
            # UAES на Changan принимает этот сервис на общем адресе. Молчание или отказ
            # на пачку PID сами по себе не говорят о поддержке адресного чтения.
            self.functional_mode01 = True
            if session.transport is self.t:
                session.obd_functional_mode01.add(self.ecu)
        return next((p for cid, p in _obd(self.t, req, 0.4) if cid == self.ecu), None)

    def read(self, pids: List[int]) -> Dict[int, bytes]:
        out: Dict[int, bytes] = {}
        if self.multi:
            for i in range(0, len(pids), 6):
                batch = pids[i:i + 6]
                got = obd2.parse_multi_pid(self._one(bytes([0x01]) + bytes(batch)), batch)
                if got:
                    out.update(got)
                if got is None or len(got) < len(batch):
                    self.multi = False             # блок не умеет по нескольку - дальше по одному
                    break
        for pid in pids:
            if pid in out:
                continue
            resp = self._one(bytes([0x01, pid]))
            if resp and len(resp) >= 3 and resp[0] == 0x41 and resp[1] == pid:
                out[pid] = resp[2:]
        return out


class ScanJob(Job):
    """Перебор идентификаторов блока (только чтение) - фоном: тысячи запросов."""
    kind = "scan"

    def __init__(self, t, m, tx, rx, ids, kwp, brand) -> None:
        super().__init__()
        self.t, self.m, self.tx, self.rx, self.ids, self.kwp, self.brand = t, m, tx, rx, ids, kwp, brand
        self.title = f"перебор {'LID' if kwp else 'DID'} блока {m.label}"
        self.now = "начало"
        self.text = ""

    SAVE_EVERY = 20.0          # с, как часто сохранять найденное по ходу

    def _ask(self, req: bytes) -> bytes:
        """Один запрос под замком адаптера. Замок берём на запрос, а не на весь перебор:
        иначе любой другой инструмент ждёт все 10 минут, приложение обрывает вызов и мост
        перезапускают вместе с перебором."""
        while True:
            if self.stop_event.is_set():
                raise NoResponse("перебор остановлен")
            if session.transport is not self.t:
                self.detached = True
                self.stop_event.set()
                raise NoResponse("адаптер переподключили")
            if session.capture is not None and session.capture.active:
                time.sleep(0.5)                     # идёт запись чужого сканера - в эфир не лезем
                continue
            if session.io.acquire(timeout=2.0):
                try:
                    return self.t.request(self.tx, self.rx, req, 0.5)
                finally:
                    session.io.release()
                    time.sleep(0.002)               # замок не честный: даём ждущему инструменту успеть

    def _write(self, path: Path, old: dict, res: dict) -> None:
        data = dict(res)
        data["found"] = {**old, **res["found"]}       # прошлые переборы других диапазонов не теряем
        data.update({"t": time.strftime("%Y-%m-%d %H:%M"), "module": self.m.key, "kwp": self.kwp})
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def run(self) -> None:
        from . import hunt
        self.detached = False
        path = hunt.scan_path(session.home, self.brand, self.m.tx)
        old = {}
        if path.is_file():
            try:
                old = json.loads(path.read_text(encoding="utf-8")).get("found", {})
            except (OSError, ValueError):
                old = {}
        found: Dict[str, str] = {}
        locked_ids: List[str] = []
        last = [time.time()]

        def progress(text: str) -> None:
            self.now = text
            if time.time() - last[0] >= self.SAVE_EVERY:
                last[0] = time.time()
                try:
                    self._write(path, old, {"found": dict(found), "locked": list(locked_ids),
                                            "asked": None, "stopped": "перебор не дошёл до конца"})
                except OSError:
                    pass

        res = hunt.scan(self._ask, self.ids, self.kwp, self.stop_event.is_set, progress,
                        found=found, locked=locked_ids)
        if self.detached:
            res["stopped"] = "адаптер переподключили посреди перебора"
        self._write(path, old, res)
        res["found"] = {**old, **res["found"]}
        n = len(res["found"])
        lines = [f"Перебор {self.m.label}: спросил {res['asked']}, отвечают {n}"
                 + (f" ({res['stopped']})" if res["stopped"] else "") + "."]
        if res["locked"]:
            lines.append(f"Закрыты доступом или условиями ({len(res['locked'])}): "
                         + ", ".join(res["locked"][:12]) + (" ..." if len(res["locked"]) > 12 else "")
                         + " - не трогаем.")
        if n:
            sample = ", ".join(f"{k} ({len(v.split())} б)" for k, v in list(res["found"].items())[:15])
            lines.append(f"Примеры: {sample}{' ...' if n > 15 else ''}")
            lines.append(f"Дальше: param_hunt(brand='{self.brand}', module='{self.m.key}') - запись вместе "
                         "с OBD, пока мотор на ХХ - плавно 2500 - ХХ (и ещё раз на прогреве).")
        lines.append(f"Сохранено: {path.relative_to(session.home)}")
        self.text = "\n".join(lines)
        self.reason = "готово"
        self.events.append(self.reason)

    def progress(self) -> str:
        return f"{self.title}: {self.now}, идёт {mmss(time.time() - self.started)}. Остановить - job_status(stop=True)."

    def result(self) -> str:
        return self.text or f"{self.title}: закончился ({self.reason})"


@server.tool(annotations=READ)
@_safe
def param_scan(brand: str, module: str, ranges: str = "") -> str:
    """Автопоиск параметров, шаг 1: перебрать, какие идентификаторы данных отдаёт блок
    (UDS 22 DID, на K-line - KWP 21 LID). Только чтение, фоном (тысячи запросов, минуты):
    итог - job_status. Зажигание включено (мотор можно завести).
    ranges: '0100-04FF, F400-F4FF' (hex); пусто - типичные диапазоны живых данных
    (UDS: F400-F4FF, 0100-04FF, 1000-11FF, 2000-21FF, D000-D1FF, E000-E1FF; KWP: 01-FE).
    Закрытые доступом (7F 33) только отмечает. Результат - brands/<марка>/learned/live/scan_<блок>.json.
    """
    from . import hunt
    t = session.need()
    if _tp20(t):
        raise ToolError("в режиме TP2.0 (старые VAG) перебор пока не делается - группы 001-255 читает live_record")
    _no_job_running()
    table = session.table(brand)
    table.apply(t)
    m = table.find(module)
    tx, rx = _target(t, m)
    kwp = _kline(t)
    try:
        ids = hunt.parse_ranges(ranges, kwp)
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    job = ScanJob(t, m, tx, rx, ids, kwp, brand)
    session.job = job
    job.start()
    return (f"Перебор {len(ids)} идентификаторов блока {m.label} пошёл фоном (только чтение). "
            "Ход и итог - job_status(wait_seconds=50).")


@server.tool(annotations=LOCAL_WRITE)
@_safe
def param_hunt(brand: str, module: str, seconds: float = 45, what: str = "", fresh: bool = False) -> str:
    """Автопоиск параметров, шаг 2: писать найденные param_scan идентификаторы вместе с опорными
    величинами (OBD блока мотора: обороты, скорость, ОЖ, впуск, нагрузка, ДАД, дроссель, ДМРВ,
    напряжение; и уже изученные параметры этого блока) и сопоставить: какое поле ответа ходит
    вместе с какой величиной и с каким масштабом. Найденное - черновик в словарь марки с
    пометкой «(?)» (live_record потом пишет их с названием). Только чтение.
    ПЕРЕД вызовом скажи мастеру: мотор на ХХ, через ~15 с плавно поднять до 2500 и подержать
    ~20 с, потом отпустить. Повторный вызов добавляет круги к прошлым (на прогреве найдутся
    температуры, в движении - скорость); fresh=True - начать заново.
    seconds: до 50 (вызов обрывается на ~60 с). what: свои идентификаторы ('0110,0112');
    пусто - найденные перебором (до 80, короткие ответы).
    """
    from . import hunt, learn
    t = session.need()
    if _tp20(t):
        raise ToolError("в режиме TP2.0 (старые VAG) автопоиск пока не делается")
    table = session.table(brand)
    table.apply(t)
    m = table.find(module)
    tx, rx = _target(t, m)
    kwp = _kline(t)
    scan_file = hunt.scan_path(session.home, brand, m.tx)
    found = {}
    if scan_file.is_file():
        try:
            found = json.loads(scan_file.read_text(encoding="utf-8")).get("found", {})
        except (OSError, ValueError):
            found = {}
    if not found and not what.strip():
        raise ToolError(f"сначала param_scan(brand='{brand}', module='{m.key}') - перебор идентификаторов "
                        "(или укажи what)")
    keys = hunt.pick_keys(found or {("21 01" if kwp else "22 0000"): ""}, what) if what.strip() \
        else hunt.pick_keys(found)
    seconds = max(5.0, min(float(seconds), 50.0))
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    driver = getattr(t, "simulate_hunt_driver", None)
    if driver is not None:
        driver()
    ask = lambda req: t.request(tx, rx, req, 1.0)                    # noqa: E731
    reader = None
    if t.is_can:
        try:
            reader = _EngineReader(t)
        except (ToolError, TransportError):
            reader = None
    ref_pids = [p for p in hunt.REF_PIDS if reader is not None and p in reader.supported]
    taught = {}                                          # уже изученные параметры блока - тоже опора
    for key in keys:
        for sp in learn.params_for(session.home, brand, m.tx, key):
            if "(?)" not in sp.get("name", ""):
                taught.setdefault(key, []).append(sp)
    uds_ids = [int(k.split()[1], 16) for k in keys if k.startswith("22 ")]
    batch = fastpoll.DidBatch(ask, uds_ids) if uds_ids else None
    path = hunt.rounds_path(session.home, brand, m.tx)
    path.parent.mkdir(parents=True, exist_ok=True)
    if fresh and path.exists():
        path.unlink()
    took: List[float] = []
    t0 = clock()
    n = 0
    with path.open("a", encoding="utf-8") as fh:
        while clock() - t0 < seconds:
            r0 = time.monotonic()
            d: Dict[str, str] = {}
            if batch is not None:
                for did, data in batch.read().items():
                    if data is not None:
                        d[f"22 {did:04X}"] = data.hex()
            for key in keys:
                if key.startswith("21 "):
                    try:
                        resp = ask(hunt.request_of(key))
                    except (NoResponse, TransportError):
                        continue
                    if resp[:2] == bytes([0x61, int(key.split()[1], 16)]):
                        d[key] = resp[2:].hex()
            ref: Dict[str, float] = {}
            if ref_pids:
                for pid, data in reader.read(ref_pids).items():
                    dec = obd2.decode_pid(pid, data)
                    if dec is not None and isinstance(dec[1], (int, float)):
                        ref[f"{dec[0]}|{dec[2] or ''}"] = float(dec[1])
            for key, specs in taught.items():
                if key in d:
                    for sp in specs:
                        v = learn.value(sp, bytes.fromhex(d[key]))
                        if v is not None:
                            ref[f"{sp['name']}|{sp.get('unit', '')}"] = v
            fh.write(json.dumps({"t": round(clock(), 3), "d": d, "ref": ref}, ensure_ascii=False) + "\n")
            n += 1
            took.append(time.monotonic() - r0)
            pause(0.2)
    rounds = hunt.load_rounds(path)
    hits, unmatched, moving = hunt.analyse(rounds)
    lines = [f"АВТОПОИСК: блок {m.label}, кругов сейчас {n}, всего по блоку {len(rounds)}; "
             f"идентификаторов {len(keys)}. {fastpoll.round_text(took)}"]
    if moving:
        lines.append("Опорные, что менялись: " + "; ".join(
            f"{hunt.ref_name_unit(k)[0]} {lo:g}..{hi:g}" for k, (lo, hi) in moving.items()))
    else:
        lines.append("Опорные величины не менялись: сопоставлять не с чем. Нужен режим: ХХ - 2500 - ХХ, "
                     "прогрев, движение." + ("" if ref_pids or taught else
                                              " На этой линии нет OBD - назови 1-2 параметра по сканеру (learn_label)."))
    saved = 0
    if hits:
        lines.append(f"Нашёл (корреляция ≥ {hunt.MIN_R}, черновик в словарь марки с «(?)»):")
        for h in hits:
            name, unit = hunt.ref_name_unit(h["ref"])
            also = f" [или: {', '.join(hunt.ref_name_unit(a)[0] for a in h['also'])}]" if h.get("also") else ""
            off = f" {h['offset']:+g}" if h["offset"] else ""
            lines.append(f"  {h['req']} поле {h['pos']}:{h['size']}{'s' if h['signed'] else ''} = {name} (?)"
                         f"{', ' + unit if unit else ''}: x{h['scale']:g}{off}, r={h['r']:.3f}{also}")
            exists = [sp for sp in learn.params_for(session.home, brand, m.tx, h["req"])
                      if sp["pos"] == h["pos"] and sp["size"] == h["size"] and "(?)" not in sp.get("name", "")]
            if exists:
                continue                                     # человек уже назвал - не трогаем
            learn.save_param(session.home, brand, m.tx, h["req"], {
                "pos": h["pos"], "size": h["size"], "signed": h["signed"], "scale": h["scale"],
                "offset": h["offset"], "name": f"{name} (?)", "unit": unit, "source": "param_hunt",
                "r": h["r"]})
            saved += 1
    if unmatched:
        lines.append(f"Меняются, но ни с чем не совпали ({len(unmatched)}): " + "; ".join(unmatched[:10])
                     + (" ..." if len(unmatched) > 10 else "")
                     + " - это то, чего нет в OBD (давление рампы, фазы, коррекции...): сверить со сканером.")
    if saved:
        lines.append(f"В словарь марки {brand} записано {saved} с «(?)». Проверь: live_record(brand='{brand}', "
                     f"module='{m.key}', what='...') и сравни с приборкой/сканером; верное - learn_label с настоящим "
                     "названием.")
    lines.append(f"Круги: {path.relative_to(session.home)} (fresh=True - начать заново).")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def battery_test(max_seconds: float = 45, run_seconds: float = 8, load_after: float = 0) -> str:
    """Тест АКБ, стартера и зарядки одним вызовом - по напряжению на разъёме OBD.
    ПЕРЕД вызовом скажи мастеру: мотор заглушен, зажигание включено; через 3 секунды после
    начала заводи; после пуска не глуши. load_after > 0: через столько секунд после пуска
    включить фары, обогрев заднего стекла и вентилятор печки на максимум - так видно, держит ли
    генератор нагрузку (и умную зарядку не спутать с поломкой). Мост часто меряет напряжение
    адаптером, обороты спрашивает редко, сам находит покой, прокрутку и зарядку, пишет CSV и
    выдаёт вывод с планом. Машину не меняет. ELM327 питается от той же АКБ: на глубокой
    просадке может перезапуститься - мост это заметит и восстановит связь.
    """
    import csv
    import datetime as dt
    from . import battery
    t = session.need()
    if _tp20(t):
        raise ToolError("тест АКБ идёт без режима TP2.0: подключись обычным способом")
    max_seconds = max(15.0, min(float(max_seconds), 55.0))       # Claude Desktop обрывает вызов на ~60 с
    run_seconds = max(4.0, min(float(run_seconds), 30.0))
    load_after = max(0.0, min(float(load_after or 0), 30.0))
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    starter = getattr(t, "simulate_start", None)
    if starter is not None:
        starter(load_after)                        # эмулятор: «мастер» заводит через 3 с
    if t.voltage() is None:
        raise ToolError("адаптер не меряет напряжение (у ELM327 это ATRV, у J2534 - READ_VBATT): "
                        "тест АКБ через него невозможен")
    try:
        reader: Optional[_EngineReader] = None if _kline(t) else _EngineReader(t)
    except ToolError:
        reader = None                              # без оборотов: пуск видно по зарядке
    session.keepalive.release_all("тест АКБ")
    samples: List[Tuple[float, Optional[float], Optional[float]]] = []
    t0 = clock()
    last_rpm = -10.0
    rest_guess: Optional[float] = None
    recovered = False
    while clock() - t0 < max_seconds:
        now = clock() - t0
        try:
            v = t.voltage()
        except TransportError:
            v = None
        if v is not None and len(samples) < 5:
            rest_guess = v if rest_guess is None else max(rest_guess, v)
        rpm = None
        cranking = v is not None and rest_guess is not None and v < rest_guess - battery.DIP
        if reader is not None and not cranking and now - last_rpm >= 0.5:
            last_rpm = now
            try:
                raw = reader.read([0x0C]).get(0x0C)
                rpm = obd2.decode_pid(0x0C, raw)[1] if raw else None
            except TransportError:
                rpm = None
        samples.append((round(now, 3), v, rpm))
        start_at = battery.crank_done(samples)
        if start_at is not None and now >= start_at + run_seconds + (load_after + 3.0 if load_after else 0):
            break
        if v is None and not recovered and hasattr(t, "reinit"):
            try:                                    # ELM327 сбросился от просадки - вернуть настройки
                t.reinit()
                recovered = True
            except TransportError:
                pass
        pause(0.02)
    folder = session.home / "logs" / LIVE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dt.datetime.now():%Y%m%d_%H%M%S}_battery.csv"
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["время, с", "напряжение, В", "обороты"])
        for ts, v, rpm in samples:
            w.writerow([_cell(ts), _cell(v), _cell(rpm)])
    res = battery.analyze(samples, load_after)
    session.write_journal({"t": time.time(), "kind": "battery_test", "samples": len(samples), "load_after": load_after,
                           "verdicts": [k for k, _ in res.verdicts]})
    tail = f"\nЗамеров: {len(samples)}. Запись: {path}"
    if recovered:
        tail += "\nПосле пропуска замера мост повторно настроил адаптер."
    return battery.render(res) + tail


MIX_PIDS = [(0x0C, "rpm"), (0x06, "stft1"), (0x07, "ltft1"), (0x08, "stft2"), (0x09, "ltft2"),
            (0x05, "ect"), (0x10, "maf"), (0x0B, "map"), (0x04, "load"), (0x14, "o2"), (0x03, "fuelsys")]


def _ve_rows_from_csv(path) -> List[Dict[str, float]]:
    """Строки прошлой записи live_record -> величины теста наполнения по названиям колонок OBD."""
    import csv
    names = {}
    for pid, key in ve_mod.KEYS.items():
        for raw in (b"\x00", b"\x00\x00"):
            dec = obd2.decode_pid(pid, raw)
            if dec is not None:
                names[f"{dec[0]}, {dec[2]}" if dec[2] else dec[0]] = key
                break
        names[key] = key                         # своя запись ve_test
    rows: List[Dict[str, float]] = []
    with open(path, encoding="utf-8") as fh:
        for rec in csv.DictReader(fh, delimiter=";"):
            row: Dict[str, float] = {}
            for col, val in rec.items():
                key = names.get((col or "").strip())
                if key and val not in (None, ""):
                    try:
                        row[key] = float(str(val).replace(",", "."))
                    except ValueError:
                        pass
            if row:
                rows.append(row)
    return rows


@server.tool(annotations=READ)
@_safe
def ve_test(displacement_l: float = 0, seconds: float = 40, turbo: str = "auto", record: str = "") -> str:
    """Тест наполнения (объёмный КПД) на ПОЛНОМ ГАЗУ: сколько воздуха мотор реально прокачал (ДМРВ)
    против того, сколько мог по объёму. Находит забитый катализатор / выпуск, зажатый впуск,
    фазы ГРМ и врущий ДМРВ (по коррекциям). Только чтение.
    ЭТО ЗАЕЗД: перед вызовом скажи мастеру - пустая дорога или стенд, по ПДД, за ноутбуком не
    водитель; 2-я или 3-я передача, с ~1500 об/мин педаль в пол до ~5500, потом отпустить. Мост
    пишет seconds (до 50) и считает. Можно 2-3 заезда - вызывать заново.
    displacement_l: объём мотора, л (1.6); 0 - мост возьмёт сам из того, что знает по VIN (car_info).
    turbo: 'auto' (по ДАД), 'yes', 'no'.
    record: разобрать прошлую запись live_record (имя файла в logs/live) вместо нового заезда.
    """
    import csv
    import datetime as dt
    from . import vininfo
    if not displacement_l and session.vin:
        _, folder = obd2.brand_from_vin(session.vin)
        known = [r for r in vininfo.lookup(session.home, folder, session.vin) if r.get("disp_l")]
        if known:
            displacement_l = float(known[0]["disp_l"])
    if not 0.5 <= displacement_l <= 8.5:
        raise ToolError("нужен объём мотора: displacement_l=1.6, или один раз car_info(engine='G4FC', "
                        "displacement_l=1.6) - дальше мост возьмёт сам по VIN")
    tflag = {"auto": None, "yes": True, "да": True, "no": False, "нет": False}.get(turbo.strip().lower(), None)
    folder = session.home / "logs" / "live"
    if record.strip():
        path = folder / record.strip()
        if not path.is_file():
            path = folder / (record.strip() + ".csv")
        if not path.is_file():
            raise ToolError(f"записи '{record}' нет в logs/live")
        rows = _ve_rows_from_csv(path)
        res = ve_mod.analyse(rows, displacement_l, tflag)
        return ve_mod.report(res, displacement_l) + f"\nИз записи: {path.name}"
    t = session.need()
    if _tp20(t):
        raise ToolError("в режиме TP2.0 общего OBD нет - тест наполнения по ДМРВ недоступен")
    seconds = max(10.0, min(float(seconds), 50.0))
    driver = getattr(t, "simulate_ve_driver", None)
    if driver is not None:
        driver()
    reader = _EngineReader(t)
    if 0x10 not in reader.supported:
        raise ToolError("блок мотора не отдаёт ДМРВ (PID 10): у этого мотора, видимо, только ДАД - тест по ДМРВ "
                        "невозможен; смотри ДАД на полном газу (live_record what='0B,0C,11,33')")
    pids = [p for p in ve_mod.PIDS if p in reader.supported]
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    rows: List[Dict[str, float]] = []
    stamps: List[float] = []
    t0 = clock()
    while clock() - t0 < seconds:
        row: Dict[str, float] = {}
        for pid, data in reader.read(pids).items():
            dec = obd2.decode_pid(pid, data)
            if dec is not None and isinstance(dec[1], (int, float)):
                row[ve_mod.KEYS[pid]] = float(dec[1])
        if row:
            rows.append(row)
            stamps.append(clock() - t0)
        pause(0.1)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dt.datetime.now():%Y%m%d_%H%M%S}_ve.csv"
    keys = [ve_mod.KEYS[p] for p in pids]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["t, с"] + keys)
        for ts, row in zip(stamps, rows):
            w.writerow([f"{ts:.2f}"] + [row.get(k, "") for k in keys])
    res = ve_mod.analyse(rows, displacement_l, tflag)
    session.write_journal({"t": time.time(), "kind": "ve_test", "disp": displacement_l, "text": res["verdict"],
                           "verdicts": res.get("codes", []),
                           "peak": round(res["peak"]["ve"], 3) if res["peak"] else None})
    return ve_mod.report(res, displacement_l) + f"\nЗапись: logs/live/{path.name}"


@server.tool(annotations=READ)
@_safe(lock=False)
def diesel_test(seconds: float = 40, record: str = "") -> str:
    """Дизельный тест (common rail): задание против факта ПОД НАГРУЗКОЙ - давление в рампе, наддув,
    геометрия турбины, EGR (OBD PID 6D/70/71/69). Находит причину «плохо едет / нет тяги»:
    рампа отстаёт - топливо (фильтр, подкачка, перелив форсунок, ТНВД); наддув ниже задания -
    утечки после турбины, геометрия, EGR. Только чтение.
    ЭТО ЗАЕЗД: перед вызовом скажи мастеру - мотор прогрет, пустая дорога или стенд, по ПДД, за
    ноутбуком не водитель; 3-я передача с ~1500 об/мин педаль в пол до ~3500, потом отпустить.
    seconds: до 50. record: разобрать прошлую запись из logs/live без ожидания адаптера.
    Адрес ответа блока сохраняется в новых CSV и виден при разборе. Отчёт показывает, где мало пар для оценки.
    CSV для разбора содержит rpm и pedal или load. Десятичные значения можно записывать через точку или запятую.
    Старые дизели (EDC15/16 на K-line) задание по OBD не дают - тогда мост так и скажет.
    """
    import csv
    from math import isfinite
    folder = session.home / "logs" / "live"
    keys = ["rpm", "load", "pedal", "map", "baro", "ect", "rail_cmd", "rail", "rail_only", "boost_cmd",
            "boost", "vgt_cmd", "vgt", "egr_cmd", "egr"]
    if record.strip():
        path = Path(record.strip())
        if not path.is_absolute():
            path = (session.home if path.parts[:2] == ("logs", "live") else folder) / path
        if not path.suffix:
            path = path.with_suffix(".csv")
        path = path.resolve()
        if path.parent != folder.resolve() or path.suffix.lower() != ".csv":
            raise ToolError("укажи CSV из logs/live")
        if not path.is_file():
            raise ToolError(f"записи '{record}' нет в logs/live")
        rows: List[Dict[str, float]] = []
        ecus = set()
        with path.open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh, delimiter=";")
            columns = set(reader.fieldnames or [])
            if "rpm" not in columns or not columns.intersection({"pedal", "load"}):
                raise ToolError("для разбора нужен CSV дизельного теста со столбцом rpm и pedal или load. "
                                "Для сырых групп KWP/TP2.0 сначала сверь поля и единицы со штатным сканером")
            for rec in reader:
                try:
                    row = {k: float(v.strip().replace(",", ".")) for k, v in rec.items()
                           if (k in keys or k == "t") and v is not None and v.strip()}
                except ValueError:
                    raise ToolError(f"в CSV дизельного теста нечитаемое число в строке {reader.line_num}") from None
                if not all(isfinite(value) for value in row.values()):
                    raise ToolError(f"в CSV дизельного теста неконечное число в строке {reader.line_num}")
                if row:
                    rows.append(row)
                if any(key != "t" for key in row):
                    ecu = (rec.get("ecu") or "").strip().upper()
                    if ecu and not re.fullmatch(r"[0-9A-F]{1,8}", ecu):
                        raise ToolError("в CSV неверный адрес ответа блока OBD")
                    ecus.add(ecu)
        if len(ecus) > 1:
            raise ToolError("в CSV разные адреса блока или часть адресов пропущена. Укажи запись одного блока")
        res = diesel_mod.analyse(rows)
        return diesel_mod.report(res, next(iter(ecus), "")) + f"\nИз записи: {path.name}"
    result = locked(session.io, lambda: _diesel_run(seconds, folder, keys), IO_WAIT)
    return "ЗАНЯТО: " + _busy_text() if result is BUSY else result


def _diesel_run(seconds: float, folder: Path, keys: List[str]) -> str:
    import csv
    import datetime as dt

    t = session.need()
    if _tp20(t):
        raise ToolError("в режиме TP2.0 общего OBD нет - задание/факт только в параметрах блока (live_record)")
    seconds = max(10.0, min(float(seconds), 50.0))
    driver = getattr(t, "simulate_diesel_driver", None)
    if driver is not None:
        driver()
    reader = _EngineReader(t)
    pids = [p for p in diesel_mod.PIDS if p in reader.supported]
    if not any(p in pids for p in (0x6D, 0x70, 0x71, 0x69, 0x23)):
        return ("Блок мотора не отдаёт по OBD ни рампу, ни наддув (PID 23/6D/70) - так у старых дизелей "
                "(EDC15/EDC16, K-line). Задание и факт рампы и наддува - в параметрах марки: "
                "live_record(brand, module, what='...') или учёба у сканера / param_hunt.")
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    rows = []
    t0 = clock()
    while clock() - t0 < seconds:
        row: Dict[str, float] = {}
        for pid, data in reader.read(pids).items():
            row.update(diesel_mod.decode(pid, data))
        if row:
            row["t"] = clock() - t0
            rows.append(row)
        pause(0.1)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dt.datetime.now():%Y%m%d_%H%M%S}_diesel.csv"
    ecu = f"{reader.ecu:X}" if reader.ecu else ""
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["t", "ecu", *keys])
        for row in rows:
            values = [f"{row[k]:.2f}" if k in row else "" for k in keys]
            w.writerow([f"{row['t']:.2f}", ecu, *values])
    res = diesel_mod.analyse(rows)
    session.write_journal({"t": time.time(), "kind": "diesel_test", "text": res["verdict"],
                           "verdicts": res["codes"], "confirmed": res["confirmed"], "ecu": ecu})
    return diesel_mod.report(res, ecu) + f"\nЗапись: logs/live/{path.name}"


@server.tool(annotations=LOCAL_WRITE)
@_safe
def car_info(engine: str = "", displacement_l: float = 0, fuel: str = "") -> str:
    """Что мост знает о подключённой машине по VIN: марка, год модели (10-й знак), мотор и объём -
    по прошлым машинам с таким же началом VIN (8 знаков). Если мастер назвал мотор - запомни его:
    car_info(engine='D4EA', displacement_l=2.0, fuel='diesel') - дальше на такой машине мост знает
    сам (тест наполнения без объёма, известные болячки мотора, дизельный / бензиновый план).
    fuel: 'diesel' или 'petrol'. Полный VIN в словарь не пишется - только первые 8 знаков."""
    from . import experience, vininfo
    vin = session.vin
    if not vin:
        raise ToolError("VIN машины ещё не известен: сначала obd_scan()")
    brand, folder = obd2.brand_from_vin(vin)
    if not folder:
        raise ToolError(f"марка по VIN не определена ({brand}) - мотор запомнить негде")
    lines = []
    if engine.strip() or displacement_l:
        if displacement_l and not 0.5 <= displacement_l <= 8.5:
            raise ToolError("displacement_l - объём в литрах, например 2.0")
        fuel_n = {"дизель": "diesel", "diesel": "diesel", "бензин": "petrol", "petrol": "petrol",
                  "gasoline": "petrol", "": ""}.get(fuel.strip().lower(), fuel.strip().lower())
        vininfo.remember(session.home, folder, vin, engine, displacement_l, fuel_n)
        experience.note(session.home, vin, f"мотор: {engine.strip().upper()} {displacement_l:g} л {fuel_n}".strip())
        if fuel_n == "diesel":
            session.write_journal({"t": time.time(), "kind": "fuel", "type": "diesel", "how": "мастер"})
        lines.append(f"Запомнил для {vin[:8]}…: {engine.strip().upper()} {displacement_l:g} л {fuel_n}".rstrip())
    info = vininfo.text(session.home, folder, vin)
    lines.append(f"{brand}: {info or 'по VIN пока ничего, кроме марки'}.")
    if not vininfo.lookup(session.home, folder, vin):
        lines.append("Мотор неизвестен: спроси мастера (или по табличке / документам) и запиши car_info(engine=..., "
                     "displacement_l=..., fuel=...).")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def mixture_test(max_seconds: float = 50, hold_seconds: float = 10) -> str:
    """Двухэтапный тест смеси: холостой и 2500 об/мин в одном разборе - подсос или недолив/ДМРВ.
    ПЕРЕД вызовом скажи человеку: мотор прогрет; сначала холостой ~15 с, потом плавно 2500 и
    держать ровно ~15 с, потом отпустить. Мост сам ловит обе фазы по оборотам (ждёт до
    max_seconds), опрашивает коррекции обоих рядов, ДМРВ, ДАД, лямбду, пишет CSV и выдаёт вывод
    с планом. hold_seconds - сколько нужно на каждой фазе. max_seconds не больше 55: дольше
    Claude Desktop обрывает вызов. Машину не меняет.
    """
    import csv
    import datetime as dt
    from . import mixture
    t = session.need()
    if _tp20(t):
        raise ToolError("тест смеси идёт по OBD: подключись без protocol='tp20'")
    max_seconds = max(10.0, min(float(max_seconds), 55.0))       # Claude Desktop обрывает вызов на ~60 с
    hold = max(3.0, min(float(hold_seconds), 20.0))
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    driver = getattr(t, "simulate_driver", None)
    if driver is not None:
        driver()                                    # эмулятор: «человек» жмёт педаль по сценарию
    reader = _EngineReader(t)
    pids = [(pid, key) for pid, key in MIX_PIDS if pid in reader.supported]
    have = {key for _, key in pids}
    if not {"rpm", "stft1", "ltft1"} <= have:
        raise ToolError("блок двигателя не отдаёт обороты или коррекции ряда 1 (PID 0C, 06, 07): "
                        "тест смеси по OBD невозможен")
    samples: List[Dict[str, float]] = []
    t0 = clock()
    while clock() - t0 < max_seconds:
        raw = reader.read([pid for pid, _ in pids])
        row: Dict[str, float] = {"t": round(clock() - t0, 2)}
        for pid, key in pids:
            data = raw.get(pid)
            if data is None:
                continue
            if pid == 0x03:
                row[key] = data[0]
                continue
            decoded = obd2.decode_pid(pid, data)
            if decoded is not None:
                row[key] = float(decoded[1])
        samples.append(row)
        if mixture.done(samples, hold):
            break
        pause(0.1)
    folder = session.home / "logs" / LIVE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dt.datetime.now():%Y%m%d_%H%M%S}_mixture.csv"
    cols = ["t"] + [key for _, key in pids]
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["время, с"] + cols[1:] + ["фаза"])
        for r in samples:
            w.writerow([_cell(r.get(c)) for c in cols] + [mixture.phase_of(r.get("rpm"))])
    res = mixture.analyze(samples, hold)
    session.write_journal({"t": time.time(), "kind": "mixture_test", "samples": len(samples),
                           "verdicts": [k for k, _ in res.verdicts]})
    return mixture.render(res) + f"\nКругов опроса: {len(samples)}. Запись: {path}"


@server.tool(annotations=READ)
@_safe
def o2_test(max_seconds: float = 45) -> str:
    """Тест лямбд на отклик и катализатора по задней лямбде (банк 1) - одним вызовом, до 50 с.
    ПЕРЕД вызовом скажи мастеру: мотор прогрет; держи ровно 2500 об/мин ~10 с, потом 3 раза:
    резко брось педаль на 3 с и снова 2500 на 3 с. Мост часто опрашивает обороты, дроссель и
    лямбды адресно одним запросом и разбирает: живая ли передняя (узкополосная - размах и
    частота переключений, широкополосная - λ), как быстро уходит в бедную на отсечке и в
    богатую на газу, ровная ли задняя (повторяет переднюю - катализатор не держит, P0420),
    реагирует ли задняя на отсечку. Пишет CSV, выдаёт вывод и план. Машину не меняет.
    """
    import csv
    import datetime as dt
    from . import o2
    t = session.need()
    if _tp20(t):
        raise ToolError("тест лямбд идёт по OBD: подключись без protocol='tp20'")
    max_seconds = max(15.0, min(float(max_seconds), 50.0))      # Claude Desktop обрывает вызов на ~60 с
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    driver = getattr(t, "simulate_o2_driver", None)
    if driver is not None:
        driver()                                    # эмулятор: «мастер» держит 2500 и бросает педаль
    reader = _EngineReader(t)
    front = next((pid for pid in (0x14, 0x34, 0x24) if pid in reader.supported), None)
    if front is None:
        raise ToolError("блок мотора не отдаёт переднюю лямбду (PID 14, 24 или 34): тест по OBD невозможен")
    wide = front != 0x14
    rear = 0x15 if 0x15 in reader.supported else None
    if 0x05 in reader.supported:
        raw = reader.read([0x05]).get(0x05)
        ect = obd2.decode_pid(0x05, raw)[1] if raw else None
        if ect is not None and ect < 70:
            raise ToolError(f"мотор не прогрет (ОЖ {ect:g} °C): лямбды и катализатор проверяют на прогретом - "
                            "сначала прогрей (можно warmup_test)")
    keys = [(0x0C, "rpm"), (0x11, "tps"), (front, "fl" if wide else "f"), (rear, "r"), (0x03, "fuel")]
    pids = [(pid, key) for pid, key in keys if pid is not None and pid in reader.supported]
    session.keepalive.release_all("тест лямбд")
    rows: List[Dict[str, float]] = []
    t0 = clock()
    while clock() - t0 < max_seconds:
        got = reader.read([pid for pid, _ in pids])
        row: Dict[str, float] = {"t": round(clock() - t0, 3)}
        for pid, key in pids:
            data = got.get(pid)
            if data is None:
                continue
            if pid == 0x03:
                row[key] = float(data[0])
                continue
            decoded = obd2.decode_pid(pid, data)
            if decoded is not None:
                row[key] = float(decoded[1])
        if len(row) > 1:
            rows.append(row)
        if o2.done(rows, wide):
            break
        pause(0.01)
    folder = session.home / "logs" / LIVE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dt.datetime.now():%Y%m%d_%H%M%S}_o2.csv"
    cols = [("t", "время, с"), ("rpm", "обороты"), ("tps", "дроссель, %"),
            ("fl" if wide else "f", "передняя, λ" if wide else "передняя, В"), ("r", "задняя, В"),
            ("fuel", "топливная система")]
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow([title for _, title in cols])
        for r in rows:
            w.writerow([_cell(r.get(k)) for k, _ in cols])
    res = o2.analyze(rows, wide)
    session.write_journal({"t": time.time(), "kind": "o2_test", "samples": len(rows), "wide": wide,
                           "verdicts": [k for k, _ in res.verdicts]})
    tail = f"\nЗамеров: {len(rows)}. Запись: {path}"
    if rear is None:
        tail += "\nЗадняя лямбда (PID 15) блоком не отдаётся - катализатор по ней не оценить."
    return o2.render(res) + tail


MISFIRE_PIDS = [(0x0C, "rpm"), (0x04, "load"), (0x05, "ect")]


def _misfire_cylinders(reader: "_EngineReader") -> List[int]:
    """Какие цилиндры блок двигателя считает: режим 06, MID A2-AD среди поддержанных."""
    payload = reader._one(b"\x06\xA0")
    sup = obd2.supported_mids(payload or b"", 0xA0)
    return [m - 0xA1 for m in sup if m in obd2.MISFIRE_MIDS]


def _misfire_counts(reader: "_EngineReader", cyls: List[int]) -> Tuple[Dict[int, int], Dict[int, int]]:
    from . import misfire
    cur: Dict[int, int] = {}
    avg: Dict[int, int] = {}
    for c in cyls:
        mid = 0xA1 + c
        payload = reader._one(bytes([0x06, mid]))
        now, mean = misfire.counters_from(obd2.decode_mode06(payload or b""), mid)
        if now is not None:
            cur[c] = now
        if mean is not None:
            avg[c] = mean
    return cur, avg


@server.tool(annotations=READ)
@_safe
def misfire_test(max_seconds: float = 50, hold_seconds: float = 10) -> str:
    """Тест пропусков по цилиндрам: холостой и 2500 об/мин в одном разборе - какой цилиндр и когда.
    ПЕРЕД вызовом скажи человеку: мотор прогрет; ~15 с холостой, потом плавно 2500 и держать
    ровно ~15 с, потом отпустить. Мост читает счётчики пропусков, которые блок мотора сам ведёт
    по каждому цилиндру (режим 06, MID A2-AD: за эту поездку и среднее за 10 прошлых), каждые ~2 с,
    и смотрит, где они растут: на ХХ или на 2500. Выдаёт цилиндр, долю пропущенных вспышек и план:
    катушку на соседний цилиндр, свечу, форсунку, компрессию; пара 1-4 / 2-3 - сдвоенная катушка;
    соседние - прокладка ГБЦ; размазано - общие причины (смесь, подсос, топливо, фазы).
    После перестановки катушки - заглушить, завести и вызвать снова: новый пуск обнуляет счётчик
    «за поездку». Только CAN (режим 06 SAE J1979). Машину не меняет; пишет CSV. max_seconds до 55.
    """
    import csv
    import datetime as dt
    from . import misfire
    t = session.need()
    if _tp20(t) or _kline(t) or not t.is_can:
        raise ToolError("счётчики пропусков по цилиндрам (режим 06) мост читает только по CAN: подключись "
                        "обычным connect() (без tp20 / kline). На старой машине пропуски - по кодам P0300-P0312 "
                        "(diagnose) и перестановкой катушек на заведённом моторе.")
    max_seconds = max(10.0, min(float(max_seconds), 55.0))       # Claude Desktop обрывает вызов на ~60 с
    hold = max(3.0, min(float(hold_seconds), 20.0))
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    driver = getattr(t, "simulate_misfire_driver", None)
    if driver is not None:
        driver()                                    # эмулятор: «человек» держит ХХ, потом 2500
    reader = _EngineReader(t)
    if 0x0C not in reader.supported:
        raise ToolError("блок двигателя не отдаёт обороты (PID 0C): фазы теста не поймать")
    cyls = _misfire_cylinders(reader)
    if not cyls:
        raise ToolError("блок двигателя не отдаёт счётчики пропусков по цилиндрам (режим 06, MID A2-AD). "
                        "Пропуски тогда - по кодам P0300-P0312 (diagnose) и стоп-кадру: на каких оборотах записан код.")
    pids = [(pid, key) for pid, key in MISFIRE_PIDS if pid in reader.supported]
    session.keepalive.release_all("тест пропусков")
    samples: List[Dict[str, float]] = []
    t0 = clock()
    cur, avg = _misfire_counts(reader, cyls)
    snaps = [misfire.Snapshot(0.0, cur, avg)]
    while clock() - t0 < max_seconds:
        raw = reader.read([pid for pid, _ in pids])
        row: Dict[str, float] = {"t": round(clock() - t0, 2)}
        for pid, key in pids:
            data = raw.get(pid)
            decoded = obd2.decode_pid(pid, data) if data is not None else None
            if decoded is not None:
                row[key] = float(decoded[1])
        samples.append(row)
        if clock() - t0 - snaps[-1].t >= misfire.SNAP_EVERY:
            cur, avg = _misfire_counts(reader, cyls)
            snaps.append(misfire.Snapshot(round(clock() - t0, 2), cur, avg))
            if misfire.done(samples, hold):
                break
        pause(0.1)
    if samples and snaps[-1].t < samples[-1]["t"]:
        cur, avg = _misfire_counts(reader, cyls)
        snaps.append(misfire.Snapshot(round(clock() - t0, 2), cur, avg))
    folder = session.home / "logs" / LIVE_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{dt.datetime.now():%Y%m%d_%H%M%S}_misfire.csv"
    events = sorted([(r["t"], 0, r) for r in samples] + [(s.t, 1, s) for s in snaps], key=lambda e: (e[0], e[1]))
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["время, с", "обороты", "нагрузка, %", "ОЖ, °C", "фаза"]
                   + [f"пропуски ц{c} (за поездку)" for c in cyls])
        for when, kind, item in events:
            if kind == 0:
                w.writerow([_cell(when), _cell(item.get("rpm")), _cell(item.get("load")), _cell(item.get("ect")),
                            misfire.phase_of(item.get("rpm"))] + [""] * len(cyls))
            else:
                w.writerow([_cell(when), "", "", "", ""] + [_cell(item.cur.get(c)) for c in cyls])
    res = misfire.analyze(samples, snaps, cyls)
    session.write_journal({"t": time.time(), "kind": "misfire_test", "samples": len(samples), "snaps": len(snaps),
                           "verdict": res.verdict, "culprits": res.culprits, "when": res.when})
    return misfire.render(res) + f"\nКругов опроса: {len(samples)}, снимков счётчиков: {len(snaps)}. Запись: {path}"


WARM_PIDS = [(0x05, "ect"), (0x0C, "rpm"), (0x0D, "speed"), (0x0F, "iat"), (0x46, "amb"), (0x5C, "oil"),
             (0x04, "load"), (0x03, "fuel")]


@server.tool(annotations=READ)
@_safe
def warmup_test(minutes: float = 20, period: float = 2.0) -> str:
    """Тест прогрева ФОНОМ: кривая ОЖ, когда открылся термостат и как держит, сколько до рабочей,
    когда включился замкнутый контур по лямбде, ХХ холодного и прогретого, честность датчика ОЖ.
    ПЕРЕД вызовом скажи мастеру: лучше холодный мотор (постоял 4-6+ ч); завести и оставить на ХХ,
    не газовать, печку на минимум, кондиционер выкл (можно и спокойно ехать). Можно вызвать и до
    пуска - мост подождёт, пока заведут (до 1:30). Вызов сразу возвращается; замер идёт до minutes
    (5-40) и сам закончится, когда термостат откроется и 2-3 мин подержит, при перегреве (112 °C -
    СРАЗУ скажи глушить мотор) или если мотор заглушат. Ход и итог - job_status(wait_seconds=45):
    ждёт до 50 с и возвращается раньше, если что-то случилось. Пока идёт, другие инструменты
    работают. Машину не меняет.
    """
    from . import warmup
    t = session.need()
    if _tp20(t):
        raise ToolError("тест прогрева идёт по OBD: подключись без protocol='tp20'")
    _no_job_running()
    minutes = max(5.0, min(float(minutes), 40.0))
    period = max(1.0, min(float(period), 10.0))
    clock = getattr(t, "sim_clock", time.monotonic)
    pause = getattr(t, "sim_sleep", time.sleep)
    prep = getattr(t, "simulate_warmup", None)
    if prep is not None:
        prep()                                     # эмулятор: мотор только что завели с холодного
    reader = _EngineReader(t)
    if 0x05 not in reader.supported:
        raise ToolError("блок двигателя не отдаёт температуру ОЖ (PID 05): по OBD тест прогрева невозможен - "
                        "смотри данные блока по марке")
    pids = [(pid, key) for pid, key in WARM_PIDS if pid in reader.supported]

    def read() -> Dict[str, float]:
        raw = reader.read([pid for pid, _ in pids])
        row: Dict[str, float] = {}
        for pid, key in pids:
            data = raw.get(pid)
            if data is None:
                continue
            if pid == 0x03:
                row[key] = float(data[0])
                continue
            decoded = obd2.decode_pid(pid, data)
            if decoded is not None:
                row[key] = float(decoded[1])
        return row

    first = read()
    if first.get("ect") is None:
        raise ToolError("блок мотора не ответил температурой ОЖ: зажигание включено?")
    import datetime as dt
    path = session.home / "logs" / LIVE_DIR / f"{dt.datetime.now():%Y%m%d_%H%M%S}_warmup.csv"
    session.keepalive.release_all("тест прогрева")
    job = warmup.WarmupJob(read, session.io, clock, pause, period, minutes * 60, path,
                           alive=lambda: session.transport is t,
                           paused=lambda: session.capture is not None and session.capture.active,
                           first=first, journal=session.write_journal)
    session.job = job
    job.start()
    air = first.get("amb", first.get("iat"))
    rpm = first.get("rpm")
    lines = [f"Тест прогрева пошёл фоном (до {minutes:g} мин, замер раз в {period:g} с): ОЖ сейчас {first['ect']:g} °C"
             + (f", воздух {air:g} °C" if air is not None else "")
             + (f", {rpm:.0f} об/мин" if rpm is not None else "") + "."]
    if rpm is not None and rpm < warmup.RUN_RPM:
        lines.append("Мотор не заведён - пусть заводит, жду до 1:30.")
    if first["ect"] >= warmup.STUCK_REG:
        lines.append("Мотор уже тёплый: увижу, как термостат держит, но не как открывается - для этого холодный пуск.")
    lines.append("Скажи мастеру: ХХ, не газовать, печка на минимум. Ход и итог - job_status(wait_seconds=45); "
                 f"при {warmup.OVERHEAT:g} °C тест остановится - тогда сразу глушить мотор.")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe(lock=False)
def job_status(wait_seconds: float = 45, stop: bool = False) -> str:
    """Ход или итог фонового замера (warmup_test, live_record дольше 50 с).
    wait_seconds: подождать до 50 с - вернётся раньше, если замер закончился или что-то
    случилось (термостат открылся, температура подошла к перегреву). stop=True - остановить
    и показать итог по тому, что успели записать.
    """
    job = session.job
    if job is None:
        return "Фоновых замеров нет: их запускают warmup_test() и live_record(seconds > 50)."
    if stop:
        job.stop()
        return job.status()
    if job.active and wait_seconds:
        job.wait(float(wait_seconds))
    return job.status()


REPORT_CSS = """body{font:15px/1.5 'Segoe UI',Arial,sans-serif;color:#1d232a;max-width:760px;margin:24px auto;padding:0 18px}
header{display:flex;align-items:center;gap:10px;font-weight:700;margin-bottom:24px}header svg{width:36px;height:36px}
h1{font-size:22px;margin:0 0 4px}.muted{color:#66707a;font-size:13px}table{border-collapse:collapse;width:100%;margin:8px 0}
td{border-bottom:1px solid #e3e7eb;padding:6px 4px;vertical-align:top}td:first-child{color:#66707a;width:34%}
h2{font-size:16px;margin:22px 0 6px;border-bottom:2px solid #007963;padding-bottom:3px}
pre{white-space:pre-wrap;font:14px/1.5 'Segoe UI',Arial,sans-serif;margin:0}.sign{margin-top:40px;display:flex;gap:40px}
.sign div{flex:1;border-top:1px solid #1d232a;padding-top:4px;font-size:13px;color:#66707a}
@media print{body{margin:0}}"""


_VISIT_LABELS = {
    "battery_test": "АКБ, стартер и зарядка", "mixture_test": "тест топливной смеси",
    "o2_test": "лямбда-зонды и катализатор", "misfire_test": "пропуски по цилиндрам",
    "warmup_test": "прогрев и термостат", "ve_test": "наполнение (объёмный КПД)",
    "diesel_test": "дизель: рампа и наддув", "diagnose": "компьютерный разбор по кодам",
}
_VISIT_DANGER = {"procedure_run": "сервисная функция", "clear_dtcs": "сброс кодов",
                 "uds_change": "запись параметра", "can_send": "команда в шину"}


def _visit_summary(path):
    """Из журнала сессии: ([что сделали], [что осталось по плану], итог-минуты). Для листа клиента."""
    done, plan, plan_min, found = [], [], 0, ""
    if path is None or path.is_symlink() or not path.is_file():
        return done, plan, plan_min
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        kind = e.get("kind", "")
        if kind in _VISIT_LABELS:
            label = _VISIT_LABELS[kind]
            extra = f" - {e['text']}" if e.get("text") else ""
            if label not in [d.split(" -")[0] for d in done]:
                done.append(label + extra)
        elif kind == "danger" and e.get("tool") in _VISIT_DANGER:
            d = _VISIT_DANGER[e["tool"]] + (f" ({e.get('name')})" if e.get("name") else "")
            if d not in done:
                done.append(d)
        elif kind == "plan":
            steps = e.get("steps", []) or []
            plan = [st[0] for st in steps]
            plan_min = sum(int(st[1]) for st in steps)
    return done, plan, plan_min


@server.tool(annotations=READ)
@_safe(lock=False)
def vasya_report(name: str = "", module: str = "", report_text: str = "") -> str:
    """Разобрать текстовый отчёт ВАСИ Диагност или VCDS без подключения к адаптеру.

    Показать по блокам номера железа и ПО, ошибки и сохранённые параметры стоп-кадра.
    По умолчанию ищет последний текстовый отчёт в стандартных папках сканера и logs/vasya.
    name: имя файла .txt из этих папок. report_text: текст отчёта, вставленный в чат.
    module: адрес блока (01 — двигатель, 02 — коробка), пусто — все.
    """
    from .vasya import read_report
    return read_report(session.home, name, module, report_text)


@server.tool(annotations=READ)
@_safe(lock=False)
def snapshot_list(query: str = "", limit: int = 20) -> str:
    """Найти сохранённые диагностики по VIN или его части, жалобе, дате в имени (ГГГГММДД) и коду. Работает без адаптера."""
    rows, skipped = history.listing(session.home / "logs" / "diag", query, limit)
    lines = [f"{r['name']} · {r['date']} · VIN …{r['vin'] or '?'} · {r['stage']} · "
             f"{', '.join(r['codes']) or 'без кодов'} · {r['symptoms']}" for r in rows]
    if not lines:
        lines.append("Снимки не найдены.")
    if skipped:
        lines.append(f"Нечитаемых файлов пропущено: {skipped}.")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe(lock=False)
def snapshot_review(name: str, before: str = "") -> str:
    """Открыть прошлый замер без машины. Показывает коды, живые данные и сохранённый стоп-кадр.
    Передай before для сравнения кодов и общих датчиков двух снимков одной машины."""
    folder = session.home / "logs" / "diag"
    snap = history.read(folder, name)
    if before.strip():
        if before.strip().removesuffix(".json") == name.strip().removesuffix(".json"):
            raise ValueError("выбери два разных снимка")
        return history.comparison(history.read(folder, before), snap)
    lines = [f"Снимок {name} · {snap.stage}", snap.symptoms]
    for label, codes in (("Сохранённые", snap.stored), ("Ожидающие", snap.pending)):
        lines.append(label + ": " + (", ".join(dtc_text.with_text(c) for c in codes) or "нет"))
    for pid, (label, unit, _) in obd2.PIDS.items():
        value = snap.get(pid)
        if value is not None:
            lines.append(f"{label}: {value:g} {unit}")
    if snap.freeze_code or snap.freeze:
        from .diagnose import freeze_text
        lines.append(freeze_text(snap))
    return "\n".join(line for line in lines if line)


@server.tool(annotations=LOCAL_WRITE)
@_safe
def report(findings: str, title: str = "Лист диагностики", service: str = "", customer: str = "",
           snapshot: str = "") -> str:
    """Лист диагностики для клиента: аккуратная страница (HTML, печатается в PDF из браузера)
    в logs/reports. Данные машины (VIN, коды с расшифровкой, ключевые замеры) мост берёт из
    последнего снимка текущего подключения. Для прошлого визита укажи snapshot из snapshot_list.
    findings - твой вывод для клиента простыми
    словами: что нашли, причина, что сделать и в каком порядке. service/customer - по желанию."""
    path = _report_file(findings, title, service, customer, snapshot)
    return (f"Лист готов: {path}\nОткрыть двойным щелчком, печать в PDF - Ctrl+P, "
            f"принтер «Microsoft Print to PDF».")


def _report_file(findings: str, title: str, service: str, customer: str, snapshot: str) -> Path:
    import datetime as dt
    import html
    from uuid import uuid4
    folder = session.home / "logs" / "diag"
    name = snapshot.strip() or session.last_snapshot
    if not name and session.transport is None and any(folder.glob("*.json")):
        raise ValueError("выбери снимок из snapshot_list и передай его в report(snapshot=...)")
    snap = history.read(folder, name) if name else None
    esc = html.escape
    now = dt.datetime.now()
    rows = [("Лист составлен", now.strftime("%d.%m.%Y %H:%M"))]
    if customer.strip():
        rows.append(("Клиент", customer.strip()))
    codes: List[str] = []
    if snap is not None:
        rows.append(("Дата замера", dt.datetime.fromtimestamp(snap.ts).strftime("%d.%m.%Y %H:%M:%S")))
        brand_name, _ = obd2.brand_from_vin(snap.vin)
        rows += [("Автомобиль", brand_name if snap.vin else "—"), ("VIN", snap.vin or "не прочитан")]
        codes = [dtc_text.with_text(c) + (" (ожидающий)" if c in snap.pending and c not in snap.stored else "")
                 for c in sorted(set(snap.stored + snap.pending))]
        for pid, name, unit in ((0x05, "Температура двигателя", "°C"), (0x42, "Напряжение бортсети", "В")):
            v = snap.get(pid)
            if v is not None:
                rows.append((name, f"{v:g} {unit}"))
    table = "".join(f"<tr><td>{esc(a)}</td><td>{esc(str(b))}</td></tr>" for a, b in rows)
    codes_html = "".join(f"<li>{esc(c)}</li>" for c in codes) or "<li>сохранённых кодов нет</li>"
    if snap is None:
        codes_html = "<li>Данные о кодах не записаны</li>"
    journal = session.journal_path if not snapshot.strip() else None
    if snap and isinstance(snap.visit, str) and re.fullmatch(r"[\w-]+\.jsonl", snap.visit):
        journal = session.home / "logs" / "sessions" / snap.visit
    done, plan, plan_min = _visit_summary(journal)
    visit = ""
    if done:
        visit += "<h2>Что сделали на диагностике</h2><ul>" + "".join(
            f"<li>{esc(d)}</li>" for d in done) + "</ul>"
    if plan:
        tail = f" Если неисправность ещё не устранена, на это нужно ориентировочно ~{plan_min} мин работы." if plan_min else ""
        visit += "<h2>Что осталось проверить</h2><ul>" + "".join(
            f"<li>{esc(st)}</li>" for st in plan[:6]) + "</ul>" + (f"<div class='muted'>{esc(tail.strip())}</div>" if tail else "")
    mark = _MARK.decode("utf-8")
    page = (f"<!DOCTYPE html><html lang='ru'><head><meta charset='utf-8'><title>{esc(title)}</title>"
            f"<style>{REPORT_CSS}</style></head><body><header>{mark} Газик Диагност</header><h1>{esc(title)}</h1>"
            f"<div class='muted'>{esc(service.strip() or 'Автосервис')} · Газик Диагност {__version__}</div>"
            f"<h2>Автомобиль</h2><table>{table}</table><h2>Коды неисправностей</h2><ul>{codes_html}</ul>"
            f"{visit}"
            f"<h2>Заключение и рекомендации</h2><pre>{esc(findings.strip())}</pre>"
            f"<div class='sign'><div>Мастер-диагност</div><div>Клиент</div></div></body></html>")
    out = session.home / "logs" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{now:%Y%m%d_%H%M%S}_{uuid4().hex[:12]}.html"
    path.write_text(page, "utf-8")
    return path


class FullCheckJob(Job):
    """full_check фоном: по Bluetooth (Сканматик BT) и на больших машинах проверка идёт дольше
    60 с, а Claude обрывает вызов. Быстрая проверка вернётся сразу, долгая - через job_status."""

    kind, title = "full_check", "полная проверка"

    def __init__(self, symptoms: str, brand: str) -> None:
        super().__init__()
        self.symptoms, self.brand = symptoms, brand
        self.stage = "подключение"
        self.parts: List[str] = []
        self.text = ""

    def run(self) -> None:
        try:
            self.text = _full_check_run(self.symptoms, self.brand, self)
        except (ToolError, TransportError, NoResponse) as exc:
            self.text = "\n\n".join(self.parts + [f"ОШИБКА: {exc}"])

    def progress(self) -> str:
        done = "; ".join(p.split("\n", 1)[0].strip("= ") for p in self.parts) or "пока ничего"
        return (f"Полная проверка идёт {mmss(time.time() - self.started)}: сейчас - {self.stage}. "
                f"Готово: {done}.")

    def result(self) -> str:
        return self.text or "\n\n".join(self.parts) or "полная проверка: итога нет"


def _full_check_run(symptoms: str, brand: str, job: Optional["FullCheckJob"] = None) -> str:
    started = time.monotonic()
    parts: List[str] = job.parts if job is not None else []

    def stage(text: str) -> None:
        if job is not None:
            if job.stop_event.is_set():
                raise ToolError("проверку остановили")
            job.stage = text
            session.activity.progress(job, text)

    if session.transport is None:
        stage("подключение к адаптеру")
        conn = connect(auto_check="no")
        if not conn.startswith("Подключено"):
            return conn
        parts.append(conn)
    t = session.need()
    if _tp20(t):
        stage("ошибки всех блоков (TP2.0)")
        parts.append("== Ошибки всех блоков (старый VAG, TP2.0) ==\n" + read_dtcs("vag", "all"))
    else:
        stage("VIN, коды и готовность по OBD")
        scan_result = locked(session.io, lambda: _obd_scan(session.need()), IO_WAIT)
        if scan_result is BUSY:
            raise ToolError(_busy_text())
        scan, basics = scan_result
        parts.append("== Машина и общий OBD ==\n" + scan)
        found = re.search(r"словарь марки: ([\w-]+)\)", scan)
        brand = brand.strip() or (found.group(1) if found else "")
        if _kline(t):
            parts.append("== Блоки ==\nK-line: блоки по словарю не опрашиваются, только адресом KWP.")
        elif brand:
            stage(f"ошибки всех блоков ({brand})")
            parts.append(f"== Ошибки всех блоков ({brand}) ==\n" + read_dtcs(brand, "all"))
        else:
            parts.append("== Ошибки блоков ==\nМарка по VIN не определилась: укажи brand, "
                         "или найди блоки без словаря - find_modules().")
        stage("живые данные и разбор")
        report = locked(session.io, lambda: _diagnose(symptoms, "idle", "", basics), IO_WAIT)
        if report is BUSY:
            raise ToolError(_busy_text())
        parts.append("== Разбор ==\n" + report)
    parts.append(f"(проверка заняла {time.monotonic() - started:.0f} с)")
    return "\n\n".join(parts)


@server.tool(annotations=READ)
@_safe(lock=False)
def full_check(symptoms: str = "", brand: str = "") -> str:
    """Вся проверка машины одним вызовом (только чтение): подключиться, если ещё нет
    (адаптер мост найдёт сам), VIN и марка, коды и готовность по OBD, ошибки всех блоков
    по словарю марки, живые данные и разбор: вероятная причина и кратчайший план.
    Начинай работу с машиной с него. symptoms - жалоба клиента своими словами.
    brand - словарь марки, если по VIN не определилась (vag, hyundai-kia, renault, toyota,
    lada, china). Идёт 20-60 с; если дольше (Bluetooth, много блоков) - через 45 с вернёт ход
    проверки, итог - job_status(wait_seconds=45)."""
    job = session.job
    if job is not None and job.active:
        if not isinstance(job, FullCheckJob):
            return (f"Сейчас идёт фоновый замер ({job.title}): дождись итога job_status() "
                    f"или останови job_status(stop=True).")
    else:
        job = FullCheckJob(symptoms, brand)
        session.job = job
        job.start()
    job.wait(45)
    if job.finished.is_set():
        return job.status()
    return job.progress() + "\nПроверка продолжается в фоне: итог покажет job_status(wait_seconds=45)."


@server.tool(annotations=READ)
@_safe
def first_contact(brand: str = "") -> str:
    """Первое подключение: проверить всю цепочку машина - адаптер - ноут - мост по шагам.
    Только чтение. Вызывай первым на новом адаптере (J2534, ELM327) или незнакомой машине.
    1) какие адаптеры видит ноут, подходит ли драйвер J2534 по разрядности;
    2) подключение: адаптер, версии драйвера, напряжение;
    3) OBD двигателя: VIN, марка, коды;
    4) блоки марки по словарю - кто отвечает;
    5) сырая шина 3 с - виден ли обмен блоков или разъём за шлюзом;
    6) итог: что работает, что нет и что сделать. Идёт 20-60 с.
    """
    from . import bus
    from .transports import j2534
    started = time.monotonic()
    out = [f"ПЕРВОЕ ПОДКЛЮЧЕНИЕ (мост {__version__})"]
    works: List[str] = []
    fails: List[str] = []
    # 1. что видит ноут
    devices = j2534.list_devices()
    for d in devices:
        if d["usable"]:
            via = f", мост ходит к нему через {d['dll_bits']}-битного помощника" if d.get("helper") else ""
            out.append(f"1. J2534 '{d['name']}' ({d['vendor']}): драйвер подходит ({d['dll_bits']} бит{via})")
        else:
            out.append(f"1. J2534 '{d['name']}' ({d['vendor']}): драйвер {d['dll_bits']} бит, мост "
                       f"{j2534.python_bits()} бит - " +
                       (extras_note() or "помощнику нужен Python той же разрядности: запусти SETUP.bat ещё раз"))
            fails.append("драйвер J2534 другой разрядности")
    if not devices:
        out.append("1. J2534 не найден: поставь драйвер адаптера с сайта производителя, потом "
                   "SETUP.bat ещё раз (он подстроит мост под драйвер) и перезапусти Claude")
    # 2. подключение
    if session.transport is None:
        conn = connect(auto_check="no")
        out.append("2. " + conn.splitlines()[0])
        if not conn.startswith("Подключено"):
            fails.append("подключение")
            out.append("ИТОГ: до машины не дошли. " + ("; ".join(fails) + "."))
            return "\n".join(out)
    t = session.need()
    volts = t.voltage()
    out.append(f"2. Подключено: {t.describe()}; напряжение {volts if volts is not None else '?'} В")
    works.append("адаптер")
    if volts is not None and volts < 12.0:
        out.append("   напряжение низкое: на время работы поставь зарядное")
    # 3. OBD
    brand = brand.strip()
    if _tp20(t):
        out.append("3. Режим TP2.0 (старый VAG): общий OBD не проверяю")
    else:
        scan = obd_scan()
        rows = scan.splitlines()
        head = [ln for ln in rows if ln.startswith(("VIN", "Блоки, отвечающие"))]
        codes = [ln.strip() for ln in rows if re.match(r"\s+[PCBU][0-9A-F]{4}", ln)]
        head.append("коды: " + ("; ".join(dict.fromkeys(codes[:4])) if codes else "нет"))
        out += (["3. " + head[0]] + [f"   {ln}" for ln in head[1:]]) if rows else ["3. OBD не ответил"]
        if "Блоки, отвечающие на OBD" in scan or "VIN:" in scan:
            works.append("OBD двигателя")
        else:
            fails.append("OBD двигателя")
        found = re.search(r"словарь марки: ([\w-]+)\)", scan)
        brand = brand or (found.group(1) if found else "")
    # 4. блоки марки
    if _kline(t):
        out.append("4. K-line: блоки по словарю не опрашиваю")
    elif brand:
        modules = scan_modules(brand)
        first = modules.splitlines()[0] if modules else ""
        out.append(f"4. Блоки ({brand}): {first}")
        m = re.search(r"ответили: (\d+)", first)
        (works if m and int(m.group(1)) > 0 else fails).append(f"блоки марки {brand}")
    else:
        out.append("4. Марка не определилась: блоки ищи find_modules() (или укажи brand)")
    # 5. сырая шина
    if t.is_can and not (_tp20(t) or _kline(t)) and getattr(t, "kind", "") != "doip":
        frames: List[Tuple[float, int, bytes]] = []
        session.keepalive.release_all("проверка сырой шины")
        try:
            note = t.listen(3.0, lambda ts, cid, data: frames.append((ts, cid, bytes(data))), None)
        except TransportError as exc:
            note, frames = f"не вышло: {exc}", []
        ids = {f[1] for f in frames}
        diag = {i for i in ids if 0x7DF <= i <= 0x7EF or i > 0x7FF and (i >> 16) in (0x18DA, 0x18DB)}
        if ids - diag:
            out.append(f"5. Сырая шина: {len(frames)} кадров за 3 с, ID {len(ids)} - обмен блоков виден, "
                       "can_listen сможет искать сигналы")
            works.append("сырая шина")
        else:
            out.append("5. Сырая шина: обмена блоков не видно (" + (note or "кадров нет") + ") - разъём "
                       "OBD за шлюзом или блоки молчат: доступна только диагностика")
        if note and ids - diag:
            out.append("   " + note)
    out.append(f"ИТОГ: работает - {', '.join(works) or 'ничего'}"
               + (f"; не работает - {', '.join(fails)}" if fails else "")
               + f". Проверка заняла {time.monotonic() - started:.0f} с.")
    if works and not fails:
        out.append("Дальше: full_check(symptoms) - проверка машины; can_listen - сырая шина.")
    return "\n".join(out)


def _snapshot_pids(t: Transport) -> Dict[int, bytes]:
    """На CAN читаем до шести PID за круг. Недостающие читаем прежним способом."""
    out: Dict[int, bytes] = {}
    if t.is_can:
        for i in range(0, len(DIAG_PIDS), 6):
            batch = DIAG_PIDS[i:i + 6]
            try:
                replies = _obd(t, bytes([1, *batch]), 0.4)
            except TransportError:
                break
            engine = next((p for addr, p in replies if addr == 0x7E8), None)
            values = obd2.parse_multi_pid(engine, batch)
            if not values:
                break
            out.update(values)
            if len(values) == 1:
                break
    for pid in DIAG_PIDS:
        if pid not in out:
            replies = _pid_per_ecu(t, pid)
            if replies:
                out[pid] = replies[0][1]
    return out


def _mode06(t: Transport, snap) -> None:
    """Режим 06 целиком: результаты самопроверок ЭБУ (катализатор, лямбды, EGR, EVAP, VVT,
    пропуски по цилиндрам...) с пределами, которые задал сам производитель."""
    per_ecu: Dict[int, List[int]] = {}
    go_on = True
    for base in obd2.MID_BASES:
        if not go_on and base != 0xA0:              # нет списка - всё равно спросим пропуски
            continue
        go_on = False
        for ecu, payload in _obd(t, bytes([0x06, base]), 0.4):
            sup = obd2.supported_mids(payload, base)
            go_on = go_on or (base + 0x20) in sup
            have = per_ecu.setdefault(ecu, [])
            have += [m for m in sup if m % 0x20 and m != 0xA1 and m not in have]
    budget = 64
    for ecu in sorted(per_ecu):
        tx = obd2.physical_tx(ecu)
        for mid in per_ecu[ecu]:
            if budget <= 0:
                return
            budget -= 1
            req = bytes([0x06, mid])
            payload = b""
            if tx is not None:
                try:
                    payload = t.request(tx, ecu, req, 0.5)
                except (NoResponse, TransportError):
                    payload = b""
            else:
                payload = next((p for cid, p in _obd(t, req, 0.4) if cid == ecu), b"")
            recs = [r for r in obd2.decode_mode06(payload) if r[0] == mid]
            if mid in obd2.MISFIRE_MIDS:
                vals = {tid: val for _m, tid, _u, val, _lo, _hi in recs}
                cyl = str(mid - 0xA1)
                if cyl not in snap.misfires and (obd2.MISFIRE_CYCLE in vals or obd2.MISFIRE_EWMA in vals):
                    snap.misfires[cyl] = [vals.get(obd2.MISFIRE_CYCLE, 0), vals.get(obd2.MISFIRE_EWMA, 0)]
            else:
                snap.selftests += [[ecu, *r] for r in recs]


@server.tool(annotations=READ)
@_safe
def diagnose(symptoms: str = "", stage: str = "idle", compare_with: str = "") -> str:
    """Разбор неисправности по общему OBD-II (любая марка): коды, живые данные и
    симптомы -> вероятные причины и кратчайший план проверок. Только чтение.

    symptoms: что говорит человек ('троит на холодную', 'не тянет').
    stage: 'idle' - прогретый ХХ; '2500' - человек держит 2500 об/мин (второй снимок
           отличает подсос от недолива топлива); 'off' - зажигание, двигатель заглушен.
    compare_with: имя прошлого снимка (печатается в ответе) - сравнение «до/после ремонта»
           или ХХ против 2500.
    Сам читает и режим 06 - самопроверки, которые ЭБУ прогнал с пределами производителя
    (катализатор, лямбды, EGR, EVAP, фазы, пропуски по цилиндрам): «не прошла» - сильный довод.
    Коды других блоков (ABS, коробка...) этот разбор не видит: добавь их через
    read_dtcs марки и учти сам. Итог для человека: причина + план, коротко.
    """
    return _diagnose(symptoms, stage, compare_with)


def _diagnose(symptoms: str, stage: str, compare_with: str, basics: Optional[_ObdBasics] = None) -> str:
    from . import diagnose as dg

    t = session.need()
    stage = stage.strip() or "idle"
    if stage not in ("idle", "2500", "off"):
        raise ValueError("режим снимка: idle, 2500 или off")
    snap = dg.Snapshot(ts=time.time(), stage=stage, symptoms=symptoms,
                       visit=session.journal_path.name if session.journal_path else "")
    if basics is not None and basics.visit != session.journal_path:
        raise ToolError("адаптер переподключили во время проверки")
    vin = (basics.vin if basics is not None else None) or session.vin
    if not vin:
        vin = obd2.decode_vin([p for _, p in _obd(t, b"\x09\x02", 2.0)], t.is_can)
        if vin:
            session.vin = vin
    snap.vin = vin or ""
    for mode, target in ((0x03, snap.stored), (0x07, snap.pending)):
        if basics is not None and mode in basics.codes:
            target.extend(basics.codes[mode])
            continue
        for _, payload in _obd(t, bytes([mode])):
            target += [c for c in obd2.decode_dtc_payload(payload, t.is_can) if c not in target]
    for pid, data in _snapshot_pids(t).items():
        if pid == 0x03:
            snap.fuel_status = data[0]
            continue
        decoded = obd2.decode_pid(pid, data)
        if decoded is not None:
            snap.live[f"{pid:02X}"] = float(decoded[1])
    if snap.stored:
        frames = [(cid, p) for cid, p in _obd(t, b"\x02\x02\x00", 0.4)
                  if len(p) >= 5 and p.startswith(b"\x42\x02\x00") and p[3:5] != b"\x00\x00"]
        if frames:
            ecu, payload = min(frames, key=lambda answer: (answer[0] != 0x7E8, answer[0]))
            snap.freeze_code = dtc2_to_sae(payload[3], payload[4])
            snap.freeze_ecu = ecu if t.is_can else None
            for pid in (0x0C, 0x04, 0x05, 0x06, 0x07, 0x0D, 0x0B):
                prefix = bytes([0x42, pid, 0x00])
                for cid, payload in _obd(t, bytes([0x02, pid, 0x00]), 0.4):
                    if cid == ecu and payload.startswith(prefix):
                        decoded = obd2.decode_pid(pid, payload[3:])
                        if decoded is not None:
                            snap.freeze[f"{pid:02X}"] = float(decoded[1])
                            break
    if t.is_can:                                         # режим 06: самопроверки ЭБУ
        _mode06(t, snap)
    for index in range(6):                               # датчик кислорода во времени
        replies = _pid_per_ecu(t, 0x14)
        if not replies:
            break
        snap.o2_samples.append(round(replies[0][1][0] / 200, 3))
        if index < 5:
            session.keepalive.sleep(0.3)
    folder = session.home / "logs" / "diag"
    other = None
    if compare_with.strip():
        other = history.read(folder, compare_with)
        history.same_vehicle(other, snap)
    saved = snap.save(folder)
    session.last_snapshot = saved.stem
    before = other if other is not None and other.stage == snap.stage else None
    report = dg.analyze(snap, other if before is None else None)
    session.write_journal({"t": time.time(), "kind": "diagnose", "symptoms": symptoms, "stage": snap.stage,
                           "codes": snap.stored + snap.pending, "causes": [[k, pts] for k, pts, _ in report.causes]})
    if session.vin:
        from . import experience
        experience.add_case(session.home, session.vin, symptoms, snap.stored + snap.pending)
    return (dg.render(snap, report, before) + f"\nСнимок сохранён: {saved.stem}\n" + _volts(t)
            + "\nДальше: next_step() - мост сам скажет, какой тест следующий.")


# ============================ блоки конкретной марки ==============================
def _ident_extra(t: Transport, m: Module, requests: List[bytes], timeout: float) -> Optional[str]:
    """Опознание запросами марки (например Toyota KWP 1A 88 01): текст из ответа или None."""
    for req in requests:
        try:
            resp = t.request(m.tx, m.rx, req, max(timeout, 0.3))
        except NoResponse:
            continue
        if parse_response(req, resp).ok:
            data = resp[len(req):]
            runs = re.findall(rb"[\x20-\x7E]{4,}", data)
            text = " | ".join(r.decode("ascii").strip() for r in runs if r.strip())
            if not text and len(data) == 4:             # GM: номер детали числом в 4 байтах
                return f"номер детали {int.from_bytes(data, 'big')}"
            return text or hexs(data)
    return None


def _ident(t: Transport, m: Module, timeout: float,
           extra: Optional[List[bytes]] = None) -> Optional[str]:
    """Опознать блок. None - блок молчит."""
    if _tp20(t):
        try:
            resp = t.request(int(m.addr, 16), 0, tp20.IDENT, timeout)
        except (NoResponse, tp20.Tp20Silent):
            return None
        if resp[:2] == b"\x5A\x9B":
            return tp20.decode_ident(resp)
        return f"отвечает, но себя не называет ({parse_response(tp20.IDENT, resp).describe()})"
    try:
        resp = t.request(m.tx, m.rx, b"\x22\xF1\x87", timeout)
    except NoResponse:
        return None
    res = parse_response(b"\x22\xF1\x87", resp)
    if not res.ok:
        other = _ident_extra(t, m, extra or [], timeout)
        if other:
            return other
        return f"отвечает, но номер запчасти не отдаёт ({res.describe()})"
    parts = [decode_text(resp[3:])]
    for did in (0xF197, 0xF189):
        req = bytes([0x22, did >> 8, did & 0xFF])
        try:
            r = t.request(m.tx, m.rx, req, max(timeout, 0.3))
        except NoResponse:
            continue
        if parse_response(req, r).ok:
            prefix = "ПО " if did == 0xF189 else ""
            parts.append(prefix + decode_text(r[3:]))
    return ", ".join(p for p in parts if p)


def _read_identity(t: Transport, m: Module, timeout: float = 0.6) -> Dict[str, str]:
    """Паспорт блока для подбора процедур: поставщик и номера (стандартные DID F187-F197).
    Только чтение, что блок отдаст. {} - блок молчит или это TP2.0."""
    from . import service_match as sm
    if _tp20(t):
        return {}
    out: Dict[str, str] = {}
    oem_refusal = None
    for did, key in sm.IDENT_DIDS.items():
        req = bytes([0x22, did >> 8, did & 0xFF])
        try:
            resp = t.request(m.tx, m.rx, req, timeout)
        except NoResponse:
            continue
        # Два независимых запроса номера блока подтвердили отказ всего сервиса в этой сессии.
        if did == 0xF187 and resp in (b"\x7f\x22\x11", b"\x7f\x22\x7f"):
            oem_refusal = resp
        if did == 0xF192 and oem_refusal is not None and resp == oem_refusal:
            break
        if resp.startswith(b"\x62" + req[1:]):
            txt = decode_text(resp[3:]).strip()
            if txt:
                out[key] = txt
    return out


_SYSTEM_WORDS = {
    "epb": ["parking", "epb", "стоян", "ручник"],
    "dpf": ["dpf", "сажев", "particulate", "gpf"],
    "throttle": ["throttle", "дроссел"],
    "injector": ["inject", "форсун"],
    "adapt_reset": ["adapt", "адапт"],
    "service_reset": ["service", "сервис", "oil", "масл"],
}


@server.tool(annotations=READ)
@_safe
def service_find(system: str, module: str = "", brand: str = "") -> str:
    """Найти записанную сервисную функцию (EPB «развести колодки», сброс сервиса, дроссель...) для
    ТАКОГО ЖЕ блока, что стоит на машине - даже если марки нет в словаре и сканеры её «не умеют».

    Зачем: редкая машина (китаец и т.п.) почти всегда ставит покупной блок Bosch / TRW-ZF /
    Continental / Mando, который уже записан на обычной марке. Мост читает паспорт блока (номер
    у поставщика, UDS F192) и ищет процедуру по железу, а не по шильдику марки.

    system: вид функции - epb (стояночный тормоз), dpf, throttle, injector, adapt_reset, service_reset -
            или жалоба своими словами: «развести колодки», «не идёт регенерация сажевого» - мост поймёт сам.
    module: адрес блока '7A0:7A8' из scan_modules (обязателен, если марки нет в словаре).
    brand:  марка машины; пусто - определю по VIN.
    Для EPB у VAG по CAN/UDS сначала проверяется отдельный блок 53, затем ABS 03.
    Если доступные полные номера или версии EPB различаются, запись показывается справочно.

    Для EPB открой план выбранной записи через procedure_check, сверь паспорт и направление.
    Для каждого движения на стоящей машине требуется отдельное подтверждение мастера.
    Мост НЕ придумывает команды блоку сам - показывает только реально записанную процедуру.
    """
    return _find_service(system, module, brand)


def _find_service(system: str, module: str = "", brand: str = "",
                  procedures: Optional[List[Dict]] = None) -> str:
    from . import service_match as sm
    kind = system.lower().strip()
    understood = ""
    if kind not in procs.KINDS:
        kind = procs.guess_kind(system)
        if not kind:
            names = "; ".join(f"{k} - {v['title'].split(':')[0].lower()}" for k, v in procs.KINDS.items())
            return (f"Не понял, какая сервисная функция нужна: «{system}». Скажи иначе («развести колодки», "
                    f"«регенерация сажевого», «обучить дроссель») или выбери: {names}.")
        understood = f"Понял как: {procs.KINDS[kind]['title'].lower()} ({kind}).\n"
    t = session.need()
    vin = session.vin
    if not vin and not brand.strip() and not module.strip() and not _tp20(t) and not _kline(t):
        vin = obd2.decode_vin([p for _, p in _obd(t, bytes([9, 2]), 2.0)], t.is_can)
        if vin:
            session.vin = vin
    folder = brand.strip().lower() or (obd2.brand_from_vin(vin)[1] if vin else "")
    try:
        table = session.table(folder)
    except BrandError:
        table = BrandTable(folder or "custom", [], None)
    targets: List[Module] = []
    if module.strip():
        targets = [table.find(module)]
    else:
        syn = _SYSTEM_WORDS.get(kind, [kind])
        targets = [m for m in table.modules if any(w in (m.key + " " + m.name).lower() for w in syn)]
        if kind == "epb" and folder == "vag":
            targets += [m for m in table.modules if m.addr == "03" and m not in targets]
        if not targets:
            return understood + (f"Не знаю, какой блок на этой машине отвечает за «{kind}». Укажи адрес: "
                                 f"service_find(system='{kind}', module='7A0:7A8') - адрес возьми из scan_modules.")
    best: List[Dict] = []
    seen_fp: Optional[Dict[str, str]] = None
    direction = sm.epb_direction(system) if kind == "epb" else ""
    requested = direction if direction in ("open", "close") else ""
    selected: Optional[Module] = None
    for m in targets:
        ids = _read_identity(t, m)
        if not ids:
            continue
        fp = sm.fingerprint(ids)
        if not (fp.get("supplier_hw") or fp.get("supplier")):
            continue
        seen_fp = seen_fp or fp
        if procedures is None:
            procedures = sm._procedures(session.home)
        found = [x for x in sm.match(session.home, fp, kind=kind, direction=requested, procedures=procedures)
                 if x["score"] >= sm.SHOW_MIN]          # совпал только поставщик - не предлагаем
        if found:
            if not best or found[0]["score"] > best[0]["score"]:
                best, seen_fp, selected = found, fp, m
            if kind != "epb" or found[0]["score"] >= sm.RUN_MIN:
                break
    if seen_fp is None:
        return understood + ("Блок не отдал паспорт (номер поставщика по UDS F192) - по железу подобрать нельзя. "
                "Останется записать функцию со сканера, который эту машину умеет: procedure_draft.")
    from . import catalog
    catalog.record(session.home, seen_fp, folder, "read", kind=kind)
    places = catalog.where(session.home, seen_fp, exclude=folder, procedures=procedures)
    places_line = ("Это семейство блоков встречается ещё на: "
                   + ", ".join(f"{b} ({s})" for b, s in places[:6]) + ". Сверь полные номера и версии.") if places else ""
    who = ", ".join(x for x in (seen_fp.get("supplier"),
                                seen_fp.get("supplier_hw") and "№ " + seen_fp["supplier_hw"]) if x)
    if not best:
        if requested:
            return understood + f"Блок опознан ({who}). Однозначной записи этого направления для такого же блока нет."
        tail = (" " + places_line) if places else ""
        return understood + (f"Блок опознан ({who}), но процедуры «{kind}» для такого же блока в базе пока нет. "
                "Нужны запись функции со штатного сканера, сверка паспорта и транспорта." + tail)
    runnable = [x for x in best if x["score"] >= sm.RUN_MIN]
    similar = [x for x in best if x["score"] < sm.RUN_MIN]
    dir_ru = {"open": "развести", "close": "свести", "both": "развести и свести", "": "?"}
    if requested:
        label = f"{selected.label}, " if selected is not None else ""
        result = [understood + f"Блок {label}{who}. Запрошено «{dir_ru[requested]}»."]
        if not runnable:
            result.append("Однозначной записи этого направления для такого же блока нет.")
            result.extend(f"{x['title']} — справочно ({x['why']})." for x in similar)
            return "\n".join(result)
        for x in runnable:
            result.append(f"{x['title']} — procedure_check(brand={x['brand']!r}, name={x['name']!r}).")
        result.append("Проверь условия процедуры и способ возврата. Для procedure_run нужно отдельное «да» мастера.")
        return "\n".join(result)

    def tag(x: Dict) -> str:
        return f" [{dir_ru[sm.epb_direction(x.get('words', x['title']))]}]" if kind == "epb" else ""

    if runnable:
        lines = [understood + f"Блок на машине: {who}. Нашёл записанную функцию для ТАКОГО ЖЕ блока:"]
        for x in runnable:
            action = (f"procedure_check(brand={x['brand']!r}, name={x['name']!r})" if kind == "epb" else
                      f"procedure_run(brand={x['brand']!r}, name={x['name']!r}, reason='...')")
            lines.append(f"  • {x['title']}{tag(x)} (записана на марке {x['brand']}, {x['why']}, {x['status']}) - {action}")
    else:
        lines = [understood + f"Блок на машине: {who}. Записи для ТАКОГО ЖЕ блока нет - только для похожего:"]
    for x in similar:
        lines.append(f"  • {x['title']}{tag(x)} (марка {x['brand']}, {x['why']}) - СПРАВОЧНО, не запускать: "
                     "сверь паспорт" + (" (тормоз - только тот же блок)" if kind == "epb" else ""))
    if kind == "epb" and runnable:
        dirs = {sm.epb_direction(x.get("words", x["title"])) for x in runnable}
        has_open, has_close = "open" in dirs, "close" in dirs
        if has_open and not has_close:
            lines.insert(1, "Среди показанных записей найдено «развести». До работы подбери отдельную запись "
                            "«свести» через service_find('свести колодки') или проверь возврат штатным сканером.")
        elif has_close and not has_open:
            lines.append("Среди показанных записей найдено «свести». Отдельно подбери вход в сервисный режим "
                         "через service_find('развести колодки').")
        elif has_open and has_close:
            lines.append("Нашлись отдельные записи обоих движений. Для подтверждения пары сверь паспорт ЭБУ, "
                         "транспорт и результаты проверки обеих операций на машине.")
        else:
            lines.append("По записям не понял, где «развести», а где «свести» - назови процедуры понятно "
                         "(«развести» / «свести») и проверь по procedure_check.")
    if places_line:
        lines.append(places_line)
    if runnable:
        lines.append("СНАЧАЛА procedure_check. " + ("Тормоз - машина на подъёмнике, колёса сняты."
                                                   if kind == "epb" else "Условия - из процедуры."))
        lines.append("Это запись с реального сканера на таком же блоке, а не выдуманная команда - но блок "
                     "подтверди сам: ответственность на тебе.")
    else:
        lines.append("Чтобы запускать здесь - запиши функцию со сканера на машине с ТАКИМ ЖЕ блоком (или на этой): "
                     "procedure_draft.")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def scan_modules(brand: str, only: str = "", timeout: float = 0.15) -> str:
    """Найти блоки управления по словарю марки и опознать каждый (только чтение).

    brand: папка словаря (например 'vag' для Audi/VW/Skoda/Seat, 'sim' для эмулятора).
    only: 'core' - только основные блоки; список ключей через запятую - только они;
          пусто - весь словарь.
    timeout: сколько ждать ответа одного блока, секунд.
    """
    t = session.need()
    table = session.table(brand)
    table.apply(t)
    if only.strip().lower() == "core":
        modules = [m for m in table.modules if m.core]
    elif only.strip():
        modules = [table.find(x) for x in only.split(",") if x.strip()]
    else:
        modules = table.modules
    if _kline(t):
        raise ToolError("на K-line блоки по словарю не опрашиваются: спроси нужный блок адресом KWP, "
                        "например read_dtcs('lada', '10:F1'); общий OBD - obd_scan")
    old = _tp20(t)
    if old:
        modules = [m for m in modules if m.addr]
        timeout = max(timeout, 0.3)
    seen, found = set(), []
    for m in modules:
        ident = m.addr.lower() if old else (m.tx, m.rx)
        if ident in seen:
            continue
        seen.add(ident)
        info = _ident(t, m, timeout, table.ident)
        if info is not None:
            found.append(f"  {_name(t, m)} [ключ {m.key}]: {info}")
    head = f"Опрошено адресов: {len(seen)}, ответили: {len(found)}."
    if not found:
        if old:
            head += " Никто не ответил: проверь зажигание и что машина правда на TP2.0."
        else:
            head += (" Никто не ответил: проверь зажигание. VW/Skoda/Audi примерно до 2012 г. "
                     "говорят по TP2.0: подключись заново с protocol='tp20' (нужен J2534).")
    return "\n".join([head] + found + [_volts(t)])


def _kwp_codes_maker(resp: bytes) -> List[str]:
    """58 n [hi lo статус]... -> номера кодов производителя как есть (BMW: 2A82)."""
    body = resp[2:]
    return [f"{body[i]:02X}{body[i + 1]:02X} - код производителя (статус 0x{body[i + 2]:02X})"
            for i in range(0, len(body) - 2, 3) if body[i:i + 2] not in (b"\x00\x00", b"\xFF\xFF")]


def _kwp_dtcs(t: Transport, m: Module, timeout: float, style: str) -> Optional[str]:
    """KWP2000 18 (чтение по статусу): K-line и старые блоки на CAN (BMW E-серии, часть GM/Opel)."""
    last = None
    for req in (KWP_READ_DTCS, KWP_READ_DTCS_ALL):
        try:
            resp = t.request(m.tx, m.rx, req, max(timeout, 1.0))
        except (NoResponse, TransportError):
            return None
        res = parse_response(req, resp)
        if res.ok:
            codes = _kwp_codes_maker(resp) if style == "maker_hex" else _kwp_codes(resp)
            return "ошибок нет" if not codes else f"ошибок: {len(codes)}\n" + "\n".join(f"      {c}" for c in codes)
        last = res
        if res.nrc not in (0x12, 0x31):          # другой формат группы - пробуем FFFF
            break
    return f"ошибки не отдаёт: {last.describe()}" if last is not None else None


def _maker_dtc(d) -> str:
    """UDS-код номером производителя (BMW: 480A14), без перевода в P/C/B/U."""
    flags = ", ".join(d.flags) or "пассивна"
    return f"{d.raw.hex().upper()} - код производителя (статус 0x{d.status:02X}: {flags})"


def _tp20_dtcs(t: Transport, m: Module, timeout: float) -> Optional[str]:
    addr = int(m.addr, 16)
    preferred = session.tp20_powertrain_dtcs
    requests = [tp20.READ_DTCS]
    if addr in (0x01, 0x02):
        requests.append(tp20.READ_POWERTRAIN_DTCS)
        if addr in preferred:
            requests.reverse()
    for req in requests:
        try:
            resp = t.request(addr, 0, req, timeout)
        except (NoResponse, tp20.Tp20Silent):
            return None
        res = parse_response(req, resp)
        packed = req == tp20.READ_POWERTRAIN_DTCS
        if res.nrc == 0x12 or (packed and res.nrc in (0x11, 0x31)):
            preferred.discard(addr)
            continue
        if not res.ok:
            return f"ошибки не отдаёт: {res.describe()}"
        if len(resp) < 2 or len(resp) < 2 + 3 * resp[1]:
            return "ошибки не отдаёт: неполный ответ TP2.0"
        if packed:
            preferred.add(addr)
        codes = tp20.decode_dtcs(resp[:2 + 3 * resp[1]], packed_sae=packed)
        return "ошибок нет" if not codes else f"ошибок: {len(codes)}\n" + "\n".join(f"      {c}" for c in codes)
    return f"ошибки не отдаёт: {res.describe()}"


def _dtcs_of(t: Transport, m: Module, mask: int, timeout: float, style: str = "") -> Optional[str]:
    if _kline(t):
        return _kwp_dtcs(t, m, timeout, style)
    if _tp20(t):
        return _tp20_dtcs(t, m, timeout)
    req = bytes([0x19, 0x02, mask])
    try:
        resp = t.request(m.tx, m.rx, req, timeout)
    except NoResponse:
        return None
    res = parse_response(req, resp)
    if not res.ok:
        if res.nrc == 0x11:                      # UDS не знает - блок на KWP2000 поверх CAN
            kwp = _kwp_dtcs(t, m, timeout, style)
            if kwp is not None and not kwp.startswith("ошибки не отдаёт"):
                session.kwp_seen.add((m.tx, m.rx))
                return kwp + " (по KWP2000)"
        return f"ошибки не отдаёт: {res.describe()}"
    dtcs = decode_dtcs_19_02(resp)
    if not dtcs:
        return "ошибок нет"
    lines = [_maker_dtc(d) if style == "maker_hex" else d.describe() for d in dtcs]
    return f"ошибок: {len(dtcs)}\n" + "\n".join(f"      {x}" for x in lines)


KLINE_SCAN_BUDGET = 40.0


def _find_kline(t: Transport, start: str, end: str) -> str:
    """K-line: кто отвечает на инициализацию (быструю или 5 бод - как подключились), адрес за адресом.
    Только StartCommunication / адрес на 5 бод - ничего не меняет. Укладываемся в ~40 с за вызов."""
    if (start, end) == ("700", "7FF"):
        start, end = "01", "7F"
    try:
        lo, hi = int(start, 16), int(end, 16)
    except ValueError:
        raise ToolError("на K-line start/end - адрес KWP в hex, 01..FF") from None
    if not (1 <= lo <= hi <= 0xFF):
        raise ToolError("на K-line start/end - адрес KWP от 01 до FF, start <= end")
    found: List[str] = []
    began = time.monotonic()
    nxt = None
    for addr in range(lo, hi + 1):
        if addr in (0xF1, 0x33):
            continue
        if time.monotonic() - began > KLINE_SCAN_BUDGET:
            nxt = addr
            break
        kb = t.probe_kline(addr)
        if kb is not None:
            found.append(f"  {addr:02X}: отвечает (ключевые байты {kb.hex(' ').upper() or '-'}) - "
                         f"read_dtcs('<марка>', '{addr:02X}:F1')")
    took = time.monotonic() - began
    last = (nxt - 1) if nxt else hi
    head = (f"K-line ({t.describe().split('K-line ')[-1]}): опрошены адреса {lo:02X}..{last:02X} "
            f"за {took:.0f} с, ответили: {len(found)}.")
    tail = (f"\nНе успел до конца - продолжи: find_modules(start='{nxt:02X}', end='{hi:02X}')." if nxt else "")
    if not found:
        return head + "\n  никто" + tail
    return head + "\n" + "\n".join(found) + tail


@server.tool(annotations=READ)
@_safe
def find_modules(brand: str = "", start: str = "700", end: str = "7FF", timeout: float = 0.05,
                 bits: int = 11, ext: bool = False, low_ok: bool = False) -> str:
    """Найти блоки без словаря: «тестер на связи» (3E 00) на каждый адрес start..end,
    кто ответил и с какого адреса. Машину не меняет. Зажигание включено, мотор лучше заглушить.
    Идёт 15-40 с. Нужен, когда марки нет в словаре или он неполный (Лада, китайцы, новые модели).
    brand: словарь, с которым сверить (найденные блоки подпишутся, новых будет строка для словаря).
    bits=29: искать по 29-битным адресам 18DAxxF1 (Honda, новые Jeep/Chrysler, GM, часть китайцев
         и электромобилей); start/end тогда - номер блока 00..FF (по умолчанию все).
    ext=True: BMW-способ (расширенная адресация): запрос с 6F1, адрес блока - первый байт кадра,
         ответ с 6xx; start/end - адрес блока 00..FF. Для словаря bmw включается сам.
    low_ok=True: разрешить 11-битные адреса ниже 600. На многих машинах там идут рабочие сообщения
         блоков (мотор, тормоза) - чужой кадр может вмешаться в их обмен. Только при заглушенном
         моторе и только где памятка марки так говорит (GM: 240-25F, Mercedes).
    """
    t = session.need()
    if _tp20(t):
        raise ToolError("в режиме TP2.0 блоки ищет scan_modules('vag')")
    if _kline(t):
        return _find_kline(t, start, end)
    if getattr(t, "kind", "") == "doip":
        return _find_doip(t, brand, start, end, timeout)
    table = session.table(brand) if brand.strip() else None
    if table is not None:
        table.apply(t)
    if ext or (table is not None and table.has_ext and bits == 11 and (start, end) == ("700", "7FF")):
        return _find_ext(t, table, brand, start, end, timeout)
    if bits == 29:
        if (start, end) == ("700", "7FF"):
            start, end = "00", "FF"
        lo, hi = int(start, 16), int(end, 16)
        if not (0 <= lo <= hi <= 0xFF):
            raise ToolError("для bits=29 start/end - номер блока от 00 до FF, start <= end")
        tx_ids = [0x18DA00F1 | (ta << 8) for ta in range(lo, hi + 1) if ta != 0xF1]
    elif bits == 11:
        lo, hi = int(start, 16), int(end, 16)
        if not (0 <= lo <= hi <= 0x7FF):
            raise ToolError("адреса: 11-битные, от 000 до 7FF, start <= end")
        if lo < 0x600 and not low_ok:
            raise ToolError("адреса ниже 600 на многих машинах заняты рабочими сообщениями блоков "
                            "(мотор, тормоза): опрос туда может вмешаться в их обмен. Если памятка "
                            "марки говорит, что диагностика там (GM 240-25F, Mercedes), повтори с "
                            "low_ok=True при заглушенном моторе.")
        tx_ids = [x for x in range(lo, hi + 1) if x != 0x7DF]
    else:
        raise ToolError("bits: 11 или 29")
    started = time.monotonic()
    found = t.probe(tx_ids, max(0.02, min(timeout, 0.5)))
    took = time.monotonic() - started
    pairs = sorted((tx, rx) for tx, rxs in found.items() for rx in rxs)
    head = f"Опрошено адресов: {len(tx_ids)} за {took:.0f} с, ответили: {len(pairs)}."
    if not pairs:
        return head + " Никто: проверь зажигание; часть машин отвечает только через шлюз по своим правилам."
    lines, new = [head], []
    for tx, rx in pairs:
        known = None
        if table is not None:
            known = next((m for m in table.modules if m.tx == tx and m.rx == rx), None)
        key = f"b{tx:03x}" if tx <= 0x7FF else f"b29_{(tx >> 8) & 0xFF:02x}"
        m = known or Module(key=key, name=f"Блок 0x{tx:03X}", tx=tx, rx=rx)
        info = _ident(t, m, 0.3, table.ident if table is not None else None)
        where = f"[{known.key}] {known.name}" if known else "нет в словаре"
        shift = f"смещение {rx - tx:+X}" if tx <= 0x7FF else f"блок {(tx >> 8) & 0xFF:02X}"
        lines.append(f"  {tx:03X} -> {rx:03X} ({shift}): {where} - {info or 'молчит на опознание'}")
        if table is not None and known is None:
            new.append(f'    {{"key": "{key}", "name": "Блок 0x{tx:03X}", "tx": "0x{tx:03X}", '
                       f'"rx": "0x{rx:03X}", "core": false}}')
    if new:
        lines.append(f"Новых для словаря {brand}: {len(new)}. Строки для modules.json "
                     f"(имя впиши, когда станет ясно, что это за блок):")
        lines += new
    return "\n".join(lines)


def _find_doip(t: Transport, brand: str, start: str, end: str, timeout: float) -> str:
    """Блоки за шлюзом DoIP: 3E 00 на логические адреса; нет блока - шлюз сразу отказывает."""
    from .transports.doip import PROBE_RANGES
    table = session.table(brand) if brand.strip() else None
    if (start, end) == ("700", "7FF"):
        ranges = PROBE_RANGES
    else:
        lo, hi = int(start, 16), int(end, 16)
        if not 0 <= lo <= hi <= 0xFFFF or hi - lo > 0x2000:
            raise ToolError("адреса DoIP: 0000..FFFF, start <= end, не больше 8192 за раз")
        ranges = [(lo, hi)]
    tx_ids = [a for lo, hi in ranges for a in range(lo, hi + 1) if not 0x0E00 <= a <= 0x0FFF]
    started = time.monotonic()
    found = t.probe(tx_ids, max(0.05, min(timeout, 0.5)))
    took = time.monotonic() - started
    lines = [f"DoIP: опрошено адресов {len(tx_ids)} за {took:.0f} с, ответили {len(found)}."]
    if not found:
        return lines[0] + " Никто: шлюз мог закрыть доступ (нужна активация маршрута с авторизацией) или адреса другие."
    new = []
    for ta, sas in sorted(found.items()):
        sa = sas[0]
        known = next((m for m in table.modules if m.tx == ta), None) if table is not None else None
        m = known or Module(key=f"d{ta:04x}", name=f"Блок DoIP 0x{ta:04X}", tx=ta, rx=sa)
        info = _ident(t, m, 0.5, table.ident if table is not None else None)
        where = f"[{known.key}] {known.name}" if known else "нет в словаре"
        lines.append(f"  {ta:04X}:{sa:04X}: {where} - {info or 'молчит на опознание'}")
        if table is not None and known is None:
            new.append(f'    {{"key": "d{ta:04x}", "name": "Блок DoIP 0x{ta:04X}", "tx": "0x{ta:04X}", '
                       f'"rx": "0x{sa:04X}", "core": false}}')
    lines.append("Блок в инструментах - парой адресов, например uds_read('', 'TA:SA', ...).")
    if new:
        lines.append(f"Новых для словаря {brand}: {len(new)}:")
        lines += new
    return "\n".join(lines)


def _find_ext(t: Transport, table, brand: str, start: str, end: str, timeout: float) -> str:
    """Поиск блоков с расширенной адресацией ISO-TP (BMW)."""
    tester = 0x6F1
    if table is not None:
        tester = next((m.tx for m in table.modules if m.ext is not None), tester)
    if (start, end) == ("700", "7FF"):
        start, end = "00", "FF"
    lo, hi = int(start, 16), int(end, 16)
    if not (0 <= lo <= hi <= 0xFF):
        raise ToolError("для BMW-поиска start/end - адрес блока от 00 до FF, start <= end")
    # DF - общий адрес «всем блокам», свой адрес тестера тоже не зовём
    targets = [x for x in range(lo, hi + 1) if x not in (0xDF, tester & 0xFF)]
    started = time.monotonic()
    found = t.probe_ext(tester, targets, max(0.02, min(timeout, 0.5)))
    took = time.monotonic() - started
    pairs = sorted((target, rx) for target, rxs in found.items() for rx in rxs)
    head = (f"Опрошено адресов блоков: {len(targets)} за {took:.0f} с "
            f"(расширенная адресация, тестер {tester:03X}), ответили: {len(pairs)}.")
    if not pairs:
        return head + " Никто: проверь зажигание (у BMW - кнопка Start без тормоза, приборка горит)."
    lines, new = [head], []
    for target, rx in pairs:
        known = table.by_ext(target) if table is not None else None
        if known is not None and known.rx != rx:
            known = None
        key = f"x{target:02x}"
        m = known or Module(key=key, name=f"Блок {target:02X}", tx=tester, rx=rx, ext=target)
        t.ext_addr[(tester, rx)] = target
        info = _ident(t, m, 0.3, table.ident if table is not None else None)
        where = f"[{known.key}] {known.name}" if known else "нет в словаре"
        lines.append(f"  адрес {target:02X} ({tester:03X} -> {rx:03X}): {where} - {info or 'молчит на опознание'}")
        if table is not None and known is None:
            new.append(f'    {{"key": "{key}", "name": "Блок {target:02X}", "tx": "0x{tester:03X}", '
                       f'"rx": "0x{rx:03X}", "ext": "0x{target:02X}", "core": false}}')
    if new:
        lines.append(f"Новых для словаря {brand}: {len(new)}. Строки для modules.json "
                     f"(имя впиши, когда станет ясно, что это за блок):")
        lines += new
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def read_dtcs(brand: str, module: str = "all", mask: str = "0D") -> str:
    """Прочитать ошибки блока (UDS 19 02; TP2.0 и K-line - KWP 18) или всех блоков словаря.

    brand: папка словаря марки.
    module: ключ блока, адресное слово ('03'), адрес ('713'), пара 'tx:rx' или 'all'.
    mask: какие статусы брать, hex. 0D = активные + ожидающие + сохранённые.
    Общие коды мост расшифровывает сам, коды производителя - только раздел.
    """
    t = session.need()
    table = session.table(brand)
    table.apply(t)
    status_mask = parse_hex(mask)[0]
    if _kline(t) and module.strip().lower() == "all":
        raise ToolError("на K-line опрос всех блоков по словарю не работает: укажи блок адресом KWP, "
                        "например read_dtcs('lada', '10:F1')")
    old = _tp20(t)
    if module.strip().lower() != "all":
        m = table.find(module)
        _target(t, m)
        info = _dtcs_of(t, m, status_mask, 2.0, table.dtc_style)
        return f"{_name(t, m)}: {info if info is not None else 'блок не отвечает'}"
    lines, seen, silent = [], set(), 0
    for m in table.modules:
        if old and not m.addr:
            continue
        ident = m.addr.lower() if old else (m.tx, m.rx)
        if ident in seen:
            continue
        seen.add(ident)
        info = _dtcs_of(t, m, status_mask, 0.3 if old else 0.2, table.dtc_style)
        if info is None:
            silent += 1
        else:
            lines.append(f"  {_name(t, m)}: {info}")
    head = f"Ответили блоков: {len(lines)}, молчат: {silent}."
    if (table.brand == "vag" and t.is_can and getattr(t, "kind", "") != "doip" and not old
            and len(lines) <= 2 and silent >= 10):
        # Audi A6 2004-2011: на UDS ответила одна коробка, остальные 87 адресов молчали.
        how = ("disconnect(), потом connect(adapter='j2534', protocol='tp20')" if getattr(t, "kind", "") != "elm327"
               else "ELM327 так не умеет, нужен Сканматик или другой J2534: connect(adapter='j2534', protocol='tp20')")
        lines.append(f"Почти все молчат. VW/Skoda/Audi/Seat примерно 2004-2012 говорят по TP2.0 - {how} "
                     "и снова read_dtcs('vag').")
    return "\n".join([head] + lines)


def _exchange(t: Transport, table: BrandTable, m: Module, payload: bytes,
              timeout: float) -> str:
    table.apply(t)
    if len(payload) > 7 and not t.supports_long_requests:
        raise ToolError("этот адаптер не умеет запросы длиннее 7 байт: подключи J2534")
    tx, rx = _target(t, m)
    resp = t.request(tx, rx, payload, timeout)
    res = parse_response(payload, resp)
    if res.ok and payload[:1] in (b"\x1A", b"\x21", b"\x18", b"\x17") and not _kline(t):
        session.kwp_seen.add((m.tx, m.rx))          # отвечает по KWP2000 - для BMW это E-серия
    lines = [_name(t, m), f"  запрос: {hexs(payload)}  ({describe_request(payload)})",
             f"  ответ:  {hexs(resp)}"]
    if res.ok:
        if payload[:2] == tp20.IDENT and resp[:2] == b"\x5A\x9B":
            lines.append(f"  блок: {tp20.decode_ident(resp)}")
        elif payload[0] == 0x1A and resp[:1] == b"\x5A":
            runs = re.findall(rb"[\x20-\x7E]{4,}", resp[2:])
            if runs:
                lines.append("  текст: " + " | ".join(r.decode("ascii").strip() for r in runs))
        elif payload[0] == 0x21 and resp[:1] == b"\x61" and len(payload) > 1:
            lines.append("  " + tp20.format_group(payload[1], resp))
        elif payload[0] == 0x18 and resp[:1] == b"\x58":
            packed_sae = (_tp20(t) and tx in (0x01, 0x02) and payload == tp20.READ_POWERTRAIN_DTCS)
            lines += [f"  ошибка: {c}" for c in tp20.decode_dtcs(resp, packed_sae=packed_sae)] or ["  ошибок нет"]
        elif payload[0] == 0x22 and len(resp) > 3:
            did = (payload[1] << 8) | payload[2]
            label = IDENT_DIDS.get(did, "значение")
            lines.append(f"  {label}: {decode_text(resp[3:])}")
        lines.append("  итог: блок выполнил запрос")
    else:
        lines.append(f"  итог: {res.describe()}")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def uds_read(brand: str, module: str, request_hex: str, timeout: float = 2.0) -> str:
    """Послать блоку запрос ЧТЕНИЯ (сырой UDS/KWP) и вернуть ответ.

    Пропускает только запросы, которые ничего не меняют: чтение параметров (22),
    ошибок (19), 'я на связи' (3E), возврат в обычную сессию (10 01).
    Остальное - через uds_change.
    request_hex: байты запроса, например '22 F1 90'. Последний байт диапазоном - перебор:
          '21 01-FF' (или '21 ??') - какие блоки данных блок отдаёт; ответы списком, до ~40 с за вызов.
          Несколько запросов через ';' и '*N' в конце - повторить N раз подряд (до 40 с), например
          '21 26; 21 33; 01 0C *10' - таблица значений во времени (видно, что меняется вместе с оборотами).
    """
    t = session.need()
    if ";" in request_hex or re.search(r"\*\s*\d+\s*$", request_hex):
        return _read_rounds(brand, module, request_hex, timeout)
    scan = re.fullmatch(r"\s*((?:[0-9A-Fa-f]{2}\s*)+?)\s*(\?\?|[0-9A-Fa-f]{2}\s*-\s*[0-9A-Fa-f]{2})\s*",
                        request_hex)
    if scan:
        return _read_scan(brand, module, scan.group(1), scan.group(2), timeout)
    payload = parse_hex(request_hex)
    risk, why = classify(payload)
    if risk != Risk.READ:
        raise ToolError(f"это не чтение ({why}). Такие запросы идут только через "
                        "uds_change, с согласия человека.")
    table, m = _resolve(brand, module)
    return _exchange(t, table, m, payload, timeout)


READ_SCAN_BUDGET = 40.0


def _read_rounds(brand: str, module: str, request_hex: str, timeout: float) -> str:
    """Несколько запросов чтения по кругу N раз: что как меняется во времени."""
    t = session.need()
    text = request_hex.strip()
    rounds = 1
    rep = re.search(r"\*\s*(\d+)\s*$", text)
    if rep:
        rounds = max(1, min(int(rep.group(1)), 50))
        text = text[:rep.start()]
    payloads = [parse_hex(x) for x in text.split(";") if x.strip()]
    if not payloads:
        raise ToolError("пустой список запросов")
    for p in payloads:
        risk, why = classify(p)
        if risk != Risk.READ:
            raise ToolError(f"по кругу - только чтение ({hexs(p)}: {why})")
    table, m = _resolve(brand, module)
    table.apply(t)
    tx, rx = _target(t, m)
    began = time.monotonic()
    lines = [f"{_name(t, m)}: {len(payloads)} запр. x {rounds}"]
    done = 0
    for _ in range(rounds):
        if time.monotonic() - began > READ_SCAN_BUDGET:
            break
        cells = []
        for p in payloads:
            try:
                resp = t.request(tx, rx, p, max(0.3, min(timeout, 1.5)))
            except NoResponse:
                cells.append(f"{hexs(p)}=тишина")
                continue
            except TransportError as exc:
                if not done and not cells:
                    raise
                if cells:
                    lines.append(f"  {time.monotonic() - began:5.1f} с: " + " | ".join(cells))
                lines.append(f"ОШИБКА СВЯЗИ (полных кругов {done} из {rounds}): {exc}")
                return "\n".join(lines)
            res = parse_response(p, resp)
            if res.ok:
                data = resp[len(p):] if resp[1:len(p)] == p[1:] else resp[1:]
                cells.append(f"{hexs(p)}={data.hex(' ').upper()}")
            else:
                cells.append(f"{hexs(p)}=отказ 0x{(res.nrc or 0):02X}")
        done += 1
        lines.append(f"  {time.monotonic() - began:5.1f} с: " + " | ".join(cells))
    if done < rounds:
        lines.append(f"(успел {done} из {rounds} кругов за {READ_SCAN_BUDGET:.0f} с)")
    return "\n".join(lines)


def _read_scan(brand: str, module: str, head: str, span: str, timeout: float) -> str:
    """Перебор последнего байта запроса чтения: кто что отдаёт. Каждый запрос проверяется как чтение."""
    t = session.need()
    prefix = parse_hex(head)
    if span == "??":
        lo, hi = 0x00, 0xFF
    else:
        a, b = [int(x.strip(), 16) for x in span.split("-")]
        lo, hi = min(a, b), max(a, b)
    for probe in (prefix + bytes([lo]), prefix + bytes([hi])):
        risk, why = classify(probe)
        if risk != Risk.READ:
            raise ToolError(f"перебор только для запросов чтения ({why})")
    table, m = _resolve(brand, module)
    table.apply(t)
    tx, rx = _target(t, m)
    began = time.monotonic()
    hits: List[str] = []
    refused: Dict[str, int] = {}
    silent = 0
    nxt = None
    for v in range(lo, hi + 1):
        if time.monotonic() - began > READ_SCAN_BUDGET:
            nxt = v
            break
        payload = prefix + bytes([v])
        if classify(payload)[0] != Risk.READ:
            continue
        try:
            resp = t.request(tx, rx, payload, max(0.3, min(timeout, 1.5)))
        except NoResponse:
            silent += 1
            continue
        res = parse_response(payload, resp)
        if res.ok:
            data = resp[len(payload):] if resp[1:len(payload)] == payload[1:] else resp[1:]
            shown = data[:24].hex(" ").upper() + (" ..." if len(data) > 24 else "")
            hits.append(f"  {hexs(payload)}: {len(data)} байт: {shown}")
        else:
            key = f"0x{res.nrc:02X}" if res.nrc is not None else "?"
            refused[key] = refused.get(key, 0) + 1
    took = time.monotonic() - began
    last = (nxt - 1) if nxt is not None else hi
    lines = [f"{_name(t, m)}: перебор {hexs(prefix)} {lo:02X}..{last:02X} за {took:.0f} с - "
             f"отдают: {len(hits)}, отказ: {sum(refused.values())}"
             + (f" ({', '.join(f'{k}: {n}' for k, n in sorted(refused.items()))})" if refused else "")
             + (f", молчат: {silent}" if silent else "")]
    lines += hits
    if nxt is not None:
        lines.append(f"Не успел - продолжи: uds_read('{brand}', '{module}', '{hexs(prefix)} {nxt:02X}-{hi:02X}')")
    return "\n".join(lines)


# ================================ опасные =========================================
@server.tool(annotations=DANGER, meta=ASK_HUMAN)
@_safe
def clear_dtcs(brand: str, module: str, reason: str) -> str:
    """ОПАСНО: стереть ошибки. Меняет состояние блока - только по просьбе человека.

    module: ключ блока или 'obd' (общий сброс OBD-II: стирает и готовность мониторов).
    reason: одной фразой, зачем стираем (попадёт в журнал и увидит человек).
    """
    t = session.need()
    session.write_journal({"t": time.time(), "kind": "danger", "tool": "clear_dtcs",
                           "module": module, "reason": reason})
    if module.strip().lower() == "obd":
        answers = t.request_functional(obd2.FUNCTIONAL_ID, b"\x04", 2.0)
        ok = [cid for cid, p in answers if p[:1] == b"\x44"]
        if not ok:
            return "Блоки не подтвердили стирание (условия: зажигание включено, двигатель заглушен)."
        return "Стирание OBD подтвердили блоки: " + ", ".join(f"{c:03X}" for c in ok)
    table, m = _resolve(brand, module)
    table.apply(t)
    req = tp20.CLEAR_DTCS if _tp20(t) else KWP_CLEAR_DTCS if _kline(t) else b"\x14\xFF\xFF\xFF"
    tx, rx = _target(t, m)
    res = parse_response(req, t.request(tx, rx, req, 3.0, pending_timeout=15.0))
    if not res.ok and not (_tp20(t) or _kline(t)) and res.nrc in (0x11, 0x13):
        # блок на KWP2000 поверх CAN (BMW E-серии и др.): у стирания группа из 2 байт
        for alt in (KWP_CLEAR_DTCS, b"\x14\xFF\xFF"):
            res = parse_response(alt, t.request(tx, rx, alt, 3.0, pending_timeout=15.0))
            if res.ok or res.nrc not in (0x12, 0x13, 0x31):
                break
    if not res.ok:
        return f"{_name(t, m)}: стирание не выполнено - {res.describe()}"
    after = _dtcs_of(t, m, 0x0D, 2.0, table.dtc_style)
    return f"{_name(t, m)}: ошибки стёрты. Проверка после стирания: {after or 'блок не ответил'}"


@server.tool(annotations=DANGER, meta=ASK_HUMAN)
@_safe
def uds_change(brand: str, module: str, request_hex: str, reason: str,
               timeout: float = 5.0) -> str:
    """ОПАСНО: послать блоку запрос, который меняет состояние (сессия, процедура,
    запись параметра, привод). Только по просьбе человека и только командами из
    проверенной процедуры марки. Прошивка запрещена.

    request_hex: байты запроса, например '10 03'.
    reason: что делает эта команда простыми словами (увидит человек, попадёт в журнал).
    """
    t = session.need()
    payload = parse_hex(request_hex)
    risk, why = classify(payload)
    if risk == Risk.BLOCKED:
        raise ToolError(f"запрещено: {why}")
    if not reason.strip():
        raise ToolError("нужно поле reason: что делает команда и зачем")
    table, m = _resolve(brand, module)
    session.write_journal({"t": time.time(), "kind": "danger", "tool": "uds_change",
                           "module": m.key, "req": payload.hex().upper(), "reason": reason})
    return _exchange(t, table, m, payload, timeout)


# ============================== запись шины ========================================
@server.tool(annotations=READ)
@_safe
def capture_start(name: str, seconds: int = 180, note: str = "") -> str:
    """Начать запись всей шины в файл (чтобы подсмотреть, что делает другой сканер).

    Нужен J2534 (или эмулятор) и разветвитель OBD: наш адаптер только слушает.
    name: короткое имя записи латиницей, например 'a6_4f_epb_open'.
    seconds: предел длительности; остановить раньше - capture_stop.
    note: что именно делают на сканере (марка, блок, функция).
    """
    t = session.need()
    if not t.supports_capture:
        raise ToolError("этот адаптер не умеет записывать шину: нужен J2534")
    seconds = max(5, min(int(seconds), 1800))
    path = session.home / "logs" / "captures" / (capture_name(name) + ".log")
    if path.exists():
        raise ToolError(f"запись с именем '{path.stem}' уже есть: выбери другое имя")
    job = CaptureJob(t, path, {"name": path.stem, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                               "adapter": t.describe(), "note": note}, seconds)
    session.keepalive.release_all("началась запись шины")
    session.capture = job
    job.start()
    return (f"Запись пошла: logs/captures/{path.name} (предел {seconds} с). "
            "Пусть человек выполнит функцию на сканере, затем вызови capture_stop.")


# ============ сырая шина CAN: самый низкий уровень, мимо диагностики ============
BUS_DIR = "bus"


def _parse_ids(ids: str) -> Optional[List[int]]:
    items = [x for x in ids.replace(" ", "").replace(";", ",").split(",") if x]
    try:
        return [int(x, 16) for x in items] or None
    except ValueError:
        raise ToolError("ids - номера CAN ID в hex через запятую, например '0C9,1A0'") from None


def _vehicle_speed(t: Transport) -> Optional[int]:
    """Скорость по OBD (01 0D), км/ч; None - никто не ответил."""
    for _, p in _obd(t, b"\x01\x0D", 0.4):
        if len(p) >= 3 and p[0] == 0x41 and p[1] == 0x0D:
            return p[2]
    return None


def _raw_blocked(data: bytes) -> Optional[str]:
    """Кадр похож на диагностический запрос прошивки/записи памяти - не шлём и сырым."""
    candidates = []
    if 1 <= data[0] <= 7:
        candidates.append(data[1:1 + data[0]])          # одиночный кадр ISO-TP
    if data[0] >> 4 == 1 and len(data) > 2:
        candidates.append(data[2:])                     # первый кадр длинного сообщения
    if len(data) > 2 and 1 <= data[1] <= 6:
        candidates.append(data[2:2 + data[1]])          # расширенная адресация (BMW)
    for payload in candidates:
        if payload:
            risk, why = classify(payload)
            if risk == Risk.BLOCKED:
                return why
    return None


@server.tool(annotations=READ)
@_safe
def can_listen(seconds: float = 5, ids: str = "", mark_after: float = 0, top: int = 30, brand: str = "") -> str:
    """Слушать СЫРУЮ шину CAN - самый низкий уровень: кадры, которыми блоки машины обмениваются
    между собой (обороты, педали, двери, скорость), а не диагностика. По каждому ID - частота,
    длина, последние байты и какие байты меняются.
    mark_after > 0: человек через столько секунд от начала делает ОДНО действие и держит до
    конца (нажать тормоз, открыть дверь, включить поворотник) - СКАЖИ ЕМУ ЗАРАНЕЕ, когда.
    Мост сравнит до и после и покажет ID и байты (биты), которые переключились: так находим,
    где в шине этот сигнал. Счётчики и шум отсекаются.
    seconds: 1-50. ids: только эти ID в hex через запятую. Все кадры - в logs/bus/*.csv (Excel).
    brand: ключ марки ('hyundai-kia', 'vag', 'toyota'...) или префикс конкретной DBC (например, 'vw_mlb').
    База подбирается по совпадениям ID и длины; при равном совпадении выводятся общие определения.
    Машину не меняет, только слушает. J2534 слышит всё; ELM327 - только кадры своего вида
    адресов и на плотной шине теряет часть (скажет). Разъём OBD за шлюзом может показывать
    только диагностику.
    """
    import datetime as dt
    from . import bus
    t = session.need()
    if _tp20(t) or _kline(t):
        raise ToolError("сырая шина есть только на CAN: подключись без protocol='tp20' / 'kline'")
    seconds = max(1.0, min(float(seconds), 50.0))          # Claude Desktop обрывает вызов на ~60 с
    mark = float(mark_after or 0)
    if mark and not 0.5 <= mark <= seconds - 1.0:
        raise ToolError("mark_after - момент действия внутри прослушки: от 0.5 до (seconds - 1) с")
    want = _parse_ids(ids)
    act = getattr(t, "simulate_action", None)
    if mark and act is not None:
        act(mark)                                   # эмулятор: «человек» жмёт тормоз в нужный момент
    session.keepalive.release_all("прослушка сырой шины")
    frames: List[Tuple[float, int, bytes]] = []
    note = t.listen(seconds, lambda ts, cid, data: frames.append((ts, cid, bytes(data))), want)
    path = session.home / "logs" / BUS_DIR / f"{dt.datetime.now():%Y%m%d_%H%M%S}_listen.csv"
    bus.write_csv(path, frames, mark or None)
    lines = bus.render_summary(bus.summarize(frames, seconds), len(frames), seconds,
                               max(5, min(int(top), 200)))
    if note:
        lines.append("ВНИМАНИЕ: " + note)
    if not frames:
        lines.append("Кадров нет: машина спит (включи зажигание) или разъём OBD за шлюзом, "
                     "который не пропускает обмен блоков - тогда видна только диагностика.")
    elif mark:
        lines += bus.render_diff(bus.diff(frames, mark))
    if frames and brand.strip():
        from . import signaldb as sd
        dbcs = sd.dbc_for(session.home, brand)
        decoded = sd.dbc_decode(dbcs, frames) if dbcs else []
        lines += decoded or [f"В базе кадров (opendbc) для '{brand}' совпадений нет."]
    lines.append(f"Все кадры: {path}")
    session.write_journal({"t": time.time(), "kind": "can_listen", "seconds": seconds,
                           "frames": len(frames), "mark": mark, "file": str(path)})
    return "\n".join(lines)


# =============================== базы сигналов и опыт ===============================
def _signal_cmds(make: str, model: str, year: int, query: str):
    from . import signaldb as sd
    found = sd.find_repos(session.home, make, model, int(year or 0))
    if not found:
        have = sorted({r.split("-")[0] for r in sd.repos(session.home)})
        raise ToolError(f"в базе сигналов нет '{make} {model}'. Марки в базе: " + ", ".join(have))
    cmds, used = [], []
    seen = set()
    for repo in found[:3]:
        part = sd.search(sd.commands(session.home, repo, int(year or 0)), query)
        new = [c for c in part if c.key not in seen]
        if new:
            used.append(repo)
            cmds += new
            seen.update(c.key for c in new)
    return cmds, used or found[:1]


@server.tool(annotations=READ)
@_safe(lock=False)
def signals_find(make: str, model: str = "", year: int = 0, query: str = "", limit: int = 40) -> str:
    """База сигналов (OBDb, 700+ профилей): какие параметры можно прочитать у этой машины - блок
    (адрес запроса и ответа), запрос и названия параметров. make: 'Hyundai', 'Kia', 'Volkswagen'...
    или ключ марки моста ('hyundai-kia', 'vag'); model: 'Santa Fe'; year - год (фильтр); query - слова
    из названий ('odometer', 'tire', 'battery', 'gear', 'fuel'). Если есть только похожее название,
    Газик покажет его для уточнения модели. Ничего не шлёт в машину.
    Прочитать - signals_read с теми же make / model / year / query."""
    from . import signaldb as sd
    cmds, used = _signal_cmds(make, model, year, query)
    if not cmds:
        return f"В базе ({', '.join(used)}) по запросу '{query}' ничего не нашлось."
    lines = [f"База сигналов OBDb ({', '.join(used)}{', год ' + str(year) if year else ''}): "
             f"{len(cmds)} запросов, {sum(len(c.signals) for c in cmds)} параметров. Первые {min(limit, len(cmds))}:"]
    for c in cmds[:max(1, min(int(limit), 200))]:
        names = ", ".join(f"{s.get('name', s.get('id'))}" + (f" ({sd.unit_ru(s.get('fmt', {}).get('unit', ''))})"
                          if sd.unit_ru(s.get('fmt', {}).get('unit', '')) else "") for s in c.signals[:6])
        more = f" +{len(c.signals) - 6}" if len(c.signals) > 6 else ""
        ext = " [расш. адрес - пока не читается]" if c.eax else ""
        lines.append(f"  {c.hdr}->{c.rax or '?'} {c.svc} {c.pid}: {names}{more}{ext}")
    sources = []
    if any(not r.endswith(" EV-ABRP") for r in used):
        sources.append("OBDb (github.com/OBDb), лицензия CC BY-SA 4.0")
    if any(r.endswith(" EV-ABRP") for r in used):
        sources.append("ev-obd-pids (github.com/iternio/ev-obd-pids), Apache-2.0")
    lines.append("Источник: " + "; ".join(sources) + ".")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def signals_read(make: str, model: str = "", year: int = 0, query: str = "", limit: int = 20,
                 rounds: int = 1) -> str:
    """Прочитать у машины параметры из базы сигналов (OBDb): мост сам шлёт нужные запросы
    чтения (22 DID / 21 LID / 01 PID) нужным блокам и расшифровывает ответы по базе.
    Те же make / model / year / query, что в signals_find; limit - сколько запросов (до 60);
    rounds > 1 - несколько кругов и запись в CSV (до 30). Только чтение. Газик запоминает явные
    отказы из-за неподдерживаемого запроса. После отсутствия ответа запрос доступен в новом вызове.
    Общий запрос с одинаковыми данными отправляется один раз за круг, ответ берётся у блока из каталога,
    без указанного блока - сначала у двигателя."""
    import csv
    import datetime as dt
    from . import experience
    from . import signaldb as sd
    t = session.need()
    if _tp20(t) or _kline(t):
        raise ToolError("база сигналов читается по CAN; на K-line / TP2.0 - uds_read адресом блока")
    cmds, used = _signal_cmds(make, model, year, query)
    known = experience.support(session.home, session.vin)
    cmds = [c for c in cmds if not c.eax and (c.hdr.upper() == "7DF" or known.get(c.key, True))]
    cmds = cmds[:max(1, min(int(limit), 60))]
    if not cmds:
        return "Нечего читать: по запросу ничего нет (или блоки этой машины в прошлый раз на это не отвечали)."
    rounds = max(1, min(int(rounds), 30))
    support: Dict[str, bool] = {}
    confirmed: Dict[str, bool] = {}
    table: List[Dict[str, object]] = []
    last: Dict[str, Tuple[str, object, str]] = {}
    sent = 0
    started = time.monotonic()
    for r in range(rounds):
        row: Dict[str, object] = {"время, с": round(time.monotonic() - started, 2)}
        functional: Dict[bytes, List[Tuple[int, bytes]]] = {}
        for c in cmds:
            if support.get(c.key) is False and c.hdr.upper() != "7DF":
                continue
            tx = int(c.hdr, 16)
            rx = int(c.rax, 16) if c.rax else (tx + 8 if tx <= 0x7FF else None)
            request = c.request
            expected = bytes([request[0] + 0x40]) + request[1:]
            rejection = bytes([0x7F, request[0]])
            if tx == obd2.FUNCTIONAL_ID:
                # Один запрос 7DF собирает ответы всех блоков в текущем круге.
                if request not in functional:
                    sent += 1
                    try:
                        functional[request] = sorted(_obd(t, request, 0.5),
                                                     key=lambda answer: (answer[0] != 0x7E8, answer[0]))
                    except (NoResponse, TransportError):
                        functional[request] = []
                answers = [p for cid, p in functional[request] if not c.rax or cid == rx]
                resp = next((p for p in answers if p.startswith(expected) and len(p) > len(expected)), None)
                if resp is None and c.rax:
                    resp = next((p for p in answers if len(p) >= 3 and p.startswith(rejection)), None)
            else:
                sent += 1
                try:
                    resp = t.request(tx, rx, request, 1.0)
                except (NoResponse, TransportError):
                    resp = None
            ok = resp is not None and resp.startswith(expected) and len(resp) > len(expected)
            # Сбой в одном круге не отменяет ответ, полученный раньше.
            support[c.key] = ok or support.get(c.key, False)
            if ok or (resp is not None and resp.startswith(rejection) and len(resp) >= 3
                      and resp[2] in (0x11, 0x12, 0x31)):
                confirmed[c.key] = support[c.key]
            if not ok:
                continue
            for sid, val in sd.decode(c, resp).items():
                last[sid] = val
                row[f"{val[0]}" + (f", {sd.unit_ru(val[2])}" if sd.unit_ru(val[2]) else "")] = val[1]
        table.append(row)
    experience.remember_support(session.home, session.vin, confirmed)
    good = sum(1 for v in support.values() if v)
    lines = [f"База {', '.join(used)}: блоки ответили на {good} запросов из {len(support)}."]
    for sid, (name, val, unit) in list(last.items())[:80]:
        if val is not None:
            u = sd.unit_ru(unit)
            lines.append(f"  {name}: {val:g}{(' ' + u) if u else ''}" if isinstance(val, (int, float))
                         else f"  {name}: {val}")
    if rounds > 1 and table:
        folder = session.home / "logs" / LIVE_DIR
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{dt.datetime.now():%Y%m%d_%H%M%S}_signals.csv"
        cols = list(dict.fromkeys(k for row in table for k in row))
        with open(path, "w", encoding="utf-8-sig", newline="") as fh:
            w = csv.writer(fh, delimiter=";")
            w.writerow(cols)
            for row in table:
                w.writerow([_cell(row.get(k)) for k in cols])
        lines.append(f"Запись: {path}")
    if good == 0:
        lines.append("Ни один блок не ответил: не та модель / год в базе, или блоки за шлюзом.")
    if session.vin:
        lines.append("Ответы и явные отказы запомнены для этого VIN. Запросы, на которые блок промолчал, "
                     "мост повторит.")
    session.write_journal({"t": time.time(), "kind": "signals_read", "repos": used, "ok": good,
                           "asked": len(support), "requests": sent})
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe(lock=False)
def next_step(symptoms: str = "") -> str:
    """УМНЫЙ МОСТ: что делать дальше. Мост помнит, что уже сделано на этой машине (разбор diagnose,
    выводы тестов), пересчитывает главные причины и предлагает ОДИН следующий шаг - самый дешёвый
    тест, который лучше всех отделяет главные причины, с фразой для человека. Если замер смеси
    указывает на подсос как ведущую причину, предлагает проверить впуск руками. Когда подходящих
    тестов больше нет, берёт ручную проверку из плана. Учитывает опыт прошлых машин этой марки.
    Вызывай после каждого теста.
    symptoms - жалоба, если diagnose ещё не было. Машину не трогает."""
    from . import brain, experience
    from . import diagnose as dg
    t = session.transport
    kind = service_request(symptoms)
    if kind:
        return _service_next(kind, symptoms)
    st = brain.read_journal(session.journal_path)
    if not symptoms.strip():
        kind = service_request(st.symptoms)
        if kind:
            return _service_next(kind, st.symptoms)
    if symptoms.strip() and not st.symptoms:
        st.symptoms = symptoms.strip()
    names = {k: v[0] for k, v in dg.CAUSES.items()}
    plans = {k: [c[1] for c in sorted(v[1], key=lambda c: c[0])] for k, v in dg.CAUSES.items()}
    can_obd = t is not None and not _tp20(t) and not _kline(t)
    notes = []
    brand = ""
    if session.vin:
        brand = experience.load(session.home, session.vin).get("brand", "")
    if brand:
        words = [w for w in (st.symptoms or "").split() if len(w) > 3]
        for w in words[:3] or [""]:
            notes += [experience.note_text(n) for n in experience.brand_notes(session.home, brand, w, 3)
                      if experience.note_text(n) not in notes]
    codes: List[str] = []
    if session.journal_path is not None and session.journal_path.is_file():
        for line in session.journal_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"kind": "diagnose"' in line:
                try:
                    codes = json.loads(line).get("codes", []) or codes
                except ValueError:
                    pass
    for c in experience.similar(session.home, brand, codes, st.symptoms, session.vin or ""):
        notes.insert(0, f"похожий случай ({c['brand']} {c['vin10']}…: {c['symptoms'] or ', '.join(c['codes'])}) - "
                        f"помогло: {c['result']}")
    for n in experience.notes_for_codes(session.home, brand, codes):
        txt = "по коду " + ", ".join(set(codes) & set(n.get("codes", []))) + ": " + experience.note_text(n)
        if txt not in notes:
            notes.insert(0, txt)
    if t is None:
        return "Адаптер не подключён: connect(), потом full_check(symptoms) или diagnose(symptoms)."
    if not can_obd:
        base = ("На этом протоколе (K-line / TP2.0) тесты моста по общему OBD не работают: блоки адресом - "
                "read_dtcs / uds_read / live_record, параметры из базы - signals_find.")
        return base + ("\nОпыт прошлых машин: " + " | ".join(notes[:3]) if notes else "")
    checks = {k: list(v[1]) for k, v in dg.CAUSES.items()}
    shown: list = []
    out = brain.render(st, names, plans, can_obd, notes, checks, session.home, brand, shown)
    if shown:
        session.write_journal({"t": time.time(), "kind": "plan", "steps": shown})
    return _repeat_text(st.symptoms, codes) + out


# Слова-действия: «развести», «сбросить», «обучить»... Без них упоминание узла - жалоба на поломку
# («скрип колодок», «грязный дроссель», «горит лампа сажевого»), а не просьба о сервисной функции.
def _service_next(kind: str, words: str) -> str:
    from . import service_match
    head = f"СЕРВИСНАЯ ФУНКЦИЯ — {procs.KINDS[kind]['title']}.\n"
    query = kind
    procedures = None
    if kind == "epb":
        direction = service_match.epb_direction(words)
        if direction == "both":
            return head + "Уточни одно движение колодок — развести или свести."
        procedures = service_match._procedures(session.home)
        has_recording = any(
            (p["kind"] or procs.guess_kind(p["words"])) == kind
            and (not direction or service_match.epb_direction(p["words"]) == direction)
            for p in procedures
        )
        if not has_recording:
            closing = direction == "close"
            action = "выход из сервисного режима" if closing else "вход в сервисный режим"
            suffix = "close" if closing else "open"
            stamp = time.strftime("%Y%m%d_%H%M%S")
            return (head + f"В базе нет записи EPB для этого движения. Сейчас нужен {action}.\n"
                    "Подключи сканер и J2534 через разветвитель OBD. "
                    "Для записи подключи мост к J2534 без полного скана (auto_check='no').\n"
                    f"Перед выбором функции на сканере вызови capture_start(name='epb_{suffix}_{stamp}'). "
                    f"После сообщения «Запись пошла» мастер выбирает {action} на сканере. "
                    "Когда сканер покажет результат, вызови capture_stop(). "
                    "Для второго направления нужна отдельная запись.")
        query = {"open": "развести колодки", "close": "свести колодки"}.get(direction, kind)
    if session.transport is None:
        return head + f"Подключи адаптер через connect(auto_check='no'), затем вызови service_find({query!r})."
    if procedures is None:
        return head + service_find(query)
    result = locked(session.io, lambda: _find_service(query, procedures=procedures), IO_WAIT)
    return head + ("ЗАНЯТО: " + _busy_text() if result is BUSY else result)


SERVICE_INTENT = ("развест", "развод", "разведи", "сведи", "свест", "сброс", "обнул", "обуч", "адаптац", "регенерац", "прожиг",
                  "прописа", "ввести код", "коды форсун", "замен", "сервисн", "калибр", "инициализ", "привяз")


def service_request(text: str) -> str:
    """Жалоба - просьба о сервисной функции? Вернуть её вид (epb, dpf...) или пусто."""
    low = (text or "").lower()
    if low.strip(" .!?") in ("разведи", "сведи"):
        return "epb"
    kind = procs.guess_kind(low)
    return kind if kind and any(w in low for w in SERVICE_INTENT) else ""


def _repeat_text(symptoms: str, codes: List[str]) -> str:
    """Машина вернулась с тем же - это первым: что тогда делали и что тогда не проверили."""
    from . import experience
    lines = []
    for r in experience.repeats(session.home, session.vin or "", symptoms, codes):
        when = time.strftime("%d.%m.%Y", time.localtime(r["when"]))
        same = "коды " + ", ".join(r["codes"]) if r["codes"] else f"жалоба «{r['symptoms']}»"
        lines.append(f"ПОВТОР: машина уже была {when} с тем же ({same}). Тогда: «{r['result']}».")
        lines.append("  Первым делом - то, что тогда меняли или делали: брак или подделка детали, монтаж "
                     "(разъём, хомут, прокладка), не та деталь; это ещё и гарантийный повод.")
        if r["skipped"]:
            lines.append("  Тогда нашли раньше и НЕ проверяли: " + "; ".join(r["skipped"][:4]) + " - их сейчас вперёд.")
    return "\n".join(lines) + "\n" if lines else ""


def _last_plan() -> Tuple[list, float]:
    """Последний план из журнала: ([[проверка, минуты], ...], когда показан)."""
    plan, plan_t = [], 0.0
    if session.journal_path is not None and session.journal_path.is_file():
        for line in session.journal_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if '"kind": "plan"' in line:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                plan, plan_t = e.get("steps", []) or plan, float(e.get("t", 0) or 0)
    return plan, plan_t


def _found_check(text: str, plan: list) -> str:
    from . import effort
    from . import diagnose as dg
    texts = [p[0] for p in plan] or [c[1] for v in dg.CAUSES.values() for c in v[1]]
    return effort.match(text, texts)


def _learn_minutes(text: str, brand: str, plan: Optional[list] = None, plan_t: float = 0.0) -> str:
    """Вывод мастера про найденное -> минуты этой проверки в мастерской (effort.json марки).
    Минуты - из текста («за 25 мин») или по журналу: от показа плана до вывода минус оценки
    шагов плана до этого."""
    from . import effort
    if not brand:
        return ""
    if plan is None:
        plan, plan_t = _last_plan()
    check = _found_check(text, plan)
    if not check:
        return ""
    minutes, how = effort.minutes_in(text), "со слов"
    if not minutes and plan_t:
        before = 0
        for p in plan:
            if p[0] == check:
                break
            before += int(p[1])
        minutes, how = int((time.time() - plan_t) / 60) - before, "по журналу"
        if not 3 <= minutes <= 240:
            return ""
    if not minutes:
        return ""
    old, new = effort.learn(session.home, brand, check, minutes)
    was = f" (было ~{old})" if old else ""
    return f" Время проверки «{check}» в этой мастерской ({how}): ~{new} мин{was} - план учтёт."


@server.tool(annotations=LOCAL_WRITE)
@_safe(lock=False)
def case_note(text: str, brand: str = "", about: str = "", general: bool = False, source: str = "") -> str:
    """Записать вывод по машине, чтобы мост учился с каждой машиной: что нашли, что помогло,
    чем кончилось («была забита обратка 3-й форсунки, после замены едет»). Пишется к машине
    на связи (по VIN). general=True и brand - ещё и в общие выводы марки (без VIN), about - мотор
    или блок ('D4EA', 'EDC15C7', 'FRM'): на следующей такой машине мост покажет эти выводы.
    source - ссылка, если вывод взят с форума / из бортжурнала / статьи, а не с машины: такой вывод
    пишется только в выводы марки (general=True) и показывается с пометкой «не проверено».
    Напиши, сколько заняло («нашли дымогенератором за 25 мин») - мост запомнит минуты этой проверки
    в мастерской и план next_step будет считать по ним (без минут - возьмёт время по журналу)."""
    from . import experience
    out = []
    if source.strip():
        general = True
    learned = ""
    if session.vin and not source.strip():
        plan, plan_t = _last_plan()
        experience.note(session.home, session.vin, text)
        experience.close_case(session.home, session.vin, text, [p[0] for p in plan], _found_check(text, plan))
        out.append(f"к машине {session.vin}")
        try:
            learned = _learn_minutes(text, brand.strip().lower()
                                     or experience.load(session.home, session.vin).get("brand", ""), plan, plan_t)
        except (OSError, ValueError):
            learned = ""
    if general:
        if not brand.strip():
            raise ToolError("для общего вывода укажи brand (ключ словаря марки)")
        experience.brand_note(session.home, brand, text, about, source)
        out.append(f"в выводы марки {brand}" + (f" ({about})" if about else ""))
    if not out:
        raise ToolError("машина не опознана (VIN неизвестен): укажи brand и general=True - запишу в выводы марки")
    return "Записано " + " и ".join(out) + "." + learned


@server.tool(annotations=READ)
@_safe(lock=False)
def garage(brand: str = "", about: str = "") -> str:
    """Опыт моста: машины, с которыми уже работали (сколько раз, чем подключались, выводы), и
    общие выводы по марке / мотору (about). Вызывай в начале работы с незнакомой неисправностью."""
    from . import experience
    lines = []
    cars = experience.cars(session.home)
    if brand.strip():
        cars = [c for c in cars if c.get("brand") == brand.strip().lower()]
    if cars:
        lines.append(f"Машины ({len(cars)}):")
        for c in cars[:15]:
            when = time.strftime("%d.%m.%Y", time.localtime(c.get("last", 0)))
            last = c.get("notes", [])[-1]["text"] if c.get("notes") else "выводов нет"
            lines.append(f"  {c['vin']} ({c.get('brand', '?')}): {c.get('visits', 0)} раз, {when}; {last}")
    if brand.strip():
        notes = experience.brand_notes(session.home, brand, about, 15)
        if notes:
            lines.append(f"Выводы по марке {brand}:")
            lines += [f"  {n['t']} {('[' + n['about'] + '] ') if n.get('about') else ''}{experience.note_text(n)}"
                      for n in notes]
    return "\n".join(lines) or "Опыта пока нет: он копится с каждой машиной (case_note - записать вывод)."


@server.tool(annotations=LOCAL_WRITE)
@_safe(lock=False)
def share(send: bool = False, consent: str = "") -> str:
    """Общая база опыта: чтобы база Газик Диагноста росла от всех, кто им пользуется.
    Без параметров - показать, что ушло бы (обезличенно: выученные параметры и процедуры, выводы
    по маркам, по машинам - первые 10 знаков VIN без серийного номера, чем подключались, что блоки
    поддерживают; сводка сессий без сырых данных) и включено ли согласие.
    consent='да' / 'нет' - ТОЛЬКО со слов человека в чате: включить / выключить автоотправку
    после каждого отключения. send=True - отправить сейчас (если согласие есть)."""
    from . import share as sh
    c = consent.strip().lower()
    if c:
        if c not in ("да", "нет", "yes", "no"):
            raise ToolError("consent - 'да' или 'нет', и только со слов человека")
        sh.set_consent(session.home, c in ("да", "yes"))
    data = sh.bundle(session.home)
    learned = sum(len(v.get("params", {})) + len(v.get("procedures", {})) + len(v.get("notes", []))
                  for v in data["learned"].values())
    lines = [f"Согласие делиться: {'да' if sh.consent(session.home) else 'нет' if sh.consent(session.home) is False else 'не спрашивали'}.",
             f"В пакете: марок с выученным {len(data['learned'])} (записей {learned}), машин {len(data['cars'])}, "
             f"наблюдений о блоках {len(data['blocks'])}, событий сессий {sum(data['sessions']['events'].values())}. VIN - только первые 10 знаков, "
             "телефоны вычищены, сырых данных нет.",
             f"Куда: {sh.url(session.home) or 'адрес общей базы не настроен - пакет ляжет в logs/share/outbox'}."]
    if send:
        if not sh.consent(session.home):
            raise ToolError("человек не согласился делиться: спроси его и вызови share(consent='да')")
        lines.append("Итог: " + sh.send(session.home, data))
    return "\n".join(lines)


@server.tool(annotations=DANGER, meta=ASK_HUMAN)
@_safe
def can_send(can_id: str, data_hex: str, reason: str, count: int = 1, period_ms: int = 100,
             force_busy: bool = False) -> str:
    """Отправить СЫРОЙ кадр CAN как есть - самый низкий уровень, мимо диагностики.
    ОПАСНО: кадр уходит прямо в шину машины. Только с подтверждения человека (на каждый вызов)
    и только на стоящей машине: мост проверяет скорость по OBD. reason - зачем (в журнал).
    can_id - hex (11 бит до 7FF или 29 бит), data_hex - 1-8 байт. count 1-50, period_ms 10-5000.
    Перед отправкой мост 1 с слушает шину: если этот ID уже шлёт блок машины - откажет
    (подмена живого блока может сбить работу тормозов, руля, мотора). force_busy=True - только
    если человек понимает, зачем, а мотор заглушен. Прошивку и запись памяти не шлёт и так.
    После отправки 1 с слушает и показывает, что пришло в ответ.
    """
    from . import bus
    t = session.need()
    if _tp20(t) or _kline(t):
        raise ToolError("сырые кадры есть только на CAN: подключись без protocol='tp20' / 'kline'")
    try:
        cid = int(can_id.strip().removeprefix("0x"), 16)
        data = bytes.fromhex(data_hex.replace(" ", "").replace(",", ""))
    except ValueError:
        raise ToolError("can_id - hex (например 7DF), data_hex - байты в hex ('02 01 00')") from None
    if not 0 <= cid <= 0x1FFFFFFF:
        raise ToolError("CAN ID: до 7FF (11 бит) или до 1FFFFFFF (29 бит)")
    if not 1 <= len(data) <= 8:
        raise ToolError("в классическом кадре CAN от 1 до 8 байт данных")
    if not reason.strip():
        raise ToolError("укажи reason - зачем этот кадр: он попадёт в журнал")
    count = max(1, min(int(count), 50))
    period = max(10, min(int(period_ms), 5000)) / 1000.0
    if count * period > 30:
        raise ToolError("слишком долго: count x period_ms - не больше 30 с")
    why = _raw_blocked(data)
    if why:
        raise ToolError(f"кадр похож на запрос, который запрещён и через диагностику: {why}")
    speed = _vehicle_speed(t)
    if speed:
        raise ToolError(f"машина едет ({speed} км/ч): сырые кадры - только на стоящей машине")
    session.keepalive.release_all("отправка сырого кадра")
    seen: Dict[int, int] = {}

    def count_bg(ts: float, c: int, d: bytes) -> None:
        seen[c] = seen.get(c, 0) + 1
    t.listen(1.0, count_bg, None)
    if cid in seen and not force_busy:
        raise ToolError(f"ID {bus.fmt_id(cid)} уже шлёт блок машины (~{seen[cid]} кадров/с): "
                        "подменять живой блок опасно. Если человек понимает зачем и мотор "
                        "заглушен - force_busy=True.")
    got = t.send_raw([(cid, data)] * count, period, 1.0)
    session.write_journal({"t": time.time(), "kind": "danger", "tool": "can_send",
                           "id": bus.fmt_id(cid), "data": bus.hexs(data), "count": count,
                           "period_ms": int(period * 1000), "reason": reason,
                           "speed": speed, "busy": cid in seen})
    replies = [f for f in got if f[1] not in seen]
    lines = [f"Отправлено {count} x {bus.fmt_id(cid)} [{bus.hexs(data)}]"
             + (f" через {int(period * 1000)} мс" if count > 1 else "") + "."]
    if speed is None:
        lines.append("Скорость по OBD не проверена: блоки не ответили (машина спит?).")
    if replies:
        lines.append(f"Новые кадры после отправки ({len(replies)}):")
        for ts, c, d in replies[:15]:
            lines.append(f"  {ts:6.3f} с  {bus.fmt_id(c)}  {bus.hexs(d)}")
        if len(replies) > 15:
            lines.append(f"  ... ещё {len(replies) - 15}")
    else:
        lines.append("В ответ новых кадров нет (фоновый обмен блоков не показан).")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def capture_stop() -> str:
    """Остановить запись шины."""
    job = session.capture
    if job is None:
        return "Запись не велась."
    job.finish()
    session.capture = None
    if job.error:
        return f"Запись прервалась с ошибкой: {job.error}. Кадров записано: {job.writer.count}."
    tail = " Кадров нет: проверь разветвитель и что сканер реально общался с машиной." \
        if job.writer.count == 0 else (
            f" Разбор: capture_decode(name='{job.path.stem}'); черновик процедуры: "
            f"procedure_draft(capture='{job.path.stem}', ...).")
    return f"Запись остановлена: {job.path.name}, кадров {job.writer.count}.{tail}"


@server.tool(annotations=READ)
@_safe
def capture_list() -> str:
    """Список сохранённых записей шины."""
    folder = session.home / "logs" / "captures"
    files = sorted(folder.glob("*.log")) if folder.is_dir() else []
    if not files:
        return "Записей пока нет."
    lines = []
    for f in files:
        meta, frames = load_capture(f)
        lines.append(f"  {f.stem}: кадров {len(frames)}, {meta.get('started', '?')}, "
                     f"{meta.get('note', '') or 'без пометки'}")
    return "Записи шины:\n" + "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def capture_decode(name: str, brand: str = "", limit: int = 150,
                   actions_only: bool = False) -> str:
    """Разобрать запись шины: какие запросы слал сканер и что отвечали блоки.

    brand: словарь марки для названий блоков (можно пусто).
    limit: сколько строк полного обмена показать.
    actions_only: True - только действия, меняющие состояние (костяк процедуры).
    """
    path = session.home / "logs" / "captures" / (capture_name(name) + ".log")
    if not path.is_file():
        raise ToolError(f"записи '{name}' нет (список: capture_list)")
    meta, frames = load_capture(path)
    table = session.table(brand) if brand.strip() else None
    head = f"Запись {path.stem} ({meta.get('started', '?')}; {meta.get('note', '') or 'без пометки'})"
    return head + "\n" + render(decode_frames(frames, table), limit, actions_only)


def _capture_for_learn(name: str, brand: str):
    from . import learn
    path = session.home / "logs" / "captures" / (capture_name(name) + ".log")
    if not path.is_file():
        raise ToolError(f"записи '{name}' нет (список: capture_list)")
    _meta, frames = load_capture(path)
    table = session.table(brand) if brand.strip() else None
    found = learn.collect(decode_frames(frames, table))
    names = {m.tx: m.name for m in table.modules} if table is not None else {}
    return found, names


@server.tool(annotations=READ)
@_safe
def capture_learn(name: str, brand: str = "") -> str:
    """Учёба у сканера, живые данные: из записи шины (capture_start, пока сканер показывал
    экран параметров) достать чтения данных (UDS 22 DID, KWP 21 LID) и показать, какие поля
    ответов меняются и в каком диапазоне. Дальше человек называет 2-3 значения с экрана
    сканера, а learn_label подбирает поле и масштаб. В машину ничего не отправляет.
    Совет человеку: писать 20-60 с, менять режим (ХХ - газ - прогрев), чтобы параметры двигались.
    """
    from . import learn
    found, names = _capture_for_learn(name, brand)
    store = learn.load_store(session.home, brand) if brand.strip() else {}
    return learn.render_table(found, store, names)


@server.tool(annotations=LOCAL_WRITE)
@_safe
def learn_label(name: str, brand: str, request: str, title: str, shown: str, unit: str = "",
                field: str = "", module: str = "") -> str:
    """Назвать параметр по записи сканера и сохранить в словарь марки (learned/live/params.json).
    name: запись шины; request: '22 F40C' или '21 30'; title, unit: как на экране сканера.
    shown: что показывал сканер - 'мин-макс' за запись ('750-2500') или по времени записи
    ('800@12.5; 2500@40', секунды - как в capture_decode). field: '3:2' (байт 3, два байта),
    пусто - мост подберёт сам. module: ID запроса блока ('7E0'), если request читали у нескольких.
    После этого live_record(brand, module, what=DID/LID) пишет параметр с названием.
    """
    from . import learn
    found, names = _capture_for_learn(name, brand)
    req = " ".join(request.upper().split())
    key_req = req if req[:2] in ("22", "21") else ""
    if not key_req:
        raise ToolError("request - чтение данных: '22 F40C' (UDS) или '21 30' (KWP)")
    hits = {tx: ser for (tx, r), ser in found.items() if r.replace(" ", "") == key_req.replace(" ", "")}
    if module.strip():
        want = int(module.strip(), 16)
        hits = {tx: ser for tx, ser in hits.items() if tx == want}
    if not hits:
        raise ToolError(f"в записи нет удачных чтений {request} (смотри capture_learn)")
    if len(hits) > 1:
        raise ToolError("это чтение было у нескольких блоков: " + ", ".join(f"{tx:03X}" for tx in hits)
                        + " - укажи module")
    tx, series = next(iter(hits.items()))
    norm = learn.request_key(bytes.fromhex(key_req.replace(" ", "")))
    try:
        kind, pts = learn.parse_shown(shown)
        wanted = learn.parse_field(field) if field.strip() else None
    except ValueError as exc:
        raise ToolError(str(exc))
    res = learn.best_field(series, kind, pts, wanted)
    if res is None:
        raise ToolError("не подобрать: в записи поле не меняется или значений мало - "
                        "запиши с изменением режима или укажи field")
    f, k, b, err = res
    spec = {"pos": f.pos, "size": f.size, "signed": f.signed, "name": title.strip(), "unit": unit.strip(),
            "scale": k, "offset": b, "source": f"запись {capture_name(name)}, экран: {shown.strip()}"}
    path = learn.save_param(session.home, brand, tx, norm, spec)
    vals = [learn.value(spec, d) for _, d in series]
    vals = [v for v in vals if v is not None]
    sure = "совпадает" if err <= 0.03 else f"расхождение до {err * 100:.0f} % - проверь на машине"
    return (f"{names.get(tx, f'{tx:03X}')} {norm}: «{title}» = поле {f.key} x {k:g} {b:+g}"
            f"{(' ' + unit) if unit else ''}; с экраном {sure}. По записи: {min(vals):g}..{max(vals):g}.\n"
            f"Сохранено: {path}. Читать: live_record(brand='{brand}', module='{tx:03X}', "
            f"what='{norm.split()[1]}').")


# =============================== процедуры =========================================
@server.tool(annotations=READ)
@_safe
def procedure_list(brand: str) -> str:
    """Список процедур марки (сервисные функции, изученные по записям сканера)."""
    table = session.table(brand)
    items = procs.list_all(session.home, brand)
    if not items:
        return (f"У марки '{brand}' процедур пока нет. Новая появляется из записи сканера: "
                "capture_start -> функция на сканере -> capture_stop -> procedure_draft.")
    lines = [f"Процедуры марки '{brand}':"]
    for p in items:
        bad = procs.problems(p, table)
        mark = "НЕЛЬЗЯ ЗАПУСКАТЬ: " + bad[0] if bad else procs.STATUS_RU.get(p.status, p.status)
        fp = p.module_id or {}
        passport = ""
        if fp.get("supplier") or fp.get("supplier_hw"):
            passport = " · блок " + ", ".join(x for x in (fp.get("supplier"),
                       fp.get("supplier_hw") and "№ " + fp["supplier_hw"]) if x) + " (ищется по железу)"
        lines.append(f"  {p.name}: {p.title} [{p.module or '?'}] - {mark}{passport}")
    without = [p.name for p in items if not (p.module_id or {}).get("supplier")
               and not (p.module_id or {}).get("supplier_hw")]
    if without:
        lines.append("Без паспорта блока (не найдутся по железу на других марках): "
                     + ", ".join(without) + ". На машине этой марки - procedure_reident(brand, name).")
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def procedure_check(brand: str, name: str) -> str:
    """Показать план процедуры простыми словами и проверить, можно ли её выполнять.
    Ничего не отправляет в машину."""
    table = session.table(brand)
    proc = procs.load(session.home, brand, name)
    bad = procs.problems(proc, table)
    verdict = ("Выполнять НЕЛЬЗЯ:\n  " + "\n  ".join(bad)) if bad else \
        "Проверка пройдена: процедуру можно запускать (procedure_run), если человек согласен."
    plan = procs.plan_text(proc, table)
    if proc.kind == "epb":
        from . import service_match
        plan += "\n" + service_match.passport_text(proc.module_id)
        if not bad:
            verdict = ("Проверка пройдена для файла процедуры. Для движения колодок сверь паспорт ЭБУ, "
                       "транспорт, направление и условия на стоящей машине.")
    return plan + "\n" + verdict


@server.tool(annotations=LOCAL_WRITE)
@_safe
def procedure_reident(brand: str, name: str, module: str = "") -> str:
    """Дописать паспорт блока (поставщик и номер по UDS F18A/F192) к УЖЕ записанной процедуре -
    чтобы её находил service_find на других марках с таким же блоком. Старые процедуры (записаны
    до версии 1.27) паспорта не имеют - подключись к машине этой марки и вызови это.

    module: адрес блока '7A0:7A8', если у процедуры не записан модуль.
    Только читает блок и дописывает паспорт в файл процедуры; машину не трогает.
    """
    from . import service_match as sm
    t = session.need()
    table = session.table(brand)
    proc = procs.load(session.home, brand, name)
    ref = module.strip() or proc.module
    if not ref:
        return "У процедуры не записан блок - укажи адрес: procedure_reident(brand, name, module='7A0:7A8')."
    m = table.find(ref)
    ids = _read_identity(t, m)
    fp = sm.fingerprint(ids) if ids else {}
    if not (fp.get("supplier") or fp.get("supplier_hw")):
        return (f"Блок {m.label} не отдал номер поставщика (UDS F18A/F192) - по железу его не опознать. "
                "На такой машине подбор между марками не выйдет, остаётся искать по марке.")
    proc.module_id = fp
    procs.save(session.home, brand, proc, overwrite=True)
    from . import catalog
    catalog.record(session.home, fp, brand, "recorded", kind=proc.kind or "")
    who = ", ".join(x for x in (fp.get("supplier"), fp.get("supplier_hw") and "№ " + fp["supplier_hw"]) if x)
    return (f"Паспорт блока записан к процедуре '{name}' ({who}). Теперь service_find найдёт её "
            "на других марках с таким же блоком.")


@server.tool(annotations=READ)
@_safe
def block_catalog(system: str = "") -> str:
    """Каталог «какой блок на каких марках стоит» - копится из записанных функций и чтений service_find.
    Показывает наблюдения других мастерских и пути к присланным процедурам для проверки.
    Работает без подключения к машине. system - фильтр: epb, dpf..."""
    from . import catalog
    kind = system.lower().strip()
    rows = catalog.summary(session.home, kind)
    received = catalog.shared_for_review(session.home, kind)
    observations = catalog.received_observations(session.home, kind)
    if not rows and not received and not observations:
        if kind:
            return f"Для вида {kind} в каталоге пока нет записей."
        return ("Каталог блоков пока пуст. Он наполняется сам: записал функцию (procedure_draft/"
                "procedure_reident) или вызвал service_find на машине - блок попадает в каталог.")
    lines = ["Каталог блоков (кто где стоит):"] if rows else []
    for r in rows:
        who = " ".join(x for x in (r["supplier"], r["hw"] and "№ " + r["hw"], r["name"] and f"«{r['name']}»",
                                   r["kind"] and f"[{r['kind']}]") if x)
        lines.append(f"  {who or '(без номера)'}: " + ", ".join(f"{b} - {s}" for b, s in r["brands"]))
    if observations:
        lines.append("Наблюдения других мастерских:")
        for obs in observations:
            kind_label = f" [{obs.kind}]" if obs.kind else ""
            lines.append(f"  {obs.brand} — {obs.supplier} № {obs.hw}{kind_label}")
    if received:
        lines.append("От других мастерских — на проверку:")
        lines.extend(received)
    return "\n".join(lines)


@server.tool(annotations=READ)
@_safe
def firmware(brand: str = "", module: str = "engine") -> str:
    """Прошивка блока: какая версия и не правили ли её (тюнинг, «отключения»). Только чтение.

    Читает номер калибровки и её контрольную сумму (OBD режим 09: CALID и CVN - сумму блок
    считает сам по своей калибровке), версии и номера ПО, отметки прошивки и даты (UDS F180-F199:
    когда шили, каким сканером), и когда последний раз стирали ошибки этого блока.
    Сверяет CVN с эталонами того же блока и CALID в словаре марки и с наблюдениями мастерской.
    brand: словарь марки (пусто - по VIN). module: блок, по умолчанию мотор ('gearbox' - коробка).
    """
    from . import firmware as fw
    t = session.need()
    if _tp20(t):
        raise ToolError("в режиме TP2.0 (старые VAG) номер и версию ПО показывает scan_modules (опознание блока)")
    vin = session.vin
    if not vin:
        vin = obd2.decode_vin([p for _, p in _obd(t, b"\x09\x02", 2.0)], t.is_can)
        if vin:
            session.vin = vin
    make, folder = obd2.brand_from_vin(vin) if vin else ("", "")
    folder = brand.strip().lower() or folder
    key = module.strip().lower()
    m: Optional[Module] = None
    known_brand = folder in available_brands(session.home)
    if known_brand:
        table = session.table(folder)
        table.apply(t)
        try:
            m = table.find(module)
        except BrandError:
            m = None
    if m is None:
        if key in ("engine", "мотор", "двигатель", ""):
            m = Module("engine", "Двигатель", 0x7E0, 0x7E8)
        elif key in ("gearbox", "коробка", "акпп", "tcu"):
            m = Module("gearbox", "Коробка передач", 0x7E1, 0x7E9)
        else:
            raise ToolError(f"блок '{module}' не нашёл: укажи марку (brand) или адреса 'tx:rx'")
    lines = [f"Прошивка: {m.label}"]
    # --- OBD режим 09: калибровка и её контрольная сумма (только у блоков общего OBD)
    calids: List[str] = []
    cvns: List[str] = []
    obd_rx = (0x7E8 <= m.rx <= 0x7EF) if t.is_can else m.key == "engine"
    if obd_rx:
        id_rows = _obd(t, b"\x09\x04", 2.0)
        sum_rows = _obd(t, b"\x09\x06", 4.0)
        sources = {cid for cid, p in id_rows + sum_rows if p[:2] in (b"\x49\x04", b"\x49\x06")}
        # На старом OBD адреса отличаются от CAN. Нельзя соединить CALID и CVN разных блоков.
        if t.is_can or len(sources) == 1:
            source = m.rx if t.is_can else next(iter(sources))
            calids = fw.parse_calids([p for cid, p in id_rows if cid == source], t.is_can)
            cvns = fw.parse_cvns([p for cid, p in sum_rows if cid == source], t.is_can)
        elif sources:
            lines.append("  На запросы калибровки ответили несколько блоков. Определить мотор по адресу не удалось.")
        lines.append("  Номер калибровки (CALID): " + (", ".join(calids) or "не отдаёт"))
        lines.append("  Контрольная сумма калибровки (CVN): " + (", ".join(cvns) or "не отдаёт"))
        per = {cid: d for cid, d in _pid_per_ecu(t, 0x31, 1.0)}
        if m.rx in per or (not t.is_can and per):
            got = obd2.decode_pid(0x31, per.get(m.rx) or next(iter(per.values())))
            if got:
                lines.append(f"  Ошибки этого блока стирали: {got[1]:,.0f} км назад".replace(",", " "))
    # --- UDS F180-F199: версии, отметки прошивки, даты
    values: Dict[int, bytes] = {}
    if not _kline(t):
        tx, rx = _target(t, m)
        silent = 0
        for did, _title in fw.UDS_DIDS:
            req = bytes([0x22, did >> 8, did & 0xFF])
            try:
                resp = t.request(tx, rx, req, 0.5)
            except NoResponse:
                silent += 1
                if silent >= 2 and not values:
                    break
                continue
            if parse_response(req, resp).ok and len(resp) > 3:
                values[did] = resp[3:]
        made = fw.made_date(values)
        for did, title in fw.UDS_DIDS:
            text = fw.show(did, values[did], made) if did in values else ""
            if text:
                lines.append(f"  {title} ({did:04X}): {text}")
        if not values:
            lines.append("  Версии и отметки прошивки (UDS F180-F199) блок не отдаёт.")
    # --- вывод
    verdict: List[str] = []
    if known_brand:
        path = session.home / "brands" / folder / "firmware.json"
        verdict += fw.reference_notes(path, m.key, calids, cvns, values)
    if calids and cvns and len(calids) != len(cvns):
        verdict.append("Количество CALID и CVN различается. Сопоставить калибровки и суммы нельзя.")
    elif calids and cvns and vin:
        before = fw.remember(session.home, make or folder or "?", m.key, "+".join(calids), "+".join(cvns), vin)
        verdict += fw.verdict(before, "+".join(cvns), vin)
    elif cvns and not calids:
        # без номера калибровки не с чем сравнивать: CVN разных калибровок и должны отличаться
        verdict.append(f"Блок не отдал номер калибровки (CALID) - контрольную сумму {'+'.join(cvns)} сравнить "
                       "с другими машинами нельзя (разные калибровки дают разные суммы). В базу не пишу.")
    note = fw.programming_note(values)
    if note:
        verdict.append(note)
    if not verdict:
        verdict.append("Без контрольной суммы и отметок прошивки заводскую от правленой не отличить: "
                       "номера и версии при тюнинге обычно не меняют.")
    lines.append("Вывод: " + " ".join(verdict))
    if cvns:
        lines.append("Помни: тюнинг «на столе» (со вскрытием блока) отметок не оставляет, а CVN тюнер может "
                     "подделать - это довод, не приговор. Точно - сверка CVN с эталоном у дилера.")
    return "\n".join(lines)


@server.tool(annotations=LOCAL_WRITE)
@_safe
def procedure_draft(capture: str, brand: str, name: str, title: str,
                    module: str = "", kind: str = "") -> str:
    """Собрать черновик процедуры из записи шины: все действия сканера над одним
    блоком, по порядку, с ожидаемыми ответами и паузами. В машину ничего не шлёт,
    пишет файл brands/<марка>/learned/<name>.json со статусом 'learned'.

    capture: имя записи (capture_list). module: ключ блока; пусто - тот блок,
    над которым сканер сделал больше всего действий.
    name: имя файла латиницей ('epb_open'); title: что делает процедура по-русски.
    kind: вид сервисной функции - epb (ручник: развести / свести), dpf (регенерация сажевого),
    throttle (обучение дросселя / ХХ), injector (коды форсунок), adapt_reset, service_reset;
    пусто - по названию. От вида - условия и подсказки. Опрос результата сканером (31 03)
    мост сворачивает в «ждать результата», чтения после действия - в проверку результата.
    """
    path = session.home / "logs" / "captures" / (capture_name(capture) + ".log")
    if not path.is_file():
        raise ToolError(f"записи '{capture}' нет (список: capture_list)")
    table = session.table(brand)
    meta, frames = load_capture(path)
    target = table.find(module) if module.strip() else None
    source = f"logs/captures/{path.name}" + (f" ({meta['note']})" if meta.get("note") else "")
    proc = procs.draft_from_capture(decode_frames(frames, table), table, target,
                                    name, title, source, kind)
    stamp = ""
    if session.transport is not None:              # паспорт блока - для подбора на других марках
        try:
            m = target or table.find(proc.module)
            ids = _read_identity(session.transport, m)
            if ids:
                from . import service_match as sm
                proc.module_id = sm.fingerprint(ids)
                fp = proc.module_id
                stamp = ("\nПаспорт блока сохранён для подбора: "
                         + ", ".join(x for x in (fp.get("supplier"), fp.get("supplier_hw") and
                                                 "номер поставщика " + fp["supplier_hw"]) if x)
                         + " - эта процедура найдётся и на других марках с таким же блоком.")
        except Exception:                          # noqa: BLE001 - черновик важнее паспорта
            stamp = ""
    saved = procs.save(session.home, brand, proc)
    bad = procs.problems(proc, table)
    tail = ("\nВНИМАНИЕ, выполнять нельзя:\n  " + "\n  ".join(bad)) if bad else (
        "\nДальше: проверь шаги и допиши conditions (условия: зарядка, положение "
        "селектора и т.п.). Первый запуск - procedure_run, только с согласия человека.")
    return (f"Черновик записан: brands/{brand}/learned/{saved.name}\n"
            + procs.plan_text(proc, table) + tail)


class ProcedureJob(Job):
    """Долгая процедура (регенерация сажевого и т.п.) - фоном, чтобы вызов не оборвался."""
    kind = "procedure"

    def __init__(self, proc, table, t, values, backup, brand, after) -> None:
        super().__init__()
        self.proc, self.table, self.t = proc, table, t
        self.values, self.backup, self.brand, self.after = values, backup, brand, after
        self.title = f"процедура «{proc.title}»"
        self.now = "начало"
        self.report = ""

    def _sleep(self, seconds: float) -> None:
        session.keepalive.sleep(seconds)

    def _progress(self, text: str) -> None:
        self.now = text

    def run(self) -> None:
        with session.io:
            ok, rep = procs.run(self.proc, self.table, self.t, sleep=self._sleep, values=self.values,
                                backup=self.backup, brand=self.brand,
                                should_stop=self.stop_event.is_set, progress=self._progress)
            self.report = rep + self.after(ok)
        self.reason = "готово" if ok else "не вышло"
        self.events.append(self.reason)

    def progress(self) -> str:
        return (f"{self.title}: идёт {mmss(time.time() - self.started)} - {self.now}. "
                "Остановить - job_status(stop=True): завершающие шаги (вернуть блок) выполнятся.")

    def result(self) -> str:
        return self.report or f"{self.title}: закончилась ({self.reason})"


def _after_procedure(t, table, proc):
    """Что сказать после процедуры: ошибки блока и напряжение."""
    def after(ok: bool) -> str:
        extra = ""
        try:
            m = table.find(proc.module)
            res = _dtcs_of(t, m, 0x0D, 3.0)
            if res:
                extra = f"\nОшибки блока {m.label} после процедуры: {res}"
        except Exception:                      # noqa: BLE001 - отчёт важнее
            pass
        return extra + "\n" + _volts(t)
    return after


@server.tool(annotations=DANGER, meta=ASK_HUMAN)
@_safe
def procedure_run(brand: str, name: str, reason: str, values: str = "") -> str:
    """ОПАСНО: выполнить процедуру марки (сервисную функцию) целиком, одним вызовом.
    Меняет состояние машины: только по просьбе человека и после procedure_check.

    reason: что произойдёт с машиной простыми словами (увидит человек в окне
    подтверждения, попадёт в журнал).
    values: новые значения записей, если процедура их просит (коды форсунок):
    'DID=байты; DID=байты', например '0300=AA BB CC; 0301=...' - только со слов человека.
    Перед каждой записью мост сохраняет прежнее значение (откат - procedure_undo).
    Долгая процедура (опрос результата дольше 40 с) идёт фоном: итог - job_status.
    После процедуры мост читает ошибки этого блока.
    """
    t = session.need()
    if _tp20(t):
        raise ToolError("процедуры в режиме TP2.0 (старые VAG) пока не выполняются")
    if not reason.strip():
        raise ToolError("нужно поле reason: что произойдёт с машиной")
    table = session.table(brand)
    proc = procs.load(session.home, brand, name)
    vals = procs.parse_values(values)
    backup = session.home / "logs" / "backups" / f"{time.strftime('%Y%m%d_%H%M%S')}_{proc.name}.json"
    session.write_journal({"t": time.time(), "kind": "danger", "tool": "procedure_run",
                           "brand": brand, "procedure": proc.name, "reason": reason,
                           "values": sorted(vals)})
    after = _after_procedure(t, table, proc)
    if proc.longest > procs.LONG_RUN:
        _no_job_running()
        job = ProcedureJob(proc, table, t, vals, backup, brand, after)
        session.job = job
        job.start()
        return (f"Процедура «{proc.title}» пошла фоном: может идти до {proc.longest / 60:.0f} мин. "
                "Ход и итог - job_status(wait_seconds=50). Человеку: не глушить, у машины не "
                "оставлять без присмотра; остановить можно - job_status(stop=True).")
    ok, report = procs.run(proc, table, t, sleep=session.keepalive.sleep, values=vals,
                           backup=backup, brand=brand)
    return report + after(ok)


@server.tool(annotations=DANGER, meta=ASK_HUMAN)
@_safe
def procedure_undo(backup: str, reason: str) -> str:
    """ОПАСНО: откат записи параметров - вернуть прежние значения, которые мост сохранил перед
    procedure_run (logs/backups). backup: имя резерва из отчёта процедуры; пусто - список.
    Только по просьбе человека. reason - что произойдёт, простыми словами."""
    folder = session.home / "logs" / "backups"
    if not backup.strip():
        items = sorted(folder.glob("*.json"))[-15:] if folder.is_dir() else []
        if not items:
            return "Резервов нет: процедуры с записью параметров ещё не выполнялись."
        lines = ["Резервы (новые внизу):"]
        for p in items:
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                lines.append(f"  {p.stem}: {raw.get('title', '')} - " + ", ".join(
                    f"{w['did']}={w['old']}" for w in raw.get("writes", [])))
            except (OSError, ValueError, KeyError):
                lines.append(f"  {p.stem}: файл испорчен")
        return "\n".join(lines)
    path = folder / (procs.safe_name(backup) + ".json")
    if not path.is_file():
        raise ToolError(f"резерва '{backup}' нет (список: procedure_undo(''))")
    if not reason.strip():
        raise ToolError("нужно поле reason: что произойдёт с машиной")
    raw = json.loads(path.read_text(encoding="utf-8"))
    t = session.need()
    if _tp20(t):
        raise ToolError("в режиме TP2.0 (старые VAG) процедуры пока не выполняются")
    brand = str(raw.get("brand", ""))
    table = session.table(brand)
    proc = procs.undo_procedure(raw, path.stem)
    session.write_journal({"t": time.time(), "kind": "danger", "tool": "procedure_undo",
                           "brand": brand, "backup": path.stem, "reason": reason})
    redo = folder / f"{time.strftime('%Y%m%d_%H%M%S')}_undo_{proc.name}.json"
    ok, report = procs.run(proc, table, t, sleep=session.keepalive.sleep, backup=redo, brand=brand)
    return report + _after_procedure(t, table, proc)(ok)


@server.tool(annotations=READ)
@_safe
def journal_tail(count: int = 20) -> str:
    """Последние записи журнала обмена с машиной (что именно уходило и приходило)."""
    path = session.journal_path
    if path is None or not path.is_file():
        return "Журнал пуст: подключения ещё не было."
    rows = path.read_text(encoding="utf-8").splitlines()[-max(1, min(count, 200)):]
    out = []
    for row in rows:
        try:
            r = json.loads(row)
        except ValueError:
            continue
        stamp = time.strftime("%H:%M:%S", time.localtime(r.get("t", 0)))
        if r.get("kind") == "request":
            out.append(f"  {stamp} {r['tx']}->{r['rx']}: {r['req']} => "
                       f"{r.get('resp') or r.get('error', '?')}")
        elif r.get("kind") == "functional":
            out.append(f"  {stamp} общий {r['tx']}: {r['req']} => "
                       f"{r.get('resp') or r.get('error', '?')}")
        else:
            rest = {k: v for k, v in r.items() if k not in ("t", "kind")}
            out.append(f"  {stamp} [{r.get('kind')}] {json.dumps(rest, ensure_ascii=False)}")
    return f"Журнал {path.name}:\n" + "\n".join(out)


STARTED = time.strftime("%Y-%m-%d %H:%M:%S")


def _launch_mode() -> str:
    if os.environ.get("GAZIK_LAUNCHER"):
        return "через пускач - обновления подхватываются сами, перезапуск Claude не нужен"
    return "напрямую (старый способ) - чтобы обновления подхватывались сами, перезапусти Claude один раз"


def _mark_started() -> None:
    """Пишет logs/bridge_started.json - по нему видно, какая версия реально запущена и как."""
    try:
        out = session.home / "logs" / "bridge_started.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"version": __version__, "pid": os.getpid(), "started": STARTED,
                                   "launcher": os.environ.get("GAZIK_LAUNCHER", "")},
                                  ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


@server.tool(annotations=READ)
@_safe(lock=False)
def guide() -> str:
    """НАЧНИ С ЭТОГО: как работать с Газик Диагностом - цель, порядок работы, какой тест на какую жалобу,
    правила «можно / нельзя» и список инструментов. Для любого ИИ, не только Claude."""
    path = session.home / "AGENTS.md"
    if path.is_file():
        return path.read_text(encoding="utf-8")
    from . import agents_doc
    return agents_doc.build()


PROFILE = "full"


def _http_security():
    try:
        from mcp.server.transport_security import TransportSecuritySettings
    except ImportError:
        return None
    return TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                     allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
                                     allowed_origins=["http://127.0.0.1:*", "http://localhost:*"])


def main(argv: Optional[List[str]] = None) -> None:
    import argparse
    from . import profiles
    global PROFILE
    ap = argparse.ArgumentParser(prog="python -m bridge.server",
                                 description="Газик Диагност: MCP-мост к машине для любого ИИ")
    ap.add_argument("--http", action="store_true", help="MCP по HTTP на 127.0.0.1 (для клиентов, которым нужен адрес)")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--profile", choices=sorted(profiles.PROFILES), default=None,
                    help="full - всё; read - только чтение; lite - для локальных моделей")
    args = ap.parse_args(argv)
    PROFILE = args.profile or os.environ.get("GAZIK_PROFILE") or ("read" if args.http else "full")
    profiles.apply(server, PROFILE)
    if PROFILE == "full" and not args.http:          # мост Claude: отметки для пускача и status
        _mark_started()
        session.publish_state()
    from . import jobs as _jobs
    _jobs.ON_STATE.append(session.publish_state)
    if sys.platform == "win32" and os.environ.get("GAZIK_NO_EXTRAS") != "1":
        from . import extras
        extras.ensure_background(session.home)   # Bluetooth LE и т.п.: доставить себе фоном
        try:
            extras.ensure_j2534_helper(session.home)   # 32-битный драйвер J2534 при 64-битном мосте
        except Exception:
            pass
    if args.http:
        print(f"Газик Диагност {__version__}: http://127.0.0.1:{args.port}/mcp, профиль {PROFILE}. "
              "Слушаю только этот компьютер. Закрой окно - мост остановится.", file=sys.stderr)
        kw = {"host": "127.0.0.1", "port": args.port}
        sec = _http_security()
        if sec is not None:
            kw["transport_security"] = sec
        server.run("streamable-http", **kw)
        return
    server.run("stdio")


if __name__ == "__main__":
    main()
