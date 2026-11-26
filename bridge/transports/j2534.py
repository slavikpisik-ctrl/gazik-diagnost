"""Адаптер J2534 (Сканматик, Openport и другие pass-thru) под Windows.

Устроено в два слоя:
  * J2534Api       - тонкая обёртка над DLL производителя (ctypes);
  * J2534Transport - логика обмена. Работает с любым объектом, у которого
                     те же методы, что у J2534Api, поэтому проверяется на
                     эмуляторе без железа.

В этой версии: CAN 500 кбит/с, ISO 15765 (ISO-TP делает сам адаптер),
запись сырой шины. K-line и VW TP2.0 - следующим шагом.
"""
from __future__ import annotations

import json
import os
import re
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from collections import OrderedDict, deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, List, Optional, Tuple

from .base import FrameSink, Transport, TransportError

# --- константы SAE J2534-1 (v04.04) ------------------------------------------
ISO9141 = 0x03
ISO14230 = 0x04
CAN = 0x05
ISO15765 = 0x06
ISO9141_K_LINE_ONLY = 0x1000
ISO9141_PS = 0x8002                      # J2534-2: K-line на выбранном пине разъёма
ISO14230_PS = 0x8003
J1962_PINS = 0x8001                      # параметр SET_CONFIG: (пин K << 8) | пин L
KLINE_PINS = (3, 7, 8, 9, 11, 12, 13)    # где у Hyundai/Kia и др. бывают K-линии
IOCTL_FIVE_BAUD_INIT = 0x04
IOCTL_FAST_INIT = 0x05

PASS_FILTER = 0x01
FLOW_CONTROL_FILTER = 0x03

CAN_29BIT_ID = 0x0100
CAN_ID_BOTH = 0x0800
ISO15765_FRAME_PAD = 0x0040
ISO15765_ADDR_TYPE = 0x0080       # расширенная адресация: после CAN ID идёт байт адреса (BMW)

RX_TX_MSG_TYPE = 0x0001          # эхо нашей же передачи
RX_START_OF_MESSAGE = 0x0002     # уведомление "пришёл первый кадр"
RX_TX_INDICATION = 0x0008        # уведомление "передача закончена"

IOCTL_READ_VBATT = 0x03
IOCTL_SET_CONFIG = 0x02
IOCTL_CLEAR_RX_BUFFER = 0x08
IOCTL_CLEAR_MSG_FILTERS = 0x0A
IOCTL_ADD_TO_FUNCT_TABLE = 0x0C   # ADD_TO_FUNCT_MSG_LOOKUP_TABLE (J1850 PWM)
J1850VPW = 0x01
J1850PWM = 0x02
CFG_NODE_ADDRESS = 0x04           # J1850 PWM: свой адрес на шине

ERR_TIMEOUT = 0x09
ERR_BUFFER_EMPTY = 0x10
ERR_INVALID_FLAGS = 0x06

ERROR_NAMES = {
    0x01: "функция не поддерживается адаптером",
    0x02: "неверный номер канала",
    0x03: "протокол не поддерживается",
    0x04: "пустой параметр",
    0x05: "неверное значение настройки",
    0x06: "неверные флаги",
    0x07: "общий сбой адаптера",
    0x08: "адаптер не подключён к компьютеру",
    0x09: "таймаут",
    0x0A: "неверное сообщение",
    0x0B: "неверный интервал",
    0x0C: "превышен предел (фильтров/сообщений)",
    0x0D: "неверный номер сообщения",
    0x0E: "адаптер занят другой программой",
    0x0F: "неверная команда настройки",
    0x10: "буфер пуст",
    0x11: "буфер полон",
    0x12: "переполнение буфера",
    0x13: "неверный контакт разъёма",
    0x14: "канал уже занят",
    0x15: "сообщение не того протокола",
    0x16: "неверный номер фильтра",
    0x17: "нет фильтра flow control для этого адреса",
    0x18: "такой фильтр уже есть",
    0x19: "скорость не поддерживается",
    0x1A: "неверный номер устройства",
}
MAX_FILTERS = 9                   # по стандарту адаптер держит не меньше 10


class J2534Error(TransportError):
    def __init__(self, code: int, where: str, detail: str = "") -> None:
        self.code = code
        text = ERROR_NAMES.get(code, f"код 0x{code:02X}")
        super().__init__(f"J2534 {where}: {text}" + (f" ({detail})" if detail else ""))


@dataclass
class PtMsg:
    """Сообщение J2534 в удобном виде: первые 4 байта data - это CAN ID."""
    protocol: int
    data: bytes = b""
    rx_status: int = 0
    tx_flags: int = 0
    timestamp: int = 0
    extra: int = 0                 # ExtraDataIndex: откуда начинаются CRC / IFR (J1850), 0 - нет


def id_bytes(can_id: int) -> bytes:
    return struct.pack(">I", can_id)


# --- поиск установленных адаптеров --------------------------------------------
def python_bits() -> int:
    return struct.calcsize("P") * 8


def dll_bits(path: str) -> int:
    """Разрядность DLL по заголовку PE: 32, 64 или 0, если не разобрать."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096)
        offset = struct.unpack_from("<I", head, 0x3C)[0]
        if head[offset:offset + 4] != b"PE\x00\x00":
            return 0
        machine = struct.unpack_from("<H", head, offset + 4)[0]
        return {0x014C: 32, 0x8664: 64, 0xAA64: 64}.get(machine, 0)
    except (OSError, struct.error):
        return 0


def list_devices() -> List[dict]:
    """Адаптеры J2534, прописанные в реестре Windows (оба вида: 32 и 64 бита)."""
    if sys.platform != "win32":
        return []
    import winreg  # type: ignore

    found: Dict[Tuple[str, str], dict] = {}
    for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
        try:
            root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                  r"SOFTWARE\PassThruSupport.04.04", 0,
                                  winreg.KEY_READ | view)
        except OSError:
            continue
        index = 0
        while True:
            try:
                sub = winreg.EnumKey(root, index)
            except OSError:
                break
            index += 1
            try:
                with winreg.OpenKey(root, sub) as key:
                    def value(name: str, default: str = "") -> str:
                        try:
                            return str(winreg.QueryValueEx(key, name)[0])
                        except OSError:
                            return default
                    dll = value("FunctionLibrary")
                    name = value("Name", sub) or sub
                    vendor = value("Vendor")
            except OSError:
                continue
            if not dll:
                continue
            bits = dll_bits(dll)
            native = bits in (0, python_bits())
            helper = None if native else find_python(bits)
            found[(name, dll.lower())] = {
                "name": name, "vendor": vendor, "dll": dll, "dll_bits": bits,
                "usable": native or helper is not None, "helper": helper,
            }
        winreg.CloseKey(root)
    return sorted(found.values(), key=lambda d: (not d["usable"], d["name"]))


def pick_device(wanted: str = "") -> dict:
    devices = list_devices()
    if not devices:
        raise TransportError(
            "в Windows не найдено ни одного адаптера J2534: установи драйвер адаптера")
    if wanted:
        low = wanted.lower()
        devices = [d for d in devices if low in d["name"].lower() or low in d["vendor"].lower()]
        if not devices:
            raise TransportError(f"адаптер J2534 с именем '{wanted}' не найден")
    usable = [d for d in devices if d["usable"]]
    if not usable:
        d = devices[0]
        raise TransportError(
            f"драйвер адаптера '{d['name']}' {d['dll_bits']}-битный, а мост {python_bits()}-битный: "
            f"нужен Python {d['dll_bits']} бит для помощника - мост скачивает его сам (python.org, "
            f"~10 МБ), повтори через минуту; не выйдет - запусти SETUP.bat")
    return usable[0]


# --- драйвер другой разрядности: через помощника ----------------------------------
ROOT = Path(__file__).resolve().parents[2]
_PY_CACHE: Dict[int, Tuple[float, Optional[str]]] = {}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _bits_of(exe: str) -> int:
    try:
        res = subprocess.run([exe, "-c", "import struct;print(struct.calcsize('P')*8)"],
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                             creationflags=_NO_WINDOW)
        return int(res.stdout.decode("ascii", "ignore").strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def forget_python_cache() -> None:
    _PY_CACHE.clear()


_DLL_DIR_HANDLES: list = []


def prepare_dll_search(dirs: List[str]) -> None:
    """Драйверы J2534 часто догружают свои DLL по имени (LoadLibrary("SMJ2534.DLL")) - Windows ищет
    их у программы, а не у драйвера, и выходит «FAILED TO LOAD ...». Делаем папки видимыми."""
    seen: List[str] = []
    for d in dirs:
        d = os.path.abspath(d) if d else ""
        if d and os.path.isdir(d) and d.lower() not in [x.lower() for x in seen]:
            seen.append(d)
    if not seen:
        return
    path = os.environ.get("PATH", "")
    os.environ["PATH"] = os.pathsep.join([d for d in seen if d.lower() not in path.lower()] + [path])
    if sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.kernel32.SetDllDirectoryW(seen[0])       # type: ignore[attr-defined]
    except Exception:
        pass
    for d in seen:
        try:
            _DLL_DIR_HANDLES.append(os.add_dll_directory(d))   # type: ignore[attr-defined]
        except Exception:
            pass


MISSING_DLL = re.compile(r"FAILED TO LOAD\s+([\w\-. ]+?\.DLL)", re.I)


def find_missing_dll(message: str, near: str, max_depth: int = 4) -> Tuple[str, Optional[str]]:
    """Ошибка «FAILED TO LOAD X.DLL»: (имя, папка где X.DLL нашлась | None). Ищем рядом с драйвером
    (вверх на 2 уровня) и в папках производителя в Program Files. ('', None) - ошибка не про это."""
    m = MISSING_DLL.search(message or "")
    if not m:
        return "", None
    name = m.group(1).strip().lower()
    roots: List[str] = []
    here = os.path.dirname(os.path.abspath(near)) if near else ""
    tops = {os.path.normcase(os.path.abspath(x)) for x in
            [os.environ.get(e, "") for e in ("ProgramFiles(x86)", "ProgramFiles", "ProgramW6432",
                                              "ProgramData", "SystemRoot", "windir")] if x}
    for _ in range(2):                 # папка драйвера и одна выше - но не весь Program Files/диск
        if not here or os.path.normcase(here) in tops or os.path.dirname(here) == here:
            break
        roots.append(here)
        here = os.path.dirname(here)
    low = (near or "").lower().replace("/", "\\")
    generic = {"program", "files", "windows", "system32", "syswow64", "common", "drivers", "users",
               "appdata", "local", "roaming", "programdata", "j2534", "passthru"}
    tokens = {t for t in re.split(r"[\\ _.\-()]+", low) if len(t) > 3 and t not in generic
              and not t.endswith("dll")} | {"scanmatik"}
    for env in ("ProgramFiles(x86)", "ProgramFiles", "ProgramData", "ProgramW6432"):
        base = os.environ.get(env, "")
        try:
            for entry in os.listdir(base) if base else []:
                if any(t in entry.lower() for t in tokens):
                    roots.append(os.path.join(base, entry))
        except OSError:
            continue
    for root in roots:
        start = root.rstrip("\\/").count(os.sep)
        for cur, subdirs, files in os.walk(root):
            if cur.count(os.sep) - start >= max_depth:
                subdirs[:] = []
            if any(f.lower() == name for f in files):
                return m.group(1).strip(), cur
    return m.group(1).strip(), None


def find_python(bits: int) -> Optional[str]:
    """Python нужной разрядности для помощника: свой встраиваемый (.py32), py-лаунчер, обычные места.
    Найденное помнится; «не нашёл» - минуту."""
    now = time.monotonic()
    cached = _PY_CACHE.get(bits)
    if cached and (cached[1] or now - cached[0] < 60):
        return cached[1]
    cands: List[str] = []
    env = os.environ.get(f"GAZIK_PY{bits}")
    if env:
        cands.append(env)
    cands += [str(ROOT / f".py{bits}" / "python.exe"), str(ROOT / f".venv{bits}" / "Scripts" / "python.exe")]
    if sys.platform == "win32":
        suffix = "-32" if bits == 32 else ""
        for v in ("3.13", "3.12", "3.11", "3.10"):
            try:
                res = subprocess.run(["py", f"-{v}-{bits}", "-c", "import sys;print(sys.executable)"],
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
                                     creationflags=_NO_WINDOW)
                if res.returncode == 0:
                    cands.append(res.stdout.decode("utf-8", "ignore").strip())
            except (OSError, subprocess.SubprocessError):
                break                                   # py-лаунчера нет
        bases = [os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "Python"),
                 os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""), "C:\\"]
        for base in bases:
            for v in ("313", "312", "311", "310"):
                if base:
                    cands.append(os.path.join(base, f"Python{v}{suffix}", "python.exe"))
    seen = set()
    for c in cands:
        key = c.lower()
        if not c or key in seen:
            continue
        seen.add(key)
        if os.path.isfile(c) and _bits_of(c) == bits:
            _PY_CACHE[bits] = (now, c)
            return c
    _PY_CACHE[bits] = (now, None)
    return None


# --- обёртка над DLL -----------------------------------------------------------
class J2534Api:
    """Вызовы PassThru* через ctypes. Только Windows."""

    def __init__(self, dll_path: str) -> None:
        import ctypes

        self._ct = ctypes
        try:
            self._dll = ctypes.WinDLL(dll_path)            # type: ignore[attr-defined]
        except (OSError, AttributeError) as exc:
            raise TransportError(f"не загрузить DLL адаптера {dll_path}: {exc}") from None

        class PASSTHRU_MSG(ctypes.Structure):
            _fields_ = [("ProtocolID", ctypes.c_uint32), ("RxStatus", ctypes.c_uint32),
                        ("TxFlags", ctypes.c_uint32), ("Timestamp", ctypes.c_uint32),
                        ("DataSize", ctypes.c_uint32), ("ExtraDataIndex", ctypes.c_uint32),
                        ("Data", ctypes.c_ubyte * 4128)]

        class SCONFIG(ctypes.Structure):
            _fields_ = [("Parameter", ctypes.c_uint32), ("Value", ctypes.c_uint32)]

        class SCONFIG_LIST(ctypes.Structure):
            _fields_ = [("NumOfParams", ctypes.c_uint32),
                        ("ConfigPtr", ctypes.POINTER(SCONFIG))]

        self._Msg, self._SConfig, self._SConfigList = PASSTHRU_MSG, SCONFIG, SCONFIG_LIST
        u32, ptr = ctypes.c_uint32, ctypes.c_void_p
        pu32, pmsg = ctypes.POINTER(ctypes.c_uint32), ctypes.POINTER(PASSTHRU_MSG)
        protos = {
            "PassThruOpen": [ptr, pu32],
            "PassThruClose": [u32],
            "PassThruConnect": [u32, u32, u32, u32, pu32],
            "PassThruDisconnect": [u32],
            "PassThruReadMsgs": [u32, pmsg, pu32, u32],
            "PassThruWriteMsgs": [u32, pmsg, pu32, u32],
            "PassThruStartMsgFilter": [u32, u32, pmsg, pmsg, pmsg, pu32],
            "PassThruStopMsgFilter": [u32, u32],
            "PassThruReadVersion": [u32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p],
            "PassThruGetLastError": [ctypes.c_char_p],
            "PassThruIoctl": [u32, u32, ptr, ptr],
        }
        for name, argtypes in protos.items():
            fn = getattr(self._dll, name)
            fn.argtypes = argtypes
            fn.restype = ctypes.c_long

    def _check(self, code: int, where: str) -> None:
        if code != 0:
            buf = self._ct.create_string_buffer(256)
            try:
                self._dll.PassThruGetLastError(buf)
                detail = buf.value.decode("ascii", "ignore")
            except Exception:
                detail = ""
            raise J2534Error(code, where, detail)

    def _to_c(self, msg: PtMsg):
        c = self._Msg()
        c.ProtocolID, c.TxFlags, c.DataSize = msg.protocol, msg.tx_flags, len(msg.data)
        self._ct.memmove(c.Data, msg.data, len(msg.data))
        return c

    def open(self) -> int:
        dev = self._ct.c_uint32()
        self._check(self._dll.PassThruOpen(None, self._ct.byref(dev)), "открытие адаптера")
        return dev.value

    def close(self, device: int) -> None:
        self._dll.PassThruClose(device)

    def connect(self, device: int, protocol: int, flags: int, baud: int) -> int:
        chan = self._ct.c_uint32()
        self._check(self._dll.PassThruConnect(device, protocol, flags, baud,
                                              self._ct.byref(chan)), "подключение к шине")
        return chan.value

    def disconnect(self, channel: int) -> None:
        self._dll.PassThruDisconnect(channel)

    def read_msgs(self, channel: int, max_msgs: int, timeout_ms: int) -> List[PtMsg]:
        arr = (self._Msg * max_msgs)()
        count = self._ct.c_uint32(max_msgs)
        code = self._dll.PassThruReadMsgs(channel, arr, self._ct.byref(count), timeout_ms)
        if code not in (0, ERR_TIMEOUT, ERR_BUFFER_EMPTY):
            self._check(code, "чтение")
        out = []
        for i in range(min(count.value, max_msgs)):
            m = arr[i]
            out.append(PtMsg(protocol=m.ProtocolID, data=bytes(m.Data[:m.DataSize]),
                             rx_status=m.RxStatus, timestamp=m.Timestamp, extra=m.ExtraDataIndex))
        return out

    def write_msgs(self, channel: int, msgs: List[PtMsg], timeout_ms: int) -> None:
        arr = (self._Msg * len(msgs))(*[self._to_c(m) for m in msgs])
        count = self._ct.c_uint32(len(msgs))
        self._check(self._dll.PassThruWriteMsgs(channel, arr, self._ct.byref(count),
                                                timeout_ms), "передача")

    def start_filter(self, channel: int, ftype: int, mask: PtMsg, pattern: PtMsg,
                     flow: Optional[PtMsg]) -> int:
        fid = self._ct.c_uint32()
        c_flow = self._ct.byref(self._to_c(flow)) if flow is not None else None
        self._check(self._dll.PassThruStartMsgFilter(
            channel, ftype, self._ct.byref(self._to_c(mask)),
            self._ct.byref(self._to_c(pattern)), c_flow, self._ct.byref(fid)), "фильтр")
        return fid.value

    def stop_filter(self, channel: int, filter_id: int) -> None:
        self._dll.PassThruStopMsgFilter(channel, filter_id)

    def clear_rx(self, channel: int) -> None:
        self._dll.PassThruIoctl(channel, IOCTL_CLEAR_RX_BUFFER, None, None)

    def fast_init(self, channel: int, msg: PtMsg) -> PtMsg:
        """Быстрая инициализация K-line (ISO 14230): на входе StartCommunication, на выходе ответ."""
        out = self._Msg()
        self._check(self._dll.PassThruIoctl(channel, IOCTL_FAST_INIT, self._ct.byref(self._to_c(msg)),
                                            self._ct.byref(out)), "быстрая инициализация K-line")
        return PtMsg(protocol=out.ProtocolID, data=bytes(out.Data[:out.DataSize]))

    def five_baud_init(self, channel: int, address: int) -> bytes:
        """Инициализация 5 бод (ISO 9141 / 14230): адрес -> ключевые байты."""
        class SBYTE_ARRAY(self._ct.Structure):
            _fields_ = [("NumOfBytes", self._ct.c_uint32), ("BytePtr", self._ct.POINTER(self._ct.c_ubyte))]
        src = (self._ct.c_ubyte * 1)(address)
        dst = (self._ct.c_ubyte * 8)()
        inp = SBYTE_ARRAY(1, self._ct.cast(src, self._ct.POINTER(self._ct.c_ubyte)))
        out = SBYTE_ARRAY(8, self._ct.cast(dst, self._ct.POINTER(self._ct.c_ubyte)))
        self._check(self._dll.PassThruIoctl(channel, IOCTL_FIVE_BAUD_INIT, self._ct.byref(inp),
                                            self._ct.byref(out)), "инициализация 5 бод")
        return bytes(dst[:out.NumOfBytes])

    def funct_table(self, channel: int, addrs: List[int]) -> None:
        """J1850 PWM: ADD_TO_FUNCT_MSG_LOOKUP_TABLE - какие функциональные адреса принимать (6B - тестеру)."""
        class SBYTE_ARRAY(self._ct.Structure):
            _fields_ = [("NumOfBytes", self._ct.c_uint32), ("BytePtr", self._ct.POINTER(self._ct.c_ubyte))]
        src = (self._ct.c_ubyte * len(addrs))(*addrs)
        inp = SBYTE_ARRAY(len(addrs), self._ct.cast(src, self._ct.POINTER(self._ct.c_ubyte)))
        self._check(self._dll.PassThruIoctl(channel, IOCTL_ADD_TO_FUNCT_TABLE, self._ct.byref(inp), None),
                    "таблица функциональных адресов J1850 PWM")

    def set_config(self, channel: int, params) -> None:
        """SET_CONFIG: список пар (параметр, значение)."""
        pairs = [(int(p), int(v)) for p, v in params]
        arr = (self._SConfig * len(pairs))(*[self._SConfig(p, v) for p, v in pairs])
        lst = self._SConfigList(len(pairs), self._ct.cast(arr, self._ct.POINTER(self._SConfig)))
        self._check(self._dll.PassThruIoctl(channel, IOCTL_SET_CONFIG, self._ct.byref(lst), None),
                    "настройка канала")

    def read_vbatt(self, device: int) -> int:
        mv = self._ct.c_uint32()
        self._check(self._dll.PassThruIoctl(device, IOCTL_READ_VBATT, None,
                                            self._ct.byref(mv)), "напряжение")
        return mv.value

    def read_version(self, device: int) -> Tuple[str, str, str]:
        bufs = [self._ct.create_string_buffer(256) for _ in range(3)]
        self._check(self._dll.PassThruReadVersion(device, *bufs), "версия")
        fw, dll, api = (b.value.decode("ascii", "ignore") for b in bufs)
        return fw, dll, api


class RemoteJ2534Error(J2534Error):
    """Ошибка J2534 из помощника: код и готовый текст."""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        TransportError.__init__(self, message)


class RemoteJ2534Api:
    """Тот же набор вызовов, что у J2534Api, но DLL грузит помощник другой разрядности
    (bridge/j2534_helper.py): 64-битный мост и 32-битный драйвер (Сканматик и т.п.)."""

    def __init__(self, python: str, dll: str, cmd: Optional[List[str]] = None,
                 start_timeout: float = 30.0, dll_dirs: Optional[List[str]] = None) -> None:
        import queue
        self.python, self.dll = python, dll
        self.dll_dirs = list(dll_dirs or [])
        env = dict(os.environ)
        env["GAZIK_DLL_DIRS"] = os.pathsep.join(self.dll_dirs)
        self._queue: "queue.Queue[Optional[bytes]]" = queue.Queue()
        self._empty = queue.Empty
        self._lock = threading.Lock()
        self._id = 0
        boot = (f"import sys;sys.path.insert(0,{str(ROOT)!r});"
                "from bridge.j2534_helper import main;sys.exit(main(sys.argv))")
        argv = cmd or [python, "-u", "-c", boot, dll]
        log = ROOT / "logs" / "j2534_helper.log"
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            err = open(log, "ab")
        except OSError:
            err = None
        try:
            self._proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=err if err is not None else subprocess.DEVNULL,
                                          cwd=str(ROOT), creationflags=_NO_WINDOW, env=env)
        except OSError as exc:
            raise TransportError(f"не запустить помощника J2534 ({python}): {exc}") from None
        finally:
            if err is not None:
                err.close()
        threading.Thread(target=self._pump, name="j2534-helper", daemon=True).start()
        first = self._get(start_timeout, "запуск")
        if not first.get("ready"):
            self.shutdown()
            raise TransportError(f"помощник J2534 не загрузил драйвер: {first.get('error')}")
        self.bits = first.get("bits")

    def _pump(self) -> None:
        assert self._proc.stdout is not None
        for raw in self._proc.stdout:
            self._queue.put(raw)
        self._queue.put(None)

    def _get(self, timeout: float, where: str) -> dict:
        try:
            raw = self._queue.get(timeout=timeout)
        except self._empty:
            raise TransportError(f"помощник J2534 не ответил ({where}) за {timeout:.0f} с") from None
        if raw is None:
            raise TransportError("помощник J2534 завершился (драйвер упал?) - смотри logs/j2534_helper.log")
        try:
            return json.loads(raw)
        except ValueError:
            return {}

    def _call(self, method: str, *args, wait: float = 30.0):      # по Bluetooth вызов идёт секунды
        with self._lock:
            self._id += 1
            rid = self._id
            line = (json.dumps({"id": rid, "m": method, "a": list(args)}) + "\n").encode("ascii")
            try:
                assert self._proc.stdin is not None
                self._proc.stdin.write(line)
                self._proc.stdin.flush()
            except (OSError, ValueError):
                raise TransportError("помощник J2534 недоступен (процесс завершился)") from None
            while True:                                 # ответы на брошенные по таймауту вызовы - мимо
                resp = self._get(wait, method)
                if resp.get("id") == rid:
                    break
        if "e" in resp:
            e = resp["e"] or {}
            if e.get("code") is not None:
                raise RemoteJ2534Error(int(e["code"]), str(e.get("msg") or ""))
            raise TransportError(str(e.get("msg") or "ошибка помощника J2534"))
        return resp.get("r")

    def open(self) -> int:
        # по Bluetooth (SM2 Bluetooth #...) адаптер соединяется 10-30 с - ждать дольше обычного
        return int(self._call("open", wait=45.0))

    def close(self, device: int) -> None:
        self._call("close", device)

    def connect(self, device: int, protocol: int, flags: int, baud: int) -> int:
        return int(self._call("connect", device, protocol, flags, baud))

    def disconnect(self, channel: int) -> None:
        self._call("disconnect", channel)

    def read_msgs(self, channel: int, max_msgs: int, timeout_ms: int) -> List[PtMsg]:
        from ..j2534_helper import dict_to_msg
        got = self._call("read_msgs", channel, max_msgs, timeout_ms, wait=timeout_ms / 1000.0 + 10)
        return [dict_to_msg(d) for d in got or []]

    def write_msgs(self, channel: int, msgs: List[PtMsg], timeout_ms: int) -> None:
        from ..j2534_helper import msg_to_dict
        self._call("write_msgs", channel, [msg_to_dict(m) for m in msgs], timeout_ms,
                   wait=timeout_ms / 1000.0 + 10)

    def start_filter(self, channel: int, ftype: int, mask: PtMsg, pattern: PtMsg,
                     flow: Optional[PtMsg]) -> int:
        from ..j2534_helper import msg_to_dict
        return int(self._call("start_filter", channel, ftype, msg_to_dict(mask), msg_to_dict(pattern),
                              msg_to_dict(flow) if flow is not None else None))

    def stop_filter(self, channel: int, filter_id: int) -> None:
        self._call("stop_filter", channel, filter_id)

    def clear_rx(self, channel: int) -> None:
        self._call("clear_rx", channel)

    def fast_init(self, channel: int, msg: PtMsg) -> PtMsg:
        from ..j2534_helper import dict_to_msg, msg_to_dict
        return dict_to_msg(self._call("fast_init", channel, msg_to_dict(msg), wait=20))

    def five_baud_init(self, channel: int, address: int) -> bytes:
        return bytes.fromhex(self._call("five_baud_init", channel, address, wait=20) or "")

    def funct_table(self, channel: int, addrs: List[int]) -> None:
        self._call("funct_table", channel, list(addrs))

    def set_config(self, channel: int, params) -> None:
        self._call("set_config", channel, [[int(p), int(v)] for p, v in params])

    def read_vbatt(self, device: int) -> int:
        return int(self._call("read_vbatt", device))

    def read_version(self, device: int) -> Tuple[str, str, str]:
        fw, dll, api = (list(self._call("read_version", device)) + ["", "", ""])[:3]
        return fw, dll, api

    def shutdown(self) -> None:
        proc = self._proc
        try:
            if proc.stdin is not None:
                proc.stdin.close()                      # конец stdin - помощник выходит сам
        except OSError:
            pass
        try:
            proc.wait(3)
        except subprocess.TimeoutExpired:
            proc.kill()


# --- транспорт ----------------------------------------------------------------
class J2534Transport(Transport):
    kind = "j2534"
    supports_capture = True
    supports_long_requests = True

    def __init__(self, device_name: str = "", bitrate: int = 500000,
                 api: Optional[object] = None, label: str = "") -> None:
        super().__init__()
        self.device_name = device_name
        self.bitrate = bitrate
        self.api = api
        self.label = label
        self.dev: Optional[int] = None
        self.chan: Optional[int] = None
        self.versions = ("", "", "")
        self._filters: "OrderedDict[Tuple[int, int, Optional[int]], int]" = OrderedDict()
        self._rx_ext: Dict[int, int] = {}        # ID ответа -> адрес тестера в первом байте
        self._lock = threading.RLock()            # API J2534 не потокобезопасен

    def open(self) -> None:
        with self._lock:
            device = None
            if self.api is None:
                device = pick_device(self.device_name)
                self.label = device["name"]
                self._start_api(device, [])
            try:
                self.dev = self.api.open()
            except J2534Error as exc:
                name, folder = find_missing_dll(str(exc), device["dll"]) if device else ("", None)
                if not name:
                    self._drop_api()
                    raise
                if folder is None:
                    self._drop_api()
                    raise TransportError(f"{exc}. Драйвер просит {name}, а на диске её нет рядом с "
                                         f"{device['dll']} и в папке производителя - переустанови программу "
                                         f"адаптера (компонент J2534)") from None
                self._drop_api()
                self._start_api(device, [folder])
                try:
                    self.dev = self.api.open()
                except TransportError:
                    self._drop_api()
                    raise
            except TransportError:
                self._drop_api()
                raise
            try:
                self.versions = self.api.read_version(self.dev)
            except TransportError:
                pass
            self._connect_iso15765()

    def _start_api(self, device: dict, extra_dirs: List[str]) -> None:
        dirs = [os.path.dirname(device["dll"])] + extra_dirs
        if device.get("helper"):
            self.api = RemoteJ2534Api(device["helper"], device["dll"], dll_dirs=dirs)
            self._own_helper = True
        else:
            prepare_dll_search(dirs)
            self.api = J2534Api(device["dll"])

    def _drop_api(self) -> None:
        """Открыть не вышло: помощника - закрыть, чтобы не висел с занятым драйвером."""
        if getattr(self, "_own_helper", False) and self.api is not None:
            try:
                self.api.shutdown()
            except Exception:
                pass
            self.api = None
            self._own_helper = False

    def _connect_iso15765(self) -> None:
        self.chan = self.api.connect(self.dev, ISO15765, 0, self.bitrate)
        self._filters.clear()

    def close(self) -> None:
        with self._lock:
            if self.api is None:
                return
            if self.chan is not None:
                self.api.disconnect(self.chan)
                self.chan = None
            if self.dev is not None:
                self.api.close(self.dev)
                self.dev = None
            if getattr(self, "_own_helper", False):
                self.api.shutdown()
                self.api = None
                self._own_helper = False

    def describe(self) -> str:
        fw, dll, _ = self.versions
        extra = f", прошивка {fw}, драйвер {dll}" if fw or dll else ""
        via = f", через {self.api.bits}-битного помощника" if isinstance(self.api, RemoteJ2534Api) else ""
        return f"J2534 '{self.label or self.device_name or 'адаптер'}'{extra}{via}, CAN {self.bitrate // 1000} кбит/с"

    def voltage(self) -> Optional[float]:
        with self._lock:
            if self.api is None or self.dev is None:
                return None
            try:
                return round(self.api.read_vbatt(self.dev) / 1000.0, 2)
            except TransportError:
                return None

    # -- фильтры flow control: по одному на пару адресов --------------------------
    def _ensure_filter(self, tx_id: int, rx_id: int) -> None:
        ext = self.ext_for(tx_id, rx_id)
        key = (tx_id, rx_id, ext)
        if key in self._filters:
            self._filters.move_to_end(key)
            return
        while len(self._filters) >= MAX_FILTERS:
            _, old = self._filters.popitem(last=False)
            self.api.stop_filter(self.chan, old)
        flags = ISO15765_FRAME_PAD | (CAN_29BIT_ID if max(tx_id, rx_id) > 0x7FF else 0)
        if ext is None:
            mask = PtMsg(ISO15765, b"\xFF\xFF\xFF\xFF", tx_flags=flags)
            pattern = PtMsg(ISO15765, id_bytes(rx_id), tx_flags=flags)
            flow = PtMsg(ISO15765, id_bytes(tx_id), tx_flags=flags)
        else:                                     # BMW: адрес тестера в ответах, адрес блока в FC
            flags |= ISO15765_ADDR_TYPE
            mask = PtMsg(ISO15765, b"\xFF\xFF\xFF\xFF\xFF", tx_flags=flags)
            pattern = PtMsg(ISO15765, id_bytes(rx_id) + bytes([tx_id & 0xFF]), tx_flags=flags)
            flow = PtMsg(ISO15765, id_bytes(tx_id) + bytes([ext]), tx_flags=flags)
        try:
            fid = self.api.start_filter(self.chan, FLOW_CONTROL_FILTER, mask, pattern, flow)
        except J2534Error as exc:
            if exc.code != 0x18:
                raise
            # фильтр уже стоит: прошлый вызов ответил после таймаута (Bluetooth). Канал заново -
            # драйвер сбрасывает все фильтры, наш список тоже
            self._reset_channel()
            fid = self.api.start_filter(self.chan, FLOW_CONTROL_FILTER, mask, pattern, flow)
        self._filters[key] = fid

    def _reset_channel(self) -> None:
        if self.chan is not None:
            try:
                self.api.disconnect(self.chan)
            except TransportError:
                pass
            self.chan = None
        self._connect_iso15765()

    def _read_one(self, deadline: float) -> Optional[PtMsg]:
        """Следующее настоящее входящее сообщение или None по таймауту."""
        while True:
            left_ms = max(int((deadline - time.monotonic()) * 1000), 0)
            msgs = self.api.read_msgs(self.chan, 1, left_ms)
            if not msgs:
                if time.monotonic() >= deadline:
                    return None
                time.sleep(0.002)                 # драйвер вернулся раньше срока
                continue
            msg = msgs[0]
            if msg.rx_status & (RX_TX_MSG_TYPE | RX_START_OF_MESSAGE | RX_TX_INDICATION):
                continue                          # служебные уведомления
            if len(msg.data) < 5:
                continue
            return msg

    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        with self._lock:
            if self.chan is None:
                raise TransportError("адаптер J2534 не подключён")
            self._ensure_filter(tx_id, rx_id)
            self.api.clear_rx(self.chan)
            flags = ISO15765_FRAME_PAD | (CAN_29BIT_ID if tx_id > 0x7FF else 0)
            ext = self.ext_for(tx_id, rx_id)
            head = id_bytes(tx_id)
            if ext is not None:
                flags |= ISO15765_ADDR_TYPE
                head += bytes([ext])
                self._rx_ext[rx_id] = tx_id & 0xFF
            else:
                self._rx_ext.pop(rx_id, None)
            self.api.write_msgs(self.chan,
                                [PtMsg(ISO15765, head + payload, tx_flags=flags)],
                                max(int(timeout * 1000), 500))

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        with self._lock:
            deadline = time.monotonic() + timeout
            while True:
                msg = self._read_one(deadline)
                if msg is None:
                    return None
                if struct.unpack(">I", msg.data[:4])[0] == rx_id:
                    me = self._rx_ext.get(rx_id)
                    if me is None:
                        return msg.data[4:]
                    if len(msg.data) > 5 and msg.data[4] == me:
                        return msg.data[5:]

    def request_functional(self, tx_id: int, payload: bytes,
                           timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        record = {"t": time.time(), "kind": "functional", "tx": f"{tx_id:X}",
                  "req": payload.hex().upper()}
        out: List[Tuple[int, bytes]] = []
        try:
            with self._lock:
                if self.chan is None:
                    raise TransportError("адаптер J2534 не подключён")
                if len(payload) > 7:
                    raise TransportError("общий запрос должен помещаться в один кадр")
                for i in range(8):                 # ответы OBD: 7E8..7EF
                    self._ensure_filter(0x7E0 + i, 0x7E8 + i)
                self.api.clear_rx(self.chan)
                self.api.write_msgs(
                    self.chan,
                    [PtMsg(ISO15765, id_bytes(tx_id) + payload, tx_flags=ISO15765_FRAME_PAD)],
                    max(int(timeout * 1000), 500))
                deadline = time.monotonic() + timeout
                while True:
                    msg = self._read_one(deadline)
                    if msg is None:
                        break
                    out.append((struct.unpack(">I", msg.data[:4])[0], msg.data[4:]))
            record["resp"] = [f"{cid:X}:{p.hex().upper()}" for cid, p in out]
            return out
        except TransportError as exc:
            record["error"] = str(exc)
            raise
        finally:
            self._log(record)

    # -- запись сырой шины ----------------------------------------------------------
    def capture(self, stop: threading.Event, on_frame: FrameSink) -> None:
        """Слушать всю шину, пока не взведут stop. Диагностический канал на это
        время закрывается и потом открывается заново."""
        with self._lock:
            if self.api is None or self.dev is None:
                raise TransportError("адаптер J2534 не подключён")
            if self.chan is not None:
                self.api.disconnect(self.chan)
                self.chan = None
            try:
                chan = self.api.connect(self.dev, CAN, CAN_ID_BOTH, self.bitrate)
            except J2534Error as exc:
                if exc.code != ERR_INVALID_FLAGS:
                    self._connect_iso15765()
                    raise
                chan = self.api.connect(self.dev, CAN, 0, self.bitrate)
            try:
                zero = b"\x00\x00\x00\x00"
                self.api.start_filter(chan, PASS_FILTER, PtMsg(CAN, zero), PtMsg(CAN, zero), None)
                try:                               # отдельно пропускаем 29-битные адреса
                    self.api.start_filter(chan, PASS_FILTER,
                                          PtMsg(CAN, zero, tx_flags=CAN_29BIT_ID),
                                          PtMsg(CAN, zero, tx_flags=CAN_29BIT_ID), None)
                except TransportError:
                    pass
                first: Optional[int] = None
                while not stop.is_set():
                    for msg in self.api.read_msgs(chan, 32, 100):
                        if msg.rx_status & RX_TX_MSG_TYPE or len(msg.data) < 4:
                            continue
                        if first is None:
                            first = msg.timestamp
                        ts = ((msg.timestamp - first) & 0xFFFFFFFF) / 1_000_000.0
                        on_frame(ts, struct.unpack(">I", msg.data[:4])[0], msg.data[4:])
            finally:
                self.api.disconnect(chan)
                self._connect_iso15765()


def _j2534_send_raw(self: "J2534Transport", frames: List[Tuple[int, bytes]], period: float,
                    listen_after: float) -> List[Tuple[float, int, bytes]]:
    """Сырой CAN: отправить кадры как есть и собрать всё, что пришло в ответ."""
    with self._lock:
        if self.api is None or self.dev is None:
            raise TransportError("адаптер J2534 не подключён")
        if self.chan is not None:
            self.api.disconnect(self.chan)
            self.chan = None
        try:
            chan = self.api.connect(self.dev, CAN, CAN_ID_BOTH, self.bitrate)
        except J2534Error as exc:
            if exc.code != ERR_INVALID_FLAGS:
                self._connect_iso15765()
                raise
            chan = self.api.connect(self.dev, CAN, 0, self.bitrate)
        got: List[Tuple[float, int, bytes]] = []
        start = time.monotonic()
        try:
            zero = b"\x00\x00\x00\x00"
            self.api.start_filter(chan, PASS_FILTER, PtMsg(CAN, zero), PtMsg(CAN, zero), None)
            try:
                self.api.start_filter(chan, PASS_FILTER, PtMsg(CAN, zero, tx_flags=CAN_29BIT_ID),
                                      PtMsg(CAN, zero, tx_flags=CAN_29BIT_ID), None)
            except (J2534Error, TransportError):
                pass
            for i, (can_id, data) in enumerate(frames):
                flags = CAN_29BIT_ID if can_id > 0x7FF else 0
                self.api.write_msgs(chan, [PtMsg(CAN, id_bytes(can_id) + data, tx_flags=flags)], 200)
                end = time.monotonic() + (period if i < len(frames) - 1 else listen_after)
                while True:
                    left = end - time.monotonic()
                    for msg in self.api.read_msgs(chan, 32, max(int(left * 1000), 1)):
                        if msg.rx_status & RX_TX_MSG_TYPE or len(msg.data) < 4:
                            continue
                        got.append((time.monotonic() - start, struct.unpack(">I", msg.data[:4])[0],
                                    bytes(msg.data[4:])))
                    if left <= 0:
                        break
        finally:
            self.api.disconnect(chan)
            self._connect_iso15765()
        return got


def _j2534_raw_probe(self: "J2534Transport", items: List[Tuple[int, int, bytes]], timeout: float,
                     check: Callable[[int, int, bytes], bool], wide: bool) -> Dict[int, List[int]]:
    """Сырой CAN: на каждый (ключ, ID, кадр) отправить кадр и собрать, кто ответил.
    check(ID запроса, ID ответа, данные) - это ответ на «тестер на связи»."""
    with self._lock:
        if self.api is None or self.dev is None:
            raise TransportError("адаптер J2534 не подключён")
        if self.chan is not None:
            self.api.disconnect(self.chan)
            self.chan = None
        try:
            chan = self.api.connect(self.dev, CAN, CAN_ID_BOTH, self.bitrate)
        except J2534Error as exc:
            if exc.code != ERR_INVALID_FLAGS:
                self._connect_iso15765()
                raise
            chan = self.api.connect(self.dev, CAN, 0, self.bitrate)
        found: Dict[int, List[int]] = {}
        try:
            zero = b"\x00\x00\x00\x00"
            self.api.start_filter(chan, PASS_FILTER, PtMsg(CAN, zero), PtMsg(CAN, zero), None)
            if wide:                                     # и 29-битные ответы
                try:
                    self.api.start_filter(chan, PASS_FILTER, PtMsg(CAN, zero, tx_flags=CAN_29BIT_ID),
                                          PtMsg(CAN, zero, tx_flags=CAN_29BIT_ID), None)
                except (J2534Error, TransportError):
                    pass
            for key, tx, frame in items:
                flags = CAN_29BIT_ID if tx > 0x7FF else 0
                self.api.write_msgs(chan, [PtMsg(CAN, id_bytes(tx) + frame, tx_flags=flags)], 200)
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    left = max(int((deadline - time.monotonic()) * 1000), 1)
                    for msg in self.api.read_msgs(chan, 16, left):
                        if msg.rx_status & RX_TX_MSG_TYPE or len(msg.data) < 5:
                            continue
                        can_id = struct.unpack(">I", msg.data[:4])[0]
                        if can_id != tx and check(tx, can_id, msg.data[4:]):
                            found.setdefault(key, [])
                            if can_id not in found[key]:
                                found[key].append(can_id)
        finally:
            self.api.disconnect(chan)
            self._connect_iso15765()
        return found


def _j2534_probe(self: "J2534Transport", tx_ids: List[int], timeout: float = 0.05) -> Dict[int, List[int]]:
    from .base import PROBE, probe_reply
    frame = bytes([len(PROBE)]) + PROBE
    frame += bytes([self.pad if self.pad is not None else 0x00]) * (8 - len(frame))
    return _j2534_raw_probe(self, [(tx, tx, frame) for tx in tx_ids], timeout,
                            lambda tx, rx, data: probe_reply(data), any(tx > 0x7FF for tx in tx_ids))


def _j2534_probe_ext(self: "J2534Transport", tester_tx: int, targets: List[int],
                     timeout: float = 0.05) -> Dict[int, List[int]]:
    """BMW: кадр с адреса тестера, первый байт - адрес блока; ответ - с адресом тестера."""
    from .base import PROBE, probe_reply
    pad = self.pad if self.pad is not None else 0x00
    items = []
    for target in targets:
        frame = bytes([target, len(PROBE)]) + PROBE
        items.append((target, tester_tx, frame + bytes([pad]) * (8 - len(frame))))
    me = tester_tx & 0xFF
    return _j2534_raw_probe(self, items, timeout,
                            lambda tx, rx, data: len(data) > 2 and data[0] == me and probe_reply(data[1:]),
                            False)


J2534Transport.probe = _j2534_probe          # type: ignore[attr-defined]
J2534Transport.probe_ext = _j2534_probe_ext  # type: ignore[attr-defined]
J2534Transport.send_raw = _j2534_send_raw    # type: ignore[attr-defined]


class J2534RawCan:
    """Сырой CAN через тот же адаптер J2534: нужен для VW TP2.0 (старые VAG).

    Диагностический канал ISO 15765 на это время закрывается: J2534 обычно не
    даёт держать два канала на одних и тех же контактах.
    """

    def __init__(self, base: "J2534Transport") -> None:
        self.base = base
        self.chan: Optional[int] = None

    def open(self) -> None:
        base = self.base
        base.open()
        with base._lock:
            if base.chan is not None:
                base.api.disconnect(base.chan)
                base.chan = None
            try:
                chan = base.api.connect(base.dev, CAN, CAN_ID_BOTH, base.bitrate)
            except J2534Error as exc:
                if exc.code != ERR_INVALID_FLAGS:
                    raise
                chan = base.api.connect(base.dev, CAN, 0, base.bitrate)
            zero = b"\x00\x00\x00\x00"
            base.api.start_filter(chan, PASS_FILTER, PtMsg(CAN, zero), PtMsg(CAN, zero), None)
            self.chan = chan

    def close(self) -> None:
        with self.base._lock:
            if self.chan is not None and self.base.api is not None:
                self.base.api.disconnect(self.chan)
            self.chan = None
        self.base.close()

    def describe(self) -> str:
        return self.base.describe()

    def voltage(self) -> Optional[float]:
        return self.base.voltage()

    def send_frame(self, can_id: int, data: bytes) -> None:
        if self.chan is None:
            raise TransportError("сырой CAN не открыт")
        flags = CAN_29BIT_ID if can_id > 0x7FF else 0
        self.base.api.write_msgs(self.chan, [PtMsg(CAN, id_bytes(can_id) + data, tx_flags=flags)], 200)

    def recv_frame(self, timeout: float) -> Optional[Tuple[int, bytes]]:
        if self.chan is None:
            return None
        deadline = time.monotonic() + timeout
        while True:
            left_ms = max(int((deadline - time.monotonic()) * 1000), 0)
            msgs = self.base.api.read_msgs(self.chan, 1, left_ms)
            for msg in msgs:
                if msg.rx_status & RX_TX_MSG_TYPE or len(msg.data) < 4:
                    continue
                return struct.unpack(">I", msg.data[:4])[0], msg.data[4:]
            if time.monotonic() >= deadline:
                return None



# ======================== K-line через J2534 (KWP2000 / ISO 9141) ========================
TESTER = 0xF1
OBD_FUNCTIONAL = 0x33           # функциональный адрес OBD на K-line
P3_MAX = 4.5                    # блок забывает сессию примерно через 5 с тишины


def kwp_frame(target: int, payload: bytes, functional: bool = False, source: int = TESTER) -> bytes:
    """Заголовок KWP2000 (ISO 14230-2) с адресами; контрольную сумму добавит адаптер."""
    mode = 0xC0 if functional else 0x80
    if len(payload) <= 0x3F:
        return bytes([mode | len(payload), target, source]) + payload
    return bytes([mode, target, source, len(payload)]) + payload


def kwp_parse(data: bytes) -> Optional[Tuple[int, int, bytes]]:
    """(получатель, отправитель, данные) или None. Лишний хвост (контрольная сумма) отрезаем
    по длине из заголовка - так не важно, оставил её адаптер или нет."""
    if len(data) < 4:
        return None
    fmt = data[0]
    if fmt & 0xC0 == 0:                         # без адресов - не наш формат
        return None
    length, head = fmt & 0x3F, 3
    if length == 0:
        length, head = data[3], 4
    body = data[head:head + length]
    if len(body) < length:
        return None
    return data[1], data[2], body


class J2534KLine(Transport):
    """K-line через J2534: KWP2000 с быстрой или 5-бод инициализацией, либо ISO 9141 (только OBD).

    Блок задаётся адресом KWP: в запросах tx - адрес блока (например 0x10 у ЭБУ Лады),
    rx не используется. Модуль в словаре можно указать как '10:F1'.
    """
    kind = "kline"
    supports_capture = False
    supports_long_requests = True

    def __init__(self, base: "J2534Transport", mode: str = "fast", baud: int = 10400,
                 pin: int = 7) -> None:
        super().__init__()
        if mode not in ("fast", "5baud", "iso9141"):
            raise TransportError("режим K-line: fast, 5baud или iso9141")
        if pin not in KLINE_PINS:
            raise TransportError(f"K-line на пине {pin} не включаю: допустимо {', '.join(map(str, KLINE_PINS))}")
        self.base, self.mode, self.baud, self.pin = base, mode, baud, pin
        self.proto_id = ISO9141 if mode == "iso9141" else ISO14230
        self.chan: Optional[int] = None
        self.target: Optional[int] = None       # с кем открыт обмен
        self.keybytes = b""
        self.last_io = 0.0
        self._lock = threading.RLock()
        self._inbox: Deque[Tuple[int, bytes]] = deque()

    # -- связь ---------------------------------------------------------------------
    def open(self) -> None:
        base = self.base
        base.open()
        with base._lock:
            if base.chan is not None:
                base.api.disconnect(base.chan)
                base.chan = None
            if self.pin == 7:
                proto = ISO9141 if self.mode == "iso9141" else ISO14230
                self.chan = base.api.connect(base.dev, proto, ISO9141_K_LINE_ONLY, self.baud)
            else:                                   # J2534-2: тот же K-line, другой пин разъёма
                proto = ISO9141_PS if self.mode == "iso9141" else ISO14230_PS
                try:
                    self.chan = base.api.connect(base.dev, proto, 0, self.baud)
                except J2534Error as exc:
                    raise TransportError(f"адаптер не умеет K-line на пине {self.pin} (J2534-2): {exc}") from None
                try:
                    base.api.set_config(self.chan, [(J1962_PINS, self.pin << 8)])
                except J2534Error as exc:
                    base.api.disconnect(self.chan)
                    self.chan = None
                    raise TransportError(f"адаптер не переключил K-line на пин {self.pin}: {exc}") from None
            self.proto_id = proto
            one = b"\x00"
            base.api.start_filter(self.chan, PASS_FILTER, PtMsg(proto, one), PtMsg(proto, one), None)
        self.target = None

    def close(self) -> None:
        with self.base._lock:
            if self.chan is not None and self.base.api is not None:
                self.base.api.disconnect(self.chan)
            self.chan = None
        self.base.close()

    def describe(self) -> str:
        how = {"fast": "KWP2000, быстрая инициализация", "5baud": "KWP2000, инициализация 5 бод",
               "iso9141": "ISO 9141 (только OBD)"}[self.mode]
        where = "" if self.pin == 7 else f", пин {self.pin}"
        return f"{self.base.describe().rsplit(', CAN ', 1)[0]}, K-line {self.baud} бод ({how}){where}"

    def voltage(self) -> Optional[float]:
        return self.base.voltage()

    def _proto(self) -> int:
        return self.proto_id

    def _init(self, target: int) -> None:
        """Разбудить блок: StartCommunication быстрым импульсом или адрес на 5 бод."""
        api = self.base.api
        if self.mode == "fast":
            start = PtMsg(self._proto(), kwp_frame(target, b"\x81",
                                               functional=target == OBD_FUNCTIONAL))
            resp = api.fast_init(self.chan, start)
            parsed = kwp_parse(resp.data)
            body = parsed[2] if parsed else resp.data
            if not body or body[0] != 0xC1:
                raise TransportError(f"блок 0x{target:02X} не ответил на StartCommunication "
                                     f"({resp.data.hex(' ').upper() or 'тишина'})")
            self.keybytes = body[1:3]
        else:
            self.keybytes = api.five_baud_init(self.chan, target)
            if not self.keybytes:
                raise TransportError(f"блок 0x{target:02X} не ответил на инициализацию 5 бод")
        self.target = target
        self.last_io = time.monotonic()

    def probe_kline(self, target: int) -> Optional[bytes]:
        """Ответит ли блок на инициализацию: ключевые байты или None. Ничего не меняет."""
        with self._lock:
            if self.chan is None:
                raise TransportError("K-line не открыта")
            try:
                self._init(target)
                return bytes(self.keybytes)
            except TransportError:
                self.target = None
                return None

    def _ensure(self, target: int) -> None:
        if self.chan is None:
            raise TransportError("K-line не открыта")
        if self.target != target or time.monotonic() - self.last_io > P3_MAX:
            self._init(target)

    def _frame(self, target: int, payload: bytes, functional: bool) -> bytes:
        if self.mode == "iso9141":
            return bytes([0x68, 0x6A, TESTER]) + payload
        return kwp_frame(target, payload, functional)

    def _read(self, timeout: float) -> List[Tuple[int, bytes]]:
        """Все сообщения, что успели прийти: (отправитель, данные)."""
        out: List[Tuple[int, bytes]] = []
        msgs = self.base.api.read_msgs(self.chan, 16, max(int(timeout * 1000), 1))
        for msg in msgs:
            if msg.rx_status & RX_TX_MSG_TYPE:
                continue
            if self.mode == "iso9141":
                if len(msg.data) >= 4 and msg.data[0] == 0x48:
                    out.append((msg.data[2], msg.data[3:]))
                continue
            parsed = kwp_parse(msg.data)
            if parsed is not None and parsed[0] == TESTER:
                out.append((parsed[1], parsed[2]))
        if out:
            self.last_io = time.monotonic()
        return out

    # -- интерфейс Transport ------------------------------------------------------------
    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        if self.mode == "iso9141":
            raise TransportError("ISO 9141 здесь только для общего OBD: блоки - через KWP2000")
        if not 0 < tx_id < 0x100:
            raise TransportError(f"на K-line блок задаётся адресом KWP (01..FF), а не 0x{tx_id:X}")
        with self._lock:
            self._ensure(tx_id)
            self.base.api.write_msgs(self.chan, [PtMsg(self._proto(), self._frame(tx_id, payload, False))], 500)
            self.last_io = time.monotonic()
            self._inbox.clear()

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                while self._inbox:
                    src, data = self._inbox.popleft()
                    if src == self.target:
                        return data
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._inbox.extend(self._read(min(left, 0.2)))

    def request_functional(self, tx_id: int, payload: bytes,
                           timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        """Общий OBD-II по K-line: всем блокам сразу (адрес 0x33), ответы от всех."""
        with self._lock:
            if self.mode != "iso9141":
                self._ensure(OBD_FUNCTIONAL)
            elif self.target is None or time.monotonic() - self.last_io > P3_MAX:
                # ISO 9141: блок держит сеанс ~5 с без запросов, потом заново адрес 33 на 5 бод
                self.keybytes = self.base.api.five_baud_init(self.chan, OBD_FUNCTIONAL)
                self.target = OBD_FUNCTIONAL
                self.last_io = time.monotonic()
            self.base.api.write_msgs(self.chan, [PtMsg(self._proto(),
                                     self._frame(OBD_FUNCTIONAL, payload, True))], 500)
            self.last_io = time.monotonic()
            out: List[Tuple[int, bytes]] = []
            deadline = time.monotonic() + max(timeout, 0.3)
            while time.monotonic() < deadline:
                out += self._read(min(deadline - time.monotonic(), 0.1))
            self._trace("functional", tx_id, payload, out)
            return out

    def _trace(self, kind: str, tx: int, payload: bytes, out: List[Tuple[int, bytes]]) -> None:
        if self.journal is not None and not self.journal_mute:
            self.journal({"t": time.time(), "kind": kind, "tx": f"{tx:X}", "req": payload.hex().upper(),
                          "resp": [f"{src:X}:{d.hex().upper()}" for src, d in out]})


class J2534J1850(Transport):
    """SAE J1850 через J2534: VPW (GM, Chrysler ~1996-2007, 10,4 кбит/с) и PWM (Ford ~1996-2004,
    41,6 кбит/с). Общий OBD-II (режимы 01-0A) - как на K-line; блок по адресу (10 - мотор у GM/Ford)
    - физическим заголовком (VPW 6C xx F1, PWM C4 xx F1), это расширенная диагностика марки.

    Заголовок 3 байта: приоритет/тип, кому, от кого. Общий запрос: VPW 68 6A F1, PWM 61 6A F1;
    ответы: VPW 48 6B <блок>, PWM 41 6B <блок>. CRC добавляет и убирает адаптер (ExtraDataIndex)."""
    kind = "j1850"
    supports_capture = False
    is_can = False                     # формат ответов OBD - как на K-line (без счётчика в 43)

    MODES = {"vpw": (J1850VPW, 10400, 0x68, 0x48, 0x6C), "pwm": (J1850PWM, 41600, 0x61, 0x41, 0xC4)}

    def __init__(self, base: "J2534Transport", mode: str = "vpw") -> None:
        super().__init__()
        if mode not in self.MODES:
            raise TransportError("J1850: режим 'vpw' (GM, Chrysler) или 'pwm' (Ford)")
        self.base, self.mode = base, mode
        self.proto_id, self.baud, self.func_head, self.resp_head, self.phys_head = self.MODES[mode]
        self.chan: Optional[int] = None
        self.notes: List[str] = []
        self.target: Optional[int] = None
        self._lock = threading.RLock()
        self._inbox: Deque[Tuple[int, bytes]] = deque()

    def open(self) -> None:
        base = self.base
        base.open()
        with base._lock:
            if base.chan is not None:
                base.api.disconnect(base.chan)
                base.chan = None
            try:
                self.chan = base.api.connect(base.dev, self.proto_id, 0, self.baud)
            except J2534Error as exc:
                raise TransportError(f"адаптер не умеет J1850 {self.mode.upper()}: {exc}") from None
            one = b"\x00"
            base.api.start_filter(self.chan, PASS_FILTER, PtMsg(self.proto_id, one), PtMsg(self.proto_id, one), None)
            if self.mode == "pwm":                       # PWM: свой адрес и приём ответов тестеру (6B)
                try:
                    base.api.set_config(self.chan, [(CFG_NODE_ADDRESS, TESTER)])
                except J2534Error as exc:
                    self.notes.append(f"адрес узла не задан ({exc})")
                try:
                    base.api.funct_table(self.chan, [0x6B])
                except (J2534Error, AttributeError) as exc:
                    self.notes.append(f"таблица функциональных адресов не принята ({exc}) - ответы могут не прийти")

    def close(self) -> None:
        with self.base._lock:
            if self.chan is not None and self.base.api is not None:
                self.base.api.disconnect(self.chan)
            self.chan = None
        self.base.close()

    def describe(self) -> str:
        how = {"vpw": "VPW 10,4 кбит/с (GM, Chrysler)", "pwm": "PWM 41,6 кбит/с (Ford)"}[self.mode]
        extra = f" [{'; '.join(self.notes)}]" if self.notes else ""
        head = self.base.describe().rsplit(", CAN ", 1)[0]          # CAN тут не при чём
        return f"{head}, J1850 {how}{extra}"

    def voltage(self) -> Optional[float]:
        return self.base.voltage()

    def _read(self, timeout: float) -> List[Tuple[int, bytes]]:
        out: List[Tuple[int, bytes]] = []
        for msg in self.base.api.read_msgs(self.chan, 16, max(int(timeout * 1000), 1)):
            if msg.rx_status & RX_TX_MSG_TYPE:
                continue
            data = msg.data[:msg.extra] if getattr(msg, "extra", 0) else msg.data
            if len(data) >= 4 and data[1] in (0x6B, TESTER):     # нам: функционально (6B) или лично (F1)
                out.append((data[2], data[3:]))
        return out

    def _send(self, tx_id: int, rx_id: int, payload: bytes, timeout: float) -> None:
        if not 0 < tx_id < 0x100:
            raise TransportError(f"на J1850 блок задаётся адресом (01..FF, мотор обычно 10), а не 0x{tx_id:X}")
        with self._lock:
            if self.chan is None:
                raise TransportError("J1850 не открыта")
            self.base.api.write_msgs(self.chan, [PtMsg(self.proto_id, bytes([self.phys_head, tx_id, TESTER]) + payload)], 500)
            self.target = tx_id
            self._inbox.clear()

    def _recv(self, rx_id: int, timeout: float) -> Optional[bytes]:
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                while self._inbox:
                    src, data = self._inbox.popleft()
                    if src == self.target:
                        return data
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._inbox.extend(self._read(min(left, 0.2)))

    def request_functional(self, tx_id: int, payload: bytes, timeout: float = 1.0) -> List[Tuple[int, bytes]]:
        with self._lock:
            if self.chan is None:
                raise TransportError("J1850 не открыта")
            self.base.api.write_msgs(self.chan, [PtMsg(self.proto_id, bytes([self.func_head, 0x6A, TESTER]) + payload)], 500)
            out: List[Tuple[int, bytes]] = []
            deadline = time.monotonic() + max(timeout, 0.3)
            while time.monotonic() < deadline:
                out += self._read(min(deadline - time.monotonic(), 0.1))
            if self.journal is not None and not self.journal_mute:
                self.journal({"t": time.time(), "kind": "functional", "tx": f"{tx_id:X}", "req": payload.hex().upper(),
                              "resp": [f"{src:X}:{d.hex().upper()}" for src, d in out]})
            return out
