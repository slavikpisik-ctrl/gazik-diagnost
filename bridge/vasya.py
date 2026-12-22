"""Локальное чтение текстовых диагностических отчётов ВАСИ / VCDS."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .monitor import VIN

MAX_BYTES = 1024 * 1024
SECTION = re.compile(r"^(?:адрес|контроллер|address|adresse)\s+([0-9A-F]{2})\s*[:\-]\s*(.*)$", re.I)
IDENTITY = re.compile(
    r"^(?:номер детали(?: (?:контроллера|ПО|блока))?|part no\.?(?: (?:sw|hw))?|"
    r"номер блока(?: управления)?|компонент(?: и/или версия)?|component|bauteil|"
    r"teilenummer(?: (?:sw|hw))?|hw|sw|hardware|revision|ревизия|"
    r"dataset number|datensatznummer|номер набора данных|"
    r"asam[ -]+(?:dataset|datensatz|набор данных)|набор данных asam|(?:файл )?rod)\s*:", re.I
)
NUMBERED_CODE = re.compile(r"^\d{5,6}\s+[-–—]\s+\S")
SAE_CODE = re.compile(r"^[PCBU][0-3][0-9A-F]{3}(?:\s*[-–—:]|\s+[0-9A-F]{2}\b|$)", re.I)
DETAIL = re.compile(
    r"^(?:IDE[0-9]+(?:-[A-Z]{3}[0-9]+)*\s+)?"
    r"(?:обороты|частота вращения|об/мин|крут\.?\s*момент|скорость|напряжение|давление|температура|"
    r"нагрузка|частота ошибки|статус ошибки|пробег|дата|время|rpm|engine speed|torque|speed|voltage|"
    r"engine rpm|pressure|absolute pres(?:sure)?|(?:fuel rail|fuel high|rail) pressure|temperature|load|"
    r"fault frequency|fault status|mileage|date|time|motordrehzahl|kraftstoffhochdruck|rail(?:druck|druckregelung)|"
    r"fehlerstatus|fehlerhäufigkeit|kilometerstand|temperatur)\b[^:]*:", re.I
)
CLEAN = re.compile(r"^(?:коды? (?:неисправност[еи]й|ошибок) не найдены|неисправност[еи]й не найдено|"
                   r"ошибок нет|no fault codes? found|kein fehlercode gefunden)", re.I)


@dataclass
class Fault:
    record: str
    sae: str = ""
    details: list[str] = field(default_factory=list)


@dataclass
class ModuleReport:
    address: str
    title: str
    identity: list[str] = field(default_factory=list)
    faults: list[Fault] = field(default_factory=list)
    clean: bool = False


def parse(text: str) -> list[ModuleReport]:
    modules: list[ModuleReport] = []
    current: ModuleReport | None = None
    fault: Fault | None = None
    numbered_code = False
    for source in text.splitlines():
        line = VIN.sub("[VIN скрыт]", source.strip())[:280]
        section = SECTION.match(line)
        if section:
            current = ModuleReport(section[1].upper(), section[2])
            modules.append(current)
            fault = None
        elif current is None:
            continue
        elif IDENTITY.match(line):
            current.identity.append(line)
        elif CLEAN.match(line):
            current.clean = True
            fault = None
        elif NUMBERED_CODE.match(line):
            fault = Fault(line)
            current.faults.append(fault)
            numbered_code = True
        elif SAE_CODE.match(line):
            if fault is not None and numbered_code:
                fault.sae = line
            else:
                fault = Fault(line)
                current.faults.append(fault)
            numbered_code = False
        elif fault is not None and DETAIL.match(line):
            fault.details.append(line)
            numbered_code = False
    return modules


def _read(path: Path) -> str:
    with path.open("rb") as file:
        raw = file.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("текстовый отчёт больше 1 МБ")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1251", errors="replace")


def _reports(home: Path) -> list[Path]:
    roots = [home / "logs" / "vasya"]
    if os.name == "nt":
        drive = Path(os.environ.get("SystemDrive", "C:") + "/")
        for app in ("ВАСЯ диагност", "Program Files/ВАСЯ диагност R", "Program Files (x86)/ВАСЯ диагност R"):
            roots.extend((drive / app / folder for folder in ("cars", "Logs")))
        roots.append(drive / "Ross-Tech" / "VCDS" / "Logs")
    paths = {}
    for root in roots:
        for path in root.glob("*.txt"):
            try:
                if path.is_file() and not path.is_symlink():
                    paths[path.resolve()] = path.stat().st_mtime
            except OSError:
                continue
    return sorted(paths, key=paths.__getitem__, reverse=True)


def read_report(home: Path, name: str, module: str, report_text: str) -> str:
    address = module.strip().upper()
    if address and not re.fullmatch(r"[0-9A-F]{2}", address):
        raise ValueError("адрес блока укажи двумя символами, например 01 или 03")
    label = "вставленный текст"
    if name and report_text:
        raise ValueError("укажи имя файла или передай текст отчёта")
    if report_text:
        if len(report_text.encode("utf-8")) > MAX_BYTES:
            raise ValueError("текстовый отчёт больше 1 МБ")
        modules = parse(report_text)
    else:
        if name and ("/" in name or "\\" in name or ":" in name or Path(name).suffix.lower() != ".txt"):
            raise ValueError("укажи только имя текстового файла, например autoscan.txt")
        modules = []
        candidates = _reports(home)
        if not name:
            candidates = candidates[:20]
        for path in candidates:
            if name and path.name.casefold() != name.casefold():
                continue
            try:
                modules = parse(_read(path))
            except (OSError, ValueError):
                if name:
                    raise ValueError("не удалось прочитать отчёт. Проверь, что это текстовый файл до 1 МБ") from None
                continue
            label = VIN.sub("[VIN скрыт]", path.name)
            if modules or name:
                break
    if not modules:
        raise ValueError("отчёт не найден или нет заголовков блоков. Вставь текст ВАСИ или положи .txt в logs/vasya")
    selected = [entry for entry in modules if not address or entry.address == address]
    if not selected:
        raise ValueError(f"в отчёте нет блока {address}")
    fault_count = sum(len(entry.faults) for entry in selected)
    lines = [f"ВАСЯ / VCDS · {label} · блоков {len(selected)}, записей ошибок {fault_count}"]
    for entry in selected:
        lines.append(f"[{entry.address}] {entry.title}".rstrip())
        lines.extend(f"  {item}" for item in entry.identity[:8])
        for item in entry.faults:
            lines.append("  " + item.record + (f" · {item.sae}" if item.sae else ""))
            if item.details:
                lines.append("    Стоп-кадр · " + " · ".join(item.details[:12]))
        if not entry.faults:
            lines.append("  Ошибок нет по отчёту." if entry.clean else "  Записи ошибок в этом разделе не распознаны.")
    if len(lines) > 160:
        lines = lines[:160] + ["Показана часть отчёта. Укажи адрес через module, чтобы открыть один блок."]
    return "\n".join(lines)
