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
until  - опрос: повторять запрос (обычно 31 03 - «результат процедуры»), пока ответ не начнётся
с until; every - раз в сколько секунд, timeout - не дольше скольких секунд (до 40 минут);
check  - проверка результата (чтение после действия): не тот ответ - «результат не подтвердился»;
ask_value - значение записи (2E) из записи сканера не годится (коды форсунок): новое значение даёт
человек при запуске (procedure_run values='0300=...').
kind   - вид сервисной функции (epb, dpf, throttle, injector, adapt_reset, service_reset): от него
условия по умолчанию и подсказки.
Шаги 'finally' выполняются всегда: и после успеха, и после остановки.
Перед каждой записью параметра (2E) мост читает прежнее значение (22) и кладёт в
logs/backups - откат procedure_undo. Не прочиталось - не пишет.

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
MAX_POLL = 2400.0          # самый долгий опрос результата (регенерация сажевого - до ~40 минут)
LONG_RUN = 40.0            # процедура дольше - выполняется фоном (вызов в Claude обрывается на ~60 с)

# Виды сервисных функций: как узнать по названию, условия по умолчанию, подсказки
KINDS: Dict[str, dict] = {
    "epb": {
        "words": ("ручник", "стояноч", "epb", "колодк", "parking", "суппорт", "развест", "развод", "парковоч"),
        "title": "Стояночный тормоз (электрический): сервисный режим",
        "conditions": ["Машина на ровном месте, колёса подпёрты противооткатами (тормоз будет разведён)",
                       "Зажигание включено, мотор заглушен, напряжение не ниже 12 В (лучше с зарядным)",
                       "Селектор в P (механика - нейтраль), у задних колёс и суппортов никого"],
        "notes": "записать со сканера обе функции: «развести (замена колодок)» и «свести обратно»; "
                 "после замены колодок - свести и проверить ошибки блока",
    },
    "dpf": {
        "words": ("сажев", "dpf", "fap", "фап", "сажи", "регенерац", "regen", "gpf", "opf", "particulate"),
        "title": "Сажевый фильтр: сервисная регенерация",
        "conditions": ["Мотор прогрет (ОЖ от 70 °C), топлива не меньше четверти бака",
                       "На улице или под вытяжкой; у выхлопной трубы ничего горючего и никого",
                       "Не глушить и не уходить до конца: процедура может идти 20-40 минут",
                       "Селектор в P (механика - нейтраль), ручник затянут"],
        "notes": "мост сам опрашивает результат, как сканер; после - ошибки блока и сажа (если есть параметр)",
    },
    "throttle": {
        "words": ("дросс", "throttle", "заслонк", "педал", "холост"),
        "title": "Обучение дроссельной заслонки / холостого хода",
        "conditions": ["Зажигание включено, мотор заглушен (если запись делалась на работающем - "
                       "мотор прогрет и работает)",
                       "Педаль газа не трогать, потребители (фары, обогревы, кондиционер) выключены"],
        "notes": "после обучения - холостой ход: обороты и положение заслонки в норме",
    },
    "injector": {
        "words": ("форсун", "injector", "iqa", "imа", "ima", "c2i", "коды форс"),
        "title": "Запись кодов форсунок",
        "conditions": ["Коды переписать с корпусов НОВЫХ форсунок, сверить номер цилиндра",
                       "Зажигание включено, мотор заглушен, напряжение не ниже 12 В"],
        "notes": "значения кодов в записи сканера - от тех форсунок; при запуске нужны новые коды "
                 "(procedure_run values='DID=код; ...'); прежние значения мост сохранит для отката",
        "ask_value": True,
    },
    "adapt_reset": {
        "words": ("сброс адапт", "адаптац", "adaptation", "обучен", "сцеплен"),
        "title": "Сброс / обучение адаптаций",
        "conditions": ["Зажигание включено, мотор заглушен, напряжение не ниже 12 В"],
        "notes": "после сброса мотору / коробке нужно заново обучиться: спокойная поездка",
    },
    "service_reset": {
        "words": ("интервал", "то сброс", "сброс то", "межсервис", "сервисн", "service reset", "oil reset", "inspection", "масл"),
        "title": "Сброс сервисного интервала",
        "conditions": ["Зажигание включено"],
        "notes": "",
    },
}


def guess_kind(*texts: str) -> str:
    low = " ".join(t.lower() for t in texts if t)
    for kind, spec in KINDS.items():
        if any(w in low for w in spec["words"]):
            return kind
    return ""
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
    until: Optional[bytes] = None      # опрос результата: повторять до такого ответа
    every: float = 1.0
    timeout: float = 0.0
    check: bool = False                # проверка результата (чтение после действия)
    ask_value: bool = False            # запись 2E: значение даёт человек при запуске

    def to_json(self) -> dict:
        out: dict = {"send": hexs(self.send)}
        if self.expect:
            out["expect"] = hexs(self.expect)
        out["say"] = self.say or describe_request(self.send)
        if self.wait:
            out["wait"] = self.wait
        if self.module:
            out["module"] = self.module
        if self.until:
            out.update({"until": hexs(self.until), "every": self.every, "timeout": self.timeout})
        if self.check:
            out["check"] = True
        if self.ask_value:
            out["ask_value"] = True
        return out

    @property
    def is_write(self) -> bool:
        return self.send[:1] == b"\x2E" and len(self.send) >= 3

    @property
    def did(self) -> str:
        return f"{self.send[1]:02X}{self.send[2]:02X}" if len(self.send) >= 3 else ""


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
    kind: str = ""
    module_id: dict = field(default_factory=dict)   # паспорт блока: поставщик, номера (для подбора)

    def to_json(self) -> dict:
        out: dict = {"title": self.title, "module": self.module, "status": self.status,
                     "source": self.source, "conditions": self.conditions,
                     "steps": [s.to_json() for s in self.steps],
                     "finally": [s.to_json() for s in self.final]}
        if self.kind:
            out["kind"] = self.kind
        if self.notes:
            out["notes"] = self.notes
        if self.blocked:
            out["blocked"] = self.blocked
        if self.module_id:
            out["module_id"] = self.module_id
        return out

    @property
    def longest(self) -> float:
        """Сколько процедура может идти, с (паузы + опросы)."""
        return sum(st.wait + (st.timeout if st.until else 0.0) for st in self.steps)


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
    until = None
    every, timeout = 1.0, 0.0
    if raw.get("until"):
        try:
            until = parse_hex(str(raw["until"]))
            every = float(raw.get("every", 1.0) or 1.0)
            timeout = float(raw.get("timeout", 60.0) or 60.0)
        except ValueError as exc:
            raise ProcedureError(f"{where}: {exc}") from None
        if not 0.2 <= every <= 60 or not 1 <= timeout <= MAX_POLL:
            raise ProcedureError(f"{where}: опрос раз в {every} с, не дольше {timeout} с - вне пределов "
                                 f"(0,2..60 с; 1..{MAX_POLL:.0f} с)")
    return Step(send, expect, str(raw.get("say", "")), wait, str(raw.get("module", "") or ""),
                until, every, timeout, bool(raw.get("check")), bool(raw.get("ask_value")))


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
                     blocked=str(raw.get("blocked", "")), path=path, kind=str(raw.get("kind", "")),
                     module_id=raw.get("module_id") if isinstance(raw.get("module_id"), dict) else {})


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


def save(home: Path, brand: str, proc: Procedure, overwrite: bool = False) -> Path:
    root = folder(home, brand)
    root.mkdir(parents=True, exist_ok=True)
    path = root / (safe_name(proc.name) + ".json")
    if path.exists() and not overwrite:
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


def step_text(st: Step) -> str:
    what = st.say or describe_request(st.send)
    out = f"{what} [{hexs(st.send)}]"
    if st.ask_value:
        out = f"{what} [{hexs(st.send[:3])} + НОВОЕ значение при запуске]"
    if st.until:
        out += f", повторять раз в {st.every:g} с до ответа {hexs(st.until)} (не дольше {st.timeout:g} с)"
    if st.check:
        out += " - проверка результата"
    if st.is_write:
        out += " (прежнее значение - в резерв для отката)"
    if st.wait:
        out += f", потом пауза {st.wait:g} с"
    return out


def plan_text(proc: Procedure, table: BrandTable) -> str:
    try:
        m = table.find(proc.module)
        where = m.label
    except BrandError:
        where = proc.module or "блок не указан"
    lines = [f"{proc.title}", f"Блок: {where}", f"Статус: {STATUS_RU.get(proc.status, proc.status)}"]
    if proc.kind in KINDS:
        lines.append(f"Вид: {KINDS[proc.kind]['title']}")
    if proc.source:
        lines.append(f"Источник: {proc.source}")
    if proc.conditions:
        lines.append("Условия: " + "; ".join(proc.conditions))
    lines.append("Шаги:")
    for i, st in enumerate(proc.steps, 1):
        lines.append(f"  {i}. {step_text(st)}")
    if proc.final:
        lines.append("В конце в любом случае: " + "; ".join(
            f"{st.say or describe_request(st.send)} [{hexs(st.send)}]" for st in proc.final))
    if proc.longest > LONG_RUN:
        lines.append(f"Может идти до {proc.longest / 60:.0f} мин - мост выполнит фоном (job_status).")
    if proc.notes:
        lines.append(f"Заметки: {proc.notes}")
    return "\n".join(lines)


def parse_values(text: str) -> Dict[str, bytes]:
    """'0300=AA BB CC; 0301=...' -> {'0300': b'...'}."""
    out: Dict[str, bytes] = {}
    for part in re.split(r"[;\n]+", text or ""):
        if not part.strip():
            continue
        did, sep, val = part.partition("=")
        did = re.sub(r"[^0-9A-Fa-f]", "", did).upper()
        if not sep or len(did) != 4:
            raise ProcedureError(f"значение '{part.strip()}': нужно ИДЕНТИФИКАТОР=байты, например 0300=AA BB CC")
        try:
            out[did] = parse_hex(val)
        except ValueError as exc:
            raise ProcedureError(f"значение для {did}: {exc}") from None
        if not out[did]:
            raise ProcedureError(f"значение для {did} пустое")
    return out


# --- выполнение ---------------------------------------------------------------------------
def run(proc: Procedure, table: BrandTable, transport: Transport,
        sleep: Callable[[float], None] = time.sleep, values: Optional[Dict[str, bytes]] = None,
        backup: Optional[Path] = None, brand: str = "",
        should_stop: Callable[[], bool] = lambda: False,
        progress: Callable[[str], None] = lambda text: None) -> Tuple[bool, str]:
    """Выполнить процедуру. Вернуть (успех, отчёт).

    values - новые значения записей 2E по идентификатору ('0300' -> байты);
    backup - куда сохранить прежние значения записанных параметров (для отката)."""
    bad = problems(proc, table)
    values = dict(values or {})
    writes = {st.did for st in proc.steps if st.is_write}
    extra = sorted(set(values) - writes)
    if extra:
        bad.append("значения для " + ", ".join(extra) + ": таких записей в процедуре нет")
    need = sorted({st.did for st in proc.steps if st.ask_value and st.did not in values})
    if need:
        bad.append("нужны новые значения (values='DID=байты; ...') для: " + ", ".join(need))
    if bad:
        return False, "Процедура не запущена:\n  " + "\n  ".join(bad)
    table.apply(transport)
    lines: List[str] = []
    saved: List[dict] = []
    ok = True

    def ask(m: Module, req: bytes) -> bytes:
        return transport.request(m.tx, m.rx, req, 3.0, pending_timeout=30.0)

    def one(i: str, st: Step) -> bool:
        m = table.find(st.module or proc.module)
        what = st.say or describe_request(st.send)
        send = st.send
        if st.is_write and st.did in values:
            send = st.send[:3] + values[st.did]
        try:
            if st.is_write:                    # прежнее значение - в резерв, иначе не пишем
                read = b"\x22" + st.send[1:3]
                old = ask(m, read)
                res = parse_response(read, old)
                if not res.ok:
                    lines.append(f"  {i}. {what}: прежнее значение {st.did} не прочиталось "
                                 f"({res.describe()}) - без отката не пишу")
                    return False
                saved.append({"module": st.module or proc.module, "did": st.did,
                              "old": hexs(old[3:]), "new": hexs(send[3:])})
            started = time.monotonic()
            while True:
                resp = ask(m, send)
                res = parse_response(send, resp)
                if not res.ok:
                    lines.append(f"  {i}. {what}: {res.describe()}")
                    return False
                if not st.until or resp.startswith(st.until):
                    break
                if should_stop():
                    lines.append(f"  {i}. {what}: остановлено по просьбе (последний ответ {hexs(resp[:12])})")
                    return False
                if time.monotonic() - started > st.timeout:
                    lines.append(f"  {i}. {what}: за {st.timeout:g} с блок так и не ответил "
                                 f"{hexs(st.until)} (последний ответ {hexs(resp[:12])})")
                    return False
                progress(f"{what}: идёт {time.monotonic() - started:.0f} с, ответ {hexs(resp[:8])}")
                sleep(st.every)
        except NoResponse as exc:
            lines.append(f"  {i}. {what}: НЕТ ОТВЕТА ({exc})")
            return False
        except TransportError as exc:
            lines.append(f"  {i}. {what}: ОШИБКА СВЯЗИ ({exc})")
            return False
        if st.expect and not resp.startswith(st.expect):
            if st.check:
                lines.append(f"  {i}. {what}: РЕЗУЛЬТАТ НЕ ПОДТВЕРДИЛСЯ - после сканера было "
                             f"{hexs(st.expect)}, сейчас {hexs(resp)}")
            else:
                lines.append(f"  {i}. {what}: ответ не тот - ждали {hexs(st.expect)}..., "
                             f"пришло {hexs(resp)}")
            return False
        if st.is_write:
            lines.append(f"  {i}. {what}: ок - {st.did}: было {saved[-1]['old']}, стало {saved[-1]['new']}")
        elif st.check:
            lines.append(f"  {i}. {what}: результат как после сканера [{hexs(resp[:12])}]")
        else:
            lines.append(f"  {i}. {what}: ок [{hexs(resp[:12])}]")
        if st.wait:
            sleep(st.wait)
        return True

    try:
        for n, st in enumerate(proc.steps, 1):
            progress(f"шаг {n} из {len(proc.steps)}: {st.say or describe_request(st.send)}")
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
        if saved and backup is not None:
            sessions = [hexs(st.send) for st in proc.steps if st.send[:1] == b"\x10"][:1]
            backup.parent.mkdir(parents=True, exist_ok=True)
            backup.write_text(json.dumps({"t": time.strftime("%Y-%m-%d %H:%M:%S"), "brand": brand,
                                          "procedure": proc.name, "title": proc.title,
                                          "module": proc.module, "session": sessions,
                                          "writes": saved}, ensure_ascii=False, indent=1) + "\n",
                              encoding="utf-8")
            lines.append(f"  Прежние значения сохранены: {backup.name} - откат procedure_undo('{backup.stem}').")

    head = f"{'ГОТОВО' if ok else 'НЕ ВЫШЛО'}: {proc.title}"
    if ok and proc.status == "learned":
        head += ("\nЭто был первый запуск изученной процедуры. Если на машине всё произошло "
                 "как надо - отметь её проверенной (status: verified).")
    return ok, head + "\n" + "\n".join(lines)


def undo_procedure(raw: dict, name: str) -> Procedure:
    """Процедура отката: записать прежние значения из резерва (logs/backups)."""
    writes = raw.get("writes") or []
    if not writes:
        raise ProcedureError("в резерве нет записанных значений")
    steps: List[Step] = []
    for s in raw.get("session") or []:
        steps.append(Step(parse_hex(s), None, "расширенная сессия, как в процедуре"))
    for w in reversed(writes):
        did, old = str(w["did"]), parse_hex(str(w["old"]))
        steps.append(Step(b"\x2E" + bytes.fromhex(did) + old, b"\x6E" + bytes.fromhex(did),
                          f"вернуть {did} = {hexs(old)}", module=str(w.get("module", ""))))
    final = [Step(b"\x10\x01", b"\x50\x01", "вернуть блок в обычную сессию")] if steps[0].send[:1] == b"\x10" else []
    return Procedure(name=safe_name(name), title=f"Откат: {raw.get('title', raw.get('procedure', ''))}",
                     module=str(raw.get("module", "")), status="verified",
                     source=f"logs/backups/{name}.json", steps=steps, final=final)


# --- черновик из записи шины ------------------------------------------------------------------
def draft_from_capture(decoded: Decoded, table: Optional[BrandTable], module: Optional[Module],
                       name: str, title: str, source: str, kind: str = "") -> Procedure:
    """Собрать черновик: все действия сканера над одним блоком, по порядку.

    Повторы «результат процедуры» (31 03) сворачиваются в один опрос до того ответа, которым
    кончилось у сканера; чтения, которые после действия показали другое значение, чем до, -
    в проверку результата; вид функции (kind) - по названию, если не указан."""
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

    kind = kind.strip().lower() if kind.strip().lower() in KINDS else guess_kind(title, name)
    spec = KINDS.get(kind, {})
    steps: List[Step] = []
    i = 0
    while i < len(picked):
        e = picked[i]
        expect = e.response[:ECHO_LEN.get(e.request[0], 1)]
        if e.request[:2] == b"\x31\x03":           # сканер спрашивал результат - один опрос
            run_ = [e]
            while i + 1 < len(picked) and picked[i + 1].request == e.request:
                i += 1
                run_.append(picked[i])
            last = run_[-1]
            span = last.ts - run_[0].ts
            every = min(max(round(span / max(len(run_) - 1, 1) * 2) / 2, 0.5), 30.0) if len(run_) > 1 else 1.0
            timeout = min(max(30.0, round(span * 1.5 + 20)), MAX_POLL)
            steps.append(Step(e.request, expect, "ждать результата процедуры", 0.0,
                              until=last.response, every=every, timeout=timeout))
            i += 1
            continue
        later = [x.ts for x in mine if x.ts > e.ts]
        gap = (later[0] - e.ts) if later else 0.0
        wait = min(round(gap * 2) / 2, 15.0) if gap > 1.5 else 0.0
        st = Step(e.request, expect, describe_request(e.request), wait)
        if st.is_write and spec.get("ask_value"):
            st.ask_value = True
            st.say = f"записать новый код {st.did}"
        steps.append(st)
        i += 1
    # проверка результата: чтение, которое после последнего действия показало не то, что до
    changes = [e for e in picked if e.request[:1] != b"\x10"]
    if changes:
        t_last = changes[-1].ts
        t_first = changes[0].ts
        reads = [e for e in mine if e.risk == Risk.READ and e.request[:1] == b"\x22"
                 and e.response is not None and e.response[:1] == b"\x62"]
        seen = set()
        for e in reversed(reads):
            if e.ts <= t_last or e.request in seen:
                continue
            seen.add(e.request)
            before = [r for r in reads if r.request == e.request and r.ts < t_first]
            if before and before[-1].response != e.response:
                steps.append(Step(e.request, e.response, f"проверка: {hexs(e.request[1:3])} стало как после сканера",
                                  check=True))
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
    if spec:
        conditions = list(spec["conditions"])
        title = title or spec["title"]
        if spec.get("notes"):
            notes.append(spec["notes"])
    elif any(s.send[:1] in (b"\x2F", b"\x30", b"\x31") for s in steps):
        conditions = ["Зажигание включено, напряжение не ниже 12 В (лучше с зарядным)",
                      "Машина стоит: P / нейтраль, ручник, колёса не крутятся",
                      "У механизмов, которые будут двигаться (вентилятор, клапаны, суппорты), никого нет"]
    elif any(s.is_write for s in steps):
        conditions = ["Зажигание включено, мотор заглушен, напряжение не ниже 12 В"]
    if any(s.send[:1] in (b"\x2F", b"\x30") for s in steps):
        title = title or "Тест исполнительного механизма"
        notes.append("тест исполнительного механизма: в конце управление всегда возвращается блоку")
    if any(s.is_write for s in steps):
        notes.append("запись параметров: перед каждой мост читает прежнее значение и кладёт в резерв "
                     "(откат - procedure_undo)")
    if any(s.send[:1] == b"\x10" and len(s.send) > 1 and s.send[1] & 0x7F != 0x01 for s in steps):
        final.append(Step(b"\x10\x01", b"\x50\x01", "вернуть блок в обычную сессию"))
    if blocked and not steps:
        steps = [Step(e.request, None, describe_request(e.request)) for e in mine
                 if e.risk != Risk.READ][:50]
    key = module.key if module.key != "custom" else f"{module.tx:03X}:{module.rx:03X}"
    return Procedure(name=safe_name(name), title=title or name, module=key, status="learned",
                     source=source, conditions=conditions, steps=steps, final=final,
                     notes="; ".join(notes), blocked=blocked, kind=kind)
