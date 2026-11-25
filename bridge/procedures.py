"""Процедуры: сервисные функции марки как последовательность проверенных команд.

Файл brands/<марка>/learned/<имя>.json:
{
  "title":  "Стояночный тормоз: развести поршни (замена задних колодок)",
  "module": "parking_brake",            ключ блока из modules.json или "7A0:7A8"
  "status": "learned" | "verified",     изучено по записи / проверено на машине
  "source": "logs/captures/x.log, Launch: EPB -> замена колодок",
  "conditions": ["Зарядное подключено", "Зажигание включено, двигатель заглушен"],
  "steps": [
    {"send": "10 03", "expect": "50 03", "say": "расширенная сессия"},
    {"send": "31 01 0F 01", "expect": "71 01 0F 01", "say": "развести поршни", "wait": 3}
  ],
  "finally": [{"send": "10 01", "say": "вернуть блок в обычную сессию"}],
  "notes": "что ещё важно знать"
}
send   - байты запроса; expect - начало правильного ответа (можно не указывать:
тогда годится любой положительный); wait - пауза после шага, с; module - блок
для этого шага, если не тот, что у процедуры.
Шаги 'finally' выполняются всегда: и после успеха, и после остановки.

Черновик процедуры мост собирает из записи шины сам (draft_from_capture),
чтобы байты не переписывались вручную.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .brands import BrandError, BrandTable, Module
from .capture import Decoded
from .safety import Risk, classify
from .transports.base import NoResponse, Transport, TransportError
from .uds import describe_request, hexs, parse_hex, parse_response

MAX_WAIT = 120.0
STATUS_RU = {"learned": "изучено по записи, на машине ещё не запускалось",
             "verified": "проверено на машине"}
# сколько байт положительного ответа повторяют запрос (по сервисам)
ECHO_LEN = {0x10: 2, 0x11: 2, 0x14: 1, 0x19: 2, 0x1A: 2, 0x21: 2, 0x22: 3, 0x27: 2,
            0x28: 2, 0x2E: 3, 0x2F: 3, 0x30: 2, 0x31: 4, 0x3B: 2, 0x3E: 2, 0x85: 2}


class ProcedureError(Exception):
    pass


@dataclass
class Step:
    send: bytes
    expect: Optional[bytes] = None
    say: str = ""
    wait: float = 0.0
    module: str = ""

    def to_json(self) -> dict:
        out: dict = {"send": hexs(self.send)}
        if self.expect:
            out["expect"] = hexs(self.expect)
        out["say"] = self.say or describe_request(self.send)
        if self.wait:
            out["wait"] = self.wait
        if self.module:
            out["module"] = self.module
        return out


@dataclass
class Procedure:
    name: str
    title: str
    module: str
    status: str = "learned"
    source: str = ""
    conditions: List[str] = field(default_factory=list)
    steps: List[Step] = field(default_factory=list)
    final: List[Step] = field(default_factory=list)
    notes: str = ""
    blocked: str = ""          # почему нельзя выполнять (записано при разборе)
    path: Optional[Path] = None

    def to_json(self) -> dict:
        out: dict = {"title": self.title, "module": self.module, "status": self.status,
                     "source": self.source, "conditions": self.conditions,
                     "steps": [s.to_json() for s in self.steps],
                     "finally": [s.to_json() for s in self.final]}
        if self.notes:
            out["notes"] = self.notes
        if self.blocked:
            out["blocked"] = self.blocked
        return out


# --- файлы -----------------------------------------------------------------------------
def safe_name(text: str) -> str:
    name = re.sub(r"[^0-9A-Za-z_-]+", "_", text.strip()).strip("_")[:60]
    if not name:
        raise ProcedureError("пустое имя процедуры (нужны латинские буквы/цифры)")
    return name


def folder(home: Path, brand: str) -> Path:
    return home / "brands" / brand.strip().lower() / "learned"


def _step(raw: dict, where: str) -> Step:
    if not isinstance(raw, dict) or "send" not in raw:
        raise ProcedureError(f"{where}: у шага нет поля send")
    try:
        send = parse_hex(str(raw["send"]))
        expect = parse_hex(str(raw["expect"])) if raw.get("expect") else None
        wait = float(raw.get("wait", 0) or 0)
    except ValueError as exc:
        raise ProcedureError(f"{where}: {exc}") from None
    if not 0 <= wait <= MAX_WAIT:
        raise ProcedureError(f"{where}: пауза {wait} с вне пределов 0..{MAX_WAIT:.0f}")
    return Step(send, expect, str(raw.get("say", "")), wait, str(raw.get("module", "") or ""))


def load(home: Path, brand: str, name: str) -> Procedure:
    path = folder(home, brand) / (safe_name(name) + ".json")
    if not path.is_file():
        have = ", ".join(p.name for p in list_all(home, brand)) or "нет ни одной"
        raise ProcedureError(f"процедуры '{name}' у марки '{brand}' нет. Есть: {have}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ProcedureError(f"файл {path.name} испорчен: {exc}") from None
    if not isinstance(raw, dict):
        raise ProcedureError(f"файл {path.name}: ожидался объект JSON")
    steps = [_step(s, f"шаг {i}") for i, s in enumerate(raw.get("steps") or [], 1)]
    final = [_step(s, f"завершающий шаг {i}") for i, s in enumerate(raw.get("finally") or [], 1)]
    status = str(raw.get("status", "learned"))
    if status not in STATUS_RU:
        raise ProcedureError(f"status должен быть 'learned' или 'verified', а не '{status}'")
    return Procedure(name=path.stem, title=str(raw.get("title", path.stem)),
                     module=str(raw.get("module", "")), status=status,
                     source=str(raw.get("source", "")),
                     conditions=[str(c) for c in raw.get("conditions") or []],
                     steps=steps, final=final, notes=str(raw.get("notes", "")),
                     blocked=str(raw.get("blocked", "")), path=path)


def list_all(home: Path, brand: str) -> List[Procedure]:
    out = []
    root = folder(home, brand)
    for path in sorted(root.glob("*.json")) if root.is_dir() else []:
        try:
            out.append(load(home, brand, path.stem))
        except ProcedureError as exc:
            out.append(Procedure(name=path.stem, title="ФАЙЛ С ОШИБКОЙ", module="",
                                 blocked=str(exc), path=path))
    return out


def save(home: Path, brand: str, proc: Procedure) -> Path:
    root = folder(home, brand)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (safe_name(proc.name) + ".json")
    if path.exists():
        raise ProcedureError(f"процедура '{path.stem}' уже есть: выбери другое имя")
    path.write_text(json.dumps(proc.to_json(), ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    proc.path = path
    return path


# --- проверка перед запуском ------------------------------------------------------------
def problems(proc: Procedure, table: BrandTable) -> List[str]:
    """Почему процедуру нельзя выполнять. Пустой список - можно."""
    out: List[str] = []
    if proc.blocked:
        out.append(proc.blocked)
    if not proc.steps:
        out.append("в процедуре нет шагов")
    for label, steps in (("шаг", proc.steps), ("завершающий шаг", proc.final)):
        for i, st in enumerate(steps, 1):
            try:
                table.find(st.module or proc.module)
            except BrandError as exc:
                out.append(f"{label} {i}: {exc}")
            risk, why = classify(st.send)
            if risk == Risk.BLOCKED:
                out.append(f"{label} {i}: {why}")
            if st.send[:1] == b"\x27":
                out.append(f"{label} {i}: доступ по ключу (27) - записанный ключ к новому "
                           "зерну не подойдёт, повтор не сработает")
    return out


def plan_text(proc: Procedure, table: BrandTable) -> str:
    try:
        m = table.find(proc.module)
        where = m.label
    except BrandError:
        where = proc.module or "блок не указан"
    lines = [f"{proc.title}", f"Блок: {where}", f"Статус: {STATUS_RU.get(proc.status, proc.status)}"]
    if proc.source:
        lines.append(f"Источник: {proc.source}")
    if proc.conditions:
        lines.append("Условия: " + "; ".join(proc.conditions))
    lines.append("Шаги:")
    for i, st in enumerate(proc.steps, 1):
        wait = f", потом пауза {st.wait:g} с" if st.wait else ""
        lines.append(f"  {i}. {st.say or describe_request(st.send)} [{hexs(st.send)}]{wait}")
    if proc.final:
        lines.append("В конце в любом случае: " + "; ".join(
            f"{st.say or describe_request(st.send)} [{hexs(st.send)}]" for st in proc.final))
    if proc.notes:
        lines.append(f"Заметки: {proc.notes}")
    return "\n".join(lines)


# --- выполнение ---------------------------------------------------------------------------
def run(proc: Procedure, table: BrandTable, transport: Transport,
        sleep: Callable[[float], None] = time.sleep) -> Tuple[bool, str]:
    """Выполнить процедуру. Вернуть (успех, отчёт)."""
    bad = problems(proc, table)
    if bad:
        return False, "Процедура не запущена:\n  " + "\n  ".join(bad)
    table.apply(transport)
    lines: List[str] = []
    ok = True

    def one(i: str, st: Step) -> bool:
        m = table.find(st.module or proc.module)
        what = st.say or describe_request(st.send)
        try:
            resp = transport.request(m.tx, m.rx, st.send, 3.0, pending_timeout=30.0)
        except NoResponse as exc:
            lines.append(f"  {i}. {what}: НЕТ ОТВЕТА ({exc})")
            return False
        except TransportError as exc:
            lines.append(f"  {i}. {what}: ОШИБКА СВЯЗИ ({exc})")
            return False
        res = parse_response(st.send, resp)
        if not res.ok:
            lines.append(f"  {i}. {what}: {res.describe()}")
            return False
        if st.expect and not resp.startswith(st.expect):
            lines.append(f"  {i}. {what}: ответ не тот - ждали {hexs(st.expect)}..., "
                         f"пришло {hexs(resp)}")
            return False
        lines.append(f"  {i}. {what}: ок [{hexs(resp[:12])}]")
        if st.wait:
            sleep(st.wait)
        return True

    try:
        for n, st in enumerate(proc.steps, 1):
            if not one(str(n), st):
                ok = False
                lines.append(f"  ОСТАНОВЛЕНО на шаге {n}, следующие шаги не выполнялись.")
                break
    finally:                                   # вернуть блоку управление и сессию - при любом исходе
        for n, st in enumerate(proc.final, 1):
            try:
                one(f"в конце {n}", st)
            except Exception as exc:           # noqa: BLE001 - завершающие шаги не должны рваться
                lines.append(f"  в конце {n}: ошибка {exc}")

    head = f"{'ГОТОВО' if ok else 'НЕ ВЫШЛО'}: {proc.title}"
    if ok and proc.status == "learned":
        head += ("\nЭто был первый запуск изученной процедуры. Если на машине всё произошло "
                 "как надо - отметь её проверенной (status: verified).")
    return ok, head + "\n" + "\n".join(lines)


# --- черновик из записи шины ------------------------------------------------------------------
def draft_from_capture(decoded: Decoded, table: Optional[BrandTable], module: Optional[Module],
                       name: str, title: str, source: str) -> Procedure:
    """Собрать черновик: все действия сканера над одним блоком, по порядку."""
    exchanges = [e for e in decoded.exchanges if e.proto != "obd" and e.request[:1] != b"\x3E"]
    if module is None:
        counts: Dict[Tuple[int, Optional[int], Optional[int]], int] = {}
        for e in exchanges:
            if e.risk != Risk.READ:
                counts[(e.tx, e.rx, e.ext)] = counts.get((e.tx, e.rx, e.ext), 0) + 1
        if not counts:
            raise ProcedureError("в записи нет действий, меняющих состояние: сканер только читал")
        tx, rx, ext = max(counts, key=lambda k: counts[k])
        found = table.by_pair(tx, rx) if table is not None and rx is not None else None
        module = found if found is not None else Module(
            "custom", "блок вне словаря", tx, rx if rx is not None else 0, ext=ext)
    # у BMW у всех блоков один адрес запроса - различаем по адресу блока
    mine = [e for e in exchanges if e.tx == module.tx
            and (module.ext is None or e.ext is None or e.ext == module.ext)
            and (module.ext is not None or e.ext is None)]
    if not mine:
        raise ProcedureError(f"к блоку {module.label} сканер в этой записи не обращался")

    notes: List[str] = []
    blocked = ""
    if any(e.proto == "tp20" for e in mine):
        blocked = ("обмен идёт по VW TP2.0: выполнять такие процедуры мост пока не умеет "
                   "(запись разобрана для изучения)")
    if any(e.request[:1] == b"\x27" for e in mine):
        blocked = blocked or ("сканер получал доступ по ключу (27): простой повтор записанных "
                              "байтов не сработает, нужен алгоритм ключа")

    picked = []
    for e in mine:
        if e.risk == Risk.READ:
            continue                                   # чтения повторять не нужно
        if e.response is None:
            notes.append(f"{hexs(e.request)}: ответа в записи нет, шаг пропущен")
            continue
        if e.response[:1] == b"\x7F":
            code = e.response[2] if len(e.response) > 2 else 0
            notes.append(f"{hexs(e.request)}: блок отказал сканеру (0x{code:02X}), шаг пропущен")
            continue
        picked.append(e)
    if not picked and not blocked:
        raise ProcedureError(f"сканер не выполнил над блоком {module.label} ни одного действия")

    steps: List[Step] = []
    for i, e in enumerate(picked):
        expect = e.response[:ECHO_LEN.get(e.request[0], 1)]
        later = [x.ts for x in mine if x.ts > e.ts]
        gap = (later[0] - e.ts) if later else 0.0
        wait = min(round(gap * 2) / 2, 15.0) if gap > 1.5 else 0.0
        steps.append(Step(e.request, expect, describe_request(e.request), wait))
    final: List[Step] = []
    conditions: List[str] = []
    released = set()
    for st in steps:                                   # управление возвращено самим сканером?
        if st.send[:1] == b"\x2F" and len(st.send) >= 4 and st.send[3] == 0x00:
            released.add(("2F", st.send[1:3]))
        if st.send[:1] == b"\x30" and len(st.send) >= 3 and st.send[2] == 0x00:
            released.add(("30", st.send[1:2]))
    held = []
    for st in steps:
        if st.send[:1] == b"\x2F" and len(st.send) >= 4 and st.send[3] != 0x00:
            key = ("2F", st.send[1:3])
            if key not in released and key not in held:
                held.append(key)
        if st.send[:1] == b"\x30" and len(st.send) >= 3 and st.send[2] not in (0x00, 0x01):
            key = ("30", st.send[1:2])
            if key not in released and key not in held:
                held.append(key)
    for svc, ident in held:                            # исполнительный механизм - всегда вернуть блоку
        if svc == "2F":
            final.append(Step(b"\x2F" + ident + b"\x00", b"\x6F" + ident, "вернуть управление блоку"))
        else:
            final.append(Step(b"\x30" + ident + b"\x00", b"\x70" + ident, "вернуть управление блоку"))
    if any(s.send[:1] in (b"\x2F", b"\x30", b"\x31") for s in steps):
        conditions = ["Зажигание включено, напряжение не ниже 12 В (лучше с зарядным)",
                      "Машина стоит: P / нейтраль, ручник, колёса не крутятся",
                      "У механизмов, которые будут двигаться (вентилятор, клапаны, суппорты), никого нет"]
        if any(s.send[:1] in (b"\x2F", b"\x30") for s in steps):
            title = title or "Тест исполнительного механизма"
            notes.append("тест исполнительного механизма: в конце управление всегда возвращается блоку")
    if any(s.send[:1] == b"\x10" and len(s.send) > 1 and s.send[1] & 0x7F != 0x01 for s in steps):
        final.append(Step(b"\x10\x01", b"\x50\x01", "вернуть блок в обычную сессию"))
    if blocked and not steps:
        steps = [Step(e.request, None, describe_request(e.request)) for e in mine
                 if e.risk != Risk.READ][:50]
    key = module.key if module.key != "custom" else f"{module.tx:03X}:{module.rx:03X}"
    return Procedure(name=safe_name(name), title=title or name, module=key, status="learned",
                     source=source, conditions=conditions, steps=steps, final=final,
                     notes="; ".join(notes), blocked=blocked)
