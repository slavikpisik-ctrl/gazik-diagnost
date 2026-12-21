"""Подсказки по железу, когда адаптер не виден: Windows знает про устройство, но COM-порта нет.

Частая история: ELM327 USB воткнут, а драйвера переходника (CH340, FTDI, PL2303, CP210x)
нет - в диспетчере устройств он «с жёлтым знаком», и мост его не видит. Здесь мы спрашиваем
у Windows список устройств с ошибкой и узнаём переходники по коду производителя (VID).
Только чтение: ничего не ставим и не меняем.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

# VID -> (чип, где взять драйвер)
CHIPS = {
    "1A86": ("CH340/CH341", "драйвер CH341SER с сайта производителя чипа WCH (wch-ic.com)"),
    "0403": ("FTDI", "драйвер VCP с сайта ftdichip.com"),
    "067B": ("PL2303", "драйвер Prolific PL2303 (на дешёвых клонах - старая версия драйвера)"),
    "10C4": ("CP210x", "драйвер CP210x VCP с сайта Silicon Labs"),
}

# J2534-адаптеры по имени устройства в Windows (у них свой USB, не переходник на COM-порт)
J2534_NAMES = (("scanmatik", "Сканматик", "программа Scanmatik с scanmatik.ru (J2534-драйвер ставится вместе с ней; "
                "версия должна совпасть с прошивкой адаптера)"),
               ("sm2", "Сканматик", "программа Scanmatik (J2534-драйвер ставится вместе с ней)"),
               ("openport", "Tactrix Openport", "драйвер Openport 2.0 с tactrix.com"),
               ("tactrix", "Tactrix Openport", "драйвер Openport 2.0 с tactrix.com"),
               ("mongoose", "Drew Mongoose", "драйвер Mongoose с сайта Drew Technologies"),
               ("vcx", "VXDIAG VCX", "VX Manager с сайта vxdiag"),
               ("mdi", "GM MDI", "драйвер MDI из GDS2/Techline"))

_UTF8 = "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
PS_CMD = (_UTF8 + "Get-PnpDevice -PresentOnly | Where-Object { $_.Status -ne 'OK' -or $_.Class -eq 'Ports' "
          "-or $_.InstanceId -like 'USB\\VID_*' "
          "-or $_.FriendlyName -match 'scanmatik|sm2|openport|tactrix|mongoose|vcx|j2534|passthru' } | "
          "Select-Object FriendlyName,Status,Class,InstanceId | ConvertTo-Json -Compress")
USB_ID = re.compile(r"^(?:USB\\|FTDIBUS\\(?:COMPORT&)?)VID_([0-9A-F]{4})[&+]PID_([0-9A-F]{4})(?:[&+\\]|$)")


def parse_devices(raw: str) -> List[dict]:
    """JSON от Get-PnpDevice (объект или список) -> список словарей."""
    raw = (raw or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [d for d in data if isinstance(d, dict)]


def _is_vasya(name: str, instance: str) -> bool:
    return ("VID_0403&PID_FA3F" in instance or
            re.search(r"car2diag|вася диагност|vasya diagnost", name, re.I) is not None)


def _is_openport(instance: str) -> bool:
    usb = USB_ID.match(instance)
    return usb is not None and usb.groups() == ("0403", "CC4D")


def _is_scanmatik_ndis(instance: str) -> bool:
    usb = USB_ID.match(instance)
    return usb is not None and usb.group(1) == "20A2" and usb.group(2) in ("0001", "0002")


def _cached_usb_package(cache: Path, instance: str, build: int, arch: str) -> Optional[str]:
    match = USB_ID.match(instance)
    if not match:
        return None
    key = ":".join(match.groups())
    for metadata in sorted(cache.glob("*.json")):
        try:
            record = json.loads(metadata.read_text(encoding="utf-8-sig"))
            if not isinstance(record, dict) or record.get("catalog_signature") != "Valid":
                continue
            ids = record.get("usb_ids")
            min_build = record.get("min_windows_build")
            if (not isinstance(ids, list) or key not in ids or record.get("architecture") != arch
                    or not isinstance(min_build, int) or build < min_build):
                continue
            name = record.get("package")
            if not isinstance(name, str) or not re.fullmatch(r"[\w.-]+\.cab", name, re.I):
                continue
            package = cache / name
            if package.is_symlink():
                continue
            digest = hashlib.sha256()
            with package.open("rb") as stream:
                for block in iter(lambda: stream.read(65536), b""):
                    digest.update(block)
            if digest.hexdigest().upper() == record.get("sha256"):
                return name
        except (OSError, ValueError):
            continue
    return None


def hints_from(devices: List[dict], *, cache: Optional[Path] = None, build: int = 0, arch: str = "") -> List[str]:
    """Что сказать человеку по списку устройств."""
    out: List[str] = []
    for d in devices:
        name = str(d.get("FriendlyName") or "устройство без имени")
        status = str(d.get("Status") or "")
        inst = str(d.get("InstanceId") or "").upper()
        if _is_vasya(name, inst):
            state = "виден Windows" if status.upper() == "OK" else "Windows сообщает об ошибке драйвера"
            out.append(f"ВАСЯ Диагност («{name}», {state}): нужен фирменный драйвер из установщика. "
                       "Отчёты программы читает vasya_report.")
            continue
        if _is_openport(inst):
            state = "виден Windows" if status.upper() == "OK" else "Windows сообщает об ошибке драйвера"
            out.append(f"Tactrix Openport 2.0 («{name}», {state}): нужен J2534-драйвер. "
                       "Пакеты Tactrix и OPTA WinUSB перечислены в docs/adapter-compatibility.md.")
            continue
        if _is_scanmatik_ndis(inst):
            state = "виден Windows" if status.upper() == "OK" else "Windows сообщает об ошибке драйвера"
            out.append(f"Сканматик USB-NDIS («{name}», {state}). Для этого USB ID предусмотрен "
                       "драйвер из установщика Сканматик. Пакеты перечислены в docs/adapter-compatibility.md.")
            continue
        vid = re.search(r"VID_([0-9A-F]{4})", inst)
        chip = CHIPS.get(vid.group(1)) if vid else None
        j2534 = next((j for j in J2534_NAMES if j[0] in name.lower()), None)
        if j2534:
            state = "без драйвера или с ошибкой" if status.upper() != "OK" else "виден Windows"
            out.append(f"{j2534[1]} воткнут («{name}», {state}). Для работы с мостом нужен J2534-драйвер: "
                       f"{j2534[2]}; потом SETUP.bat ещё раз.")
            continue
        if status.upper() != "OK":
            if chip:
                package = _cached_usb_package(cache, inst, build, arch) if cache is not None else None
                driver = (f"Подходящий пакет есть в logs/adapter_drivers/{package}."
                          if package else f"Нужен {chip[1]}, потом передёрнуть адаптер.")
                out.append(f"Вижу USB-переходник {chip[0]} («{name}»), но он без драйвера или с ошибкой: "
                           f"{driver}")
            elif name.casefold() in ("obdlink mx+", "obdlink lx") and inst.startswith("BTHENUM\\"):
                out.append(f"Windows сообщает об ошибке Bluetooth у «{name}». Нажми Pair на адаптере "
                           "и выбери его в настройках Bluetooth Windows. Когда появится исходящий COM-порт, "
                           "укажи его в connect(adapter='elm327', port='COM…').")
            elif "BTHENUM" in inst or "BLUETOOTH" in name.upper():
                out.append(f"Bluetooth-устройство «{name}» с ошибкой ({status}): удали его в "
                           f"«Параметры - Bluetooth» и привяжи заново (PIN обычно 1234 или 0000).")
            elif inst.startswith("USB\\"):
                ids = vid.group(0) if vid else ""
                pid = re.search(r"PID_([0-9A-F]{4})", inst)
                out.append(f"USB-устройство без драйвера: «{name}» ({ids}{' ' + pid.group(0) if pid else ''}) - "
                           f"если это адаптер, ему нужен драйвер производителя.")
        elif str(d.get("Class") or "") == "Ports" and chip:
            out.append(f"COM-порт «{name}» на чипе {chip[0]} в порядке - если мост его не видит, "
                       f"закрой другие программы диагностики, они могли занять порт.")
    return out


def _windows_hints(devices: List[dict], home: Optional[Path]) -> List[str]:
    if home is None:
        return hints_from(devices)
    arch = (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE") or "").upper()
    return hints_from(devices, cache=home / "logs" / "adapter_drivers", build=sys.getwindowsversion().build, arch=arch)


def windows_hints(timeout: float = 8.0, *, home: Optional[Path] = None) -> List[str]:
    """Спросить Windows. На других системах или при ошибке - пустой список."""
    if sys.platform != "win32":
        return []
    try:
        return _windows_hints(parse_devices(_run_ps(PS_CMD, timeout)), home)
    except (OSError, subprocess.SubprocessError):
        return []


def windows_inventory(home: Path, *, include_hints: bool, timeout: float = 10.0) -> Tuple[Optional[List[str]], List[str]]:
    """Один снимок устройств для списка USB и подсказок об адаптерах."""
    if sys.platform != "win32":
        return None, []
    try:
        devices = parse_devices(_run_ps(PS_CMD, timeout))
    except (OSError, subprocess.SubprocessError):
        return None, []
    usb = [device for device in devices if str(device.get("InstanceId", "")).upper().startswith("USB\\VID_")]
    return usb_lines(usb), _windows_hints(devices, home) if include_hints else []


# Все USB-устройства с кодом производителя: видно, дошёл ли адаптер до Windows вообще
PS_USB = (_UTF8 + "Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\\VID_*' } | "
          "Select-Object FriendlyName,Status,Class,InstanceId | ConvertTo-Json -Compress")
# Что точно не адаптер: встроенное железо ноутбука
_BORING = re.compile(r"hub|концентратор|camera|камер|webcam|fingerprint|отпечат|biometric|bluetooth|"
                     r"touch|сенсорн|keyboard|клавиатур|mouse|мыш|wireless|беспровод|card reader|"
                     r"кардридер|realtek usb 2.0 card|audio|звук|ir camera", re.I)


def _run_ps(cmd: str, timeout: float) -> str:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
                         stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, creationflags=flags)
    for enc in ("utf-8", "cp866", "cp1251"):
        try:
            return res.stdout.decode(enc)
        except UnicodeDecodeError:
            continue
    return ""


def usb_lines(devices: List[dict], everything: bool = False) -> List[str]:
    """USB-устройства по-человечески: «имя» VID/PID, класс, состояние. Встроенное железо - мимо.
    У составного устройства в скобках - из чего оно (интерфейсы с тем же VID/PID)."""
    out: List[str] = []
    seen = set()
    parts: dict = {}
    for d in devices:
        inst = str(d.get("InstanceId") or "").upper()
        m = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})&MI_", inst)
        if m:
            parts.setdefault((m.group(1), m.group(2)), []).append(
                f"{d.get('FriendlyName') or '?'} [{d.get('Class') or '?'}]")
    for d in devices:
        inst = str(d.get("InstanceId") or "").upper()
        m = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", inst)
        if not m:
            continue
        name = str(d.get("FriendlyName") or "без имени")
        cls = str(d.get("Class") or "")
        status = str(d.get("Status") or "")
        key = (m.group(1), m.group(2), name)
        if key in seen:
            continue
        seen.add(key)
        if not everything and status.upper() == "OK" and (_BORING.search(name) or cls in ("Bluetooth", "Camera",
                                                                                        "Image", "Biometric",
                                                                                        "Keyboard", "Mouse",
                                                                                        "AudioEndpoint",
                                                                                        "MEDIA")):
            continue
        if "&MI_" in inst and not everything:
            continue                       # интерфейс - покажем в скобках у своего устройства
        chip = CHIPS.get(m.group(1))
        if _is_vasya(name, inst):
            tag = " - ВАСЯ Диагност, фирменный драйвер и программа; отчёты читает vasya_report"
        elif _is_openport(inst):
            tag = " - Tactrix Openport 2.0 (J2534)"
        elif _is_scanmatik_ndis(inst):
            tag = " - Сканматик USB-NDIS"
        else:
            tag = f" - чип {chip[0]}" if chip else ""
        state = "" if status.upper() == "OK" else f", ОШИБКА/без драйвера ({status})"
        inner = parts.get((m.group(1), m.group(2)))
        sub = f" (внутри: {'; '.join(inner[:4])})" if inner and "&MI_" not in inst else ""
        out.append(f"«{name}» VID_{m.group(1)} PID_{m.group(2)}, {cls or 'класс ?'}{state}{tag}{sub}")
    return out


# Был ли Сканматик в этой Windows вообще и стоит ли его USB-драйвер (только чтение)
PS_TRACE = (_UTF8 + "$d = Get-PnpDevice | Where-Object { $_.FriendlyName -match 'scanmatik|sm2|sm 2|sm3|j2534' "
            "-or $_.Manufacturer -match 'scanmatik' } | Select-Object FriendlyName,Status,Class,InstanceId,Present; "
            "$p = (pnputil /enum-drivers | Out-String); "
            "@{dev=@($d); drv=$p} | ConvertTo-Json -Compress -Depth 3")


def trace_lines(raw: str) -> List[str]:
    try:
        data = json.loads((raw or "").strip() or "{}")
    except ValueError:
        return []
    out: List[str] = []
    for d in data.get("dev") or []:
        if not isinstance(d, dict):
            continue
        where = "сейчас воткнут" if d.get("Present") else "был раньше, сейчас не воткнут"
        out.append(f"устройство «{d.get('FriendlyName')}» [{d.get('Class')}] {d.get('InstanceId')} - {where}, "
                   f"{d.get('Status')}")
    blocks = re.split(r"\r?\n\s*\r?\n", str(data.get("drv") or ""))
    for b in blocks:
        if re.search(r"scanmatik|sm2|smusb|sm_usb", b, re.I):
            out.append("драйвер: " + " | ".join(x.strip() for x in b.strip().splitlines() if x.strip()))
    return out


def scanmatik_trace(timeout: float = 15.0) -> Optional[List[str]]:
    if sys.platform != "win32":
        return None
    try:
        return trace_lines(_run_ps(PS_TRACE, timeout))
    except (OSError, subprocess.SubprocessError):
        return None


def windows_usb(timeout: float = 10.0, everything: bool = False) -> Optional[List[str]]:
    """None - не Windows или PowerShell не ответил."""
    if sys.platform != "win32":
        return None
    try:
        return usb_lines(parse_devices(_run_ps(PS_USB, timeout)), everything)
    except (OSError, subprocess.SubprocessError):
        return None
