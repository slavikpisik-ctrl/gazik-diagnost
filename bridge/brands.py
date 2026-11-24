"""Словари марок: какие блоки на каких адресах живут.

Словарь лежит в brands/<марка>/modules.json. Мост сам ничего про марки не
знает - только читает эти файлы, поэтому новая марка добавляется без правки кода.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional


def home_dir() -> Path:
    """Корень проекта (папка, где лежат bridge/, brands/, logs/)."""
    env = os.environ.get("AUTODIAG_HOME")
    return Path(env) if env else Path(__file__).resolve().parent.parent


@dataclass
class Module:
    key: str
    name: str
    tx: int
    rx: int
    addr: str = ""            # "адресное слово" марки, если есть (у VAG: 01, 03, 53...)
    core: bool = False        # входит в быстрый опрос
    ext: Optional[int] = None  # расширенная адресация ISO-TP (BMW): адрес блока первым байтом кадра
    e_name: str = ""          # BMW E-серия (блок отвечает по KWP2000): у адреса другое назначение

    def label_as(self, kwp: bool) -> str:
        """Подпись с учётом поколения: BMW E-серия отвечает по KWP2000, и адрес там значит другое."""
        if not (kwp and self.e_name):
            return self.label
        where = f"{self.tx:03X}->{self.rx:03X}" + (f", адрес {self.ext:02X}" if self.ext is not None else "")
        return f"{self.e_name} ({where})"

    @property
    def label(self) -> str:
        addr = f"[{self.addr}] " if self.addr else ""
        where = f"{self.tx:03X}->{self.rx:03X}"
        if self.ext is not None:
            where += f", адрес {self.ext:02X}"
        return f"{addr}{self.name} ({where})"


class BrandError(Exception):
    pass


class BrandTable:
    def __init__(self, brand: str, modules: List[Module], pad: Optional[int],
                 title: str = "", tp20: Optional[Dict[int, str]] = None,
                 ident: Optional[List[bytes]] = None, dtc_style: str = "") -> None:
        self.brand = brand
        self.ident = ident or []        # запросы опознания марки, если блок не отвечает на UDS F187
        self.modules = modules
        self.pad = pad
        self.title = title or brand
        self.tp20 = tp20 or {}
        # "maker_hex" - коды показывать номером производителя (BMW: 480A14), а не как P/C/B/U
        self.dtc_style = dtc_style
        # K-line: что значат блоки данных KWP (21 xx) у известных ЭБУ: {адрес: {"lids": {...}}}
        self.kline_live: dict = {}

    @property
    def has_ext(self) -> bool:
        return any(m.ext is not None for m in self.modules)

    def apply(self, transport) -> None:
        """Настроить адаптер под марку: добивка кадров и расширенная адресация блоков."""
        transport.pad = self.pad
        for m in self.modules:
            if m.ext is not None:
                transport.ext_addr[(m.tx, m.rx)] = m.ext
                transport.ext_testers.add(m.tx)

    def by_tx(self, tx: int) -> Optional[Module]:
        for m in self.modules:
            if m.tx == tx:
                return m
        return None

    def by_pair(self, tx: int, rx: int) -> Optional[Module]:
        for m in self.modules:
            if m.tx == tx and m.rx == rx:
                return m
        return None

    def by_ext(self, ext: int) -> Optional[Module]:
        for m in self.modules:
            if m.ext == ext:
                return m
        return None

    def by_rx(self, rx: int) -> Optional[Module]:
        for m in self.modules:
            if m.rx == rx:
                return m
        return None

    def find(self, ref: str) -> Module:
        """Найти блок по ключу, адресному слову, адресу CAN или части названия.

        Запись '7A0:7A8' задаёт пару адресов напрямую (блок не из словаря).
        """
        text = ref.strip()
        low = text.lower()
        if ":" in text:
            a, b = text.split(":", 1)
            try:
                tx, rx = int(a, 16), int(b, 16)
            except ValueError:
                raise BrandError(f"не разобрать пару адресов '{ref}' (пример: 7A0:7A8)") from None
            known = self.by_pair(tx, rx)
            if known is not None:
                return known
            ext = None
            if any(m.ext is not None and m.tx == tx for m in self.modules) and 0x600 <= rx <= 0x6FF:
                ext = rx & 0xFF                 # BMW: ответ 600 + адрес блока
            return Module("custom", "блок вне словаря", tx, rx, ext=ext)
        for m in self.modules:
            if low == m.key.lower():
                return m
        if low.startswith("0x") or (len(low) == 3 and all(c in "0123456789abcdef" for c in low)):
            try:
                tx = int(low, 16)
            except ValueError:
                tx = -1
            found = self.by_tx(tx)
            if found:
                return found
        for m in self.modules:
            if m.addr and low == m.addr.lower():
                return m
        matches = [m for m in self.modules if low in m.name.lower()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            names = ", ".join(m.key for m in matches[:8])
            raise BrandError(f"'{ref}' подходит к нескольким блокам: {names}. Уточни ключ.")
        raise BrandError(
            f"в словаре марки '{self.brand}' нет блока '{ref}'. "
            "Можно задать адреса напрямую: 'tx:rx', например 7A0:7A8.")


def _num(value) -> int:
    return int(value, 16) if isinstance(value, str) else int(value)


def load_brand(brand: str, home: Optional[Path] = None) -> BrandTable:
    folder = (home or home_dir()) / "brands" / brand.strip().lower()
    path = folder / "modules.json"
    if not path.is_file():
        available = available_brands(home)
        raise BrandError(
            f"словаря марки '{brand}' нет (brands/{brand}/modules.json). "
            f"Есть: {', '.join(available) or 'ни одной'}.")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        modules = [Module(key=m["key"], name=m["name"], tx=_num(m["tx"]), rx=_num(m["rx"]),
                          addr=str(m.get("addr", "") or ""), core=bool(m.get("core", False)),
                          ext=None if m.get("ext") is None else _num(m["ext"]),
                          e_name=str(m.get("e_name", "") or ""))
                   for m in raw["modules"]]
        pad = raw.get("pad", "0x55")
        tp20 = {_num(k): v for k, v in (raw.get("tp20_addresses") or {}).items()}
        ident = [bytes.fromhex(x.replace(" ", "")) for x in raw.get("ident", [])]
        table = BrandTable(raw.get("brand", brand), modules,
                           None if pad is None else _num(pad), raw.get("title", ""), tp20, ident,
                           str(raw.get("dtc_style", "") or ""))
        table.kline_live = raw.get("kline_live") or {}
        return table
    except (KeyError, ValueError, TypeError) as exc:
        raise BrandError(f"словарь {path} испорчен: {exc}") from None


def available_brands(home: Optional[Path] = None) -> List[str]:
    root = (home or home_dir()) / "brands"
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir()
                  if p.is_dir() and not p.name.startswith("_")
                  and (p / "modules.json").is_file())
