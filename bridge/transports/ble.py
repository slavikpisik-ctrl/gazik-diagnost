"""ELM327 по Bluetooth LE: адаптеры, которые не дают COM-порта (часто те, что «и для iPhone»):
Rokodil ScanX, Vgate iCar Pro BLE, Veepeak BLE, vLinker BLE, OBDLink CX и клоны.

Мост говорит с ними через пакет bleak (ставит SETUP; без него BLE просто не виден).
Для Elm327Transport адаптер выглядит как COM-порт: write() / read() / reset_input_buffer() /
close(). Внутри - свой поток с asyncio: подписка на уведомления характеристики «чтения» и
запись в характеристику «записи» кусками по 20 байт (так влезает в любой BLE MTU).
Какие характеристики - угадываем: сначала известные пары (FFF1/FFF2, FFE1, 2AF0/2AF1),
иначе первая с notify и первая с write в одном сервисе (кроме стандартных 1800/1801/180A/180F).

Как звать порт: 'ble' - единственный похожий на ELM327 адаптер рядом; 'ble:ScanX' - по части
имени; 'ble:AA:BB:CC:DD:EE:FF' - по адресу (его показывает adapters()).
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import re
import threading
import time
from typing import Callable, List, Optional, Tuple

from .base import TransportError

KNOWN = [("fff0", "fff1", "fff2"),        # большинство клонов, Vgate iCar Pro BLE
         ("ffe0", "ffe1", "ffe1"),        # модули HM-10: чтение и запись в одной характеристике
         ("18f0", "2af0", "2af1")]        # vLinker и родня
STANDARD = {"1800", "1801", "1805", "180a", "180f"}
NAME_HINTS = ("obd", "elm", "scanx", "rokodil", "vlink", "v-link", "vgate", "icar", "veepeak",
              "konnwei", "obdlink", "kiwi", "carista")
ELM_SERVICES = {"fff0", "ffe0", "18f0"}
CHUNK = 20
SCAN_SECONDS = 4.0

CLIENT: Optional[Callable] = None         # подмена для тестов: фабрика клиента (адрес, **kw)
SCANNER: Optional[Callable] = None        # подмена для тестов: async discover(timeout=, return_adv=)

_ADDR = re.compile(r"^([0-9a-f]{2}[:-]){5}[0-9a-f]{2}$|^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$", re.I)


def _short(uuid: str) -> str:
    """0000fff1-0000-1000-8000-00805f9b34fb -> fff1; свои 128-битные - как есть."""
    u = str(uuid).lower()
    if u.startswith("0000") and u.endswith("-0000-1000-8000-00805f9b34fb"):
        return u[4:8]
    return u


LAST_ERROR = ""                           # почему последний поиск ничего не дал (для adapters)


def available() -> bool:
    if CLIENT is not None or SCANNER is not None:
        return True
    from ..extras import importable           # пакет мог встать только что - сбросить кэш импорта
    return importable("bleak")


def explain(exc: BaseException) -> str:
    """Ошибки Bluetooth в Windows - по-русски и с тем, что делать."""
    text = str(exc) or type(exc).__name__
    low = text.lower()
    if "turned off" in low or "powered off" in low or "radio" in low and "off" in low:
        return "Bluetooth на ноутбуке выключен - включи: Параметры - Bluetooth и устройства"
    if "no bluetooth adapter" in low or "adapter not found" in low or "no adapter" in low:
        return "на ноутбуке не найден Bluetooth (нет модуля или драйвера)"
    return text[:200]


def _bleak():
    try:
        import bleak  # type: ignore
        return bleak
    except ImportError:
        raise TransportError("для Bluetooth LE нужен пакет bleak: запусти SETUP заново (нужен интернет)") from None


class _LoopThread:
    """Свой asyncio в отдельном потоке: BLE-соединение живёт между вызовами инструментов."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="ble", daemon=True)
        self._thread.start()

    def call(self, coro, timeout: float):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            raise TransportError(f"Bluetooth LE не ответил за {timeout:.0f} с") from None

    def stop(self) -> None:
        if self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(2.0)


def looks_elm(dev: dict) -> bool:
    name = (dev.get("name") or "").lower()
    return any(h in name for h in NAME_HINTS) or bool(ELM_SERVICES & set(dev.get("uuids") or []))


def strangers(found: List[dict], limit: int = 6) -> str:
    """ELM327 не опознан по имени: показать, кто рядом, чтобы человек узнал свой адаптер."""
    if not found:
        return ("рядом ни одного устройства: адаптер в разъёме, зажигание включено, телефон от него отключён, "
                "Bluetooth на ноутбуке включён?")
    names = ", ".join((f"«{d['name']}»" if d["name"] else "без имени") + f" ble:{d['address']}" for d in found[:limit])
    more = f" и ещё {len(found) - limit}" if len(found) > limit else ""
    return (f"по имени ELM327 не узнал, рядом {len(found)} (ближние первыми): {names}{more}. Если адаптер среди них - "
            "connect(adapter='ble', port='ble:<адрес>'); нет - отключи его от телефона и включи зажигание")


async def _discover(seconds: float) -> List[dict]:
    scan = SCANNER or _bleak().BleakScanner.discover
    try:
        found = await scan(timeout=seconds, return_adv=True)
    except TypeError:                     # старый bleak без return_adv
        found = await scan(timeout=seconds)
    out: List[dict] = []
    if isinstance(found, dict):
        for dev, adv in found.values():
            out.append({"address": dev.address, "name": getattr(adv, "local_name", None) or dev.name or "",
                        "rssi": getattr(adv, "rssi", None),
                        "uuids": [_short(u) for u in (getattr(adv, "service_uuids", None) or [])]})
    else:
        for dev in found:
            out.append({"address": dev.address, "name": dev.name or "", "rssi": getattr(dev, "rssi", None),
                        "uuids": []})
    for d in out:
        d["elm"] = looks_elm(d)
    out.sort(key=lambda d: (not d["elm"], -(d["rssi"] if d["rssi"] is not None else -999)))
    return out


def list_devices(seconds: float = SCAN_SECONDS) -> List[dict]:
    """BLE-устройства рядом (похожие на ELM327 - первыми). Пусто, если bleak нет;
    почему пусто из-за ошибки - в LAST_ERROR."""
    global LAST_ERROR
    LAST_ERROR = ""
    if not available():
        return []
    lt = _LoopThread()
    try:
        return lt.call(_discover(seconds), seconds + 6)
    except Exception as exc:
        LAST_ERROR = explain(exc)
        return []
    finally:
        lt.stop()


async def _resolve(target: str) -> Tuple[str, str]:
    """'ble' / 'ble:имя' / 'ble:адрес' -> (адрес, имя)."""
    t = target.strip()
    rest = t[4:].strip() if t.lower().startswith("ble:") else "" if t.lower() in ("ble", "") else t
    if rest and _ADDR.match(rest):
        return rest, ""
    found = await _discover(SCAN_SECONDS)
    if rest:
        hits = [d for d in found if rest.lower() in (d["name"] or "").lower()]
    else:
        hits = [d for d in found if d["elm"]]
    if len(hits) == 1:
        return hits[0]["address"], hits[0]["name"]
    seen = ", ".join(f"{d['name'] or 'без имени'} ({d['address']})" for d in found[:8]) or "ничего"
    if not hits:
        what = f"с именем «{rest}»" if rest else "похожего на ELM327"
        raise TransportError(f"Bluetooth LE-адаптера {what} рядом нет (вижу: {seen}). Адаптер в разъёме, "
                             f"зажигание включено, и он не подключён сейчас к телефону?")
    raise TransportError("рядом несколько похожих BLE-адаптеров - укажи нужный: "
                         + ", ".join(f"port='ble:{d['address']}' ({d['name']})" for d in hits))


def pick(services) -> Tuple[str, str, bool]:
    """(uuid чтения, uuid записи, писать с подтверждением) по сервисам устройства."""
    table = {}
    for s in services:
        for c in s.characteristics:
            table.setdefault(_short(s.uuid), []).append((_short(c.uuid), c.uuid, set(c.properties)))
    notify, write = {"notify", "indicate"}, {"write", "write-without-response"}
    for svc, rd, wr in KNOWN:
        chars = {short: (full, props) for short, full, props in table.get(svc, [])}
        if rd in chars and wr in chars and notify & chars[rd][1] and write & chars[wr][1]:
            return chars[rd][0], chars[wr][0], "write" in chars[wr][1]
    for svc, chars in table.items():
        if svc in STANDARD:
            continue
        rd = next((c for c in chars if notify & c[2]), None)
        wr = next((c for c in chars if write & c[2]), None)
        if rd and wr:
            return rd[1], wr[1], "write" in wr[2]
    raise TransportError("у BLE-устройства нет характеристик для обмена (notify + write) - это не ELM327?")


class BleSerial:
    """Похоже на serial.Serial для Elm327Transport, внутри - BLE GATT."""

    def __init__(self, target: str, timeout: float = 0.05, connect_timeout: float = 12.0) -> None:
        self.timeout = timeout
        self.address = ""
        self.name = ""
        self.label = target
        self.lost = False
        self._buf = bytearray()
        self._cv = threading.Condition()
        self._client = None
        self._rd = self._wr = ""
        self._confirm = True
        self._lt = _LoopThread()
        try:
            self._lt.call(self._connect(target, connect_timeout), connect_timeout + SCAN_SECONDS + 8)
        except TransportError:
            self._lt.stop()
            raise
        except Exception as exc:
            self._lt.stop()
            raise TransportError(f"BLE-адаптер {target}: не подключился ({explain(exc)})") from None

    async def _connect(self, target: str, connect_timeout: float) -> None:
        self.address, self.name = await _resolve(target)
        factory = CLIENT or _bleak().BleakClient
        self._client = factory(self.address, disconnected_callback=self._on_lost, timeout=connect_timeout)
        await self._client.connect()
        services = getattr(self._client, "services", None)
        if not services and hasattr(self._client, "get_services"):
            services = await self._client.get_services()
        self._rd, self._wr, self._confirm = pick(services)
        await self._client.start_notify(self._rd, self._on_data)
        self.label = f"ble:{self.address}" + (f" ({self.name})" if self.name else "")

    def _on_data(self, _sender, data) -> None:
        with self._cv:
            self._buf.extend(bytes(data))
            self._cv.notify_all()

    def _on_lost(self, _client=None) -> None:
        self.lost = True
        with self._cv:
            self._cv.notify_all()

    async def _send(self, data: bytes) -> None:
        for i in range(0, len(data), CHUNK):
            await self._client.write_gatt_char(self._wr, data[i:i + CHUNK], response=self._confirm)

    # -- как у pyserial ---------------------------------------------------------
    @property
    def in_waiting(self) -> int:
        return len(self._buf)

    @property
    def is_open(self) -> bool:
        return self._client is not None and not self.lost

    def write(self, data: bytes) -> int:
        if not self.is_open:
            raise TransportError("BLE-адаптер отключился (вынули из разъёма, сел или ушёл к телефону)")
        try:
            self._lt.call(self._send(bytes(data)), 5.0)
        except TransportError:
            raise
        except Exception as exc:              # BleakError и т.п.: связь оборвалась на записи
            raise TransportError(f"BLE: запись не прошла ({exc})") from None
        return len(data)

    def read(self, size: int = 1) -> bytes:
        deadline = time.monotonic() + self.timeout
        with self._cv:
            while not self._buf and not self.lost:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(left)
            chunk = bytes(self._buf[:size])
            del self._buf[:size]
            return chunk

    def reset_input_buffer(self) -> None:
        with self._cv:
            self._buf.clear()

    def close(self) -> None:
        client, self._client = self._client, None
        if client is not None and not self.lost:
            try:
                self._lt.call(client.disconnect(), 5.0)
            except Exception:
                pass
        self._lt.stop()


def ble_factory(port: str, _baudrate: int) -> BleSerial:
    return BleSerial(port)


def is_ble_port(port: str) -> bool:
    p = (port or "").strip().lower()
    return p == "ble" or p.startswith("ble:")
