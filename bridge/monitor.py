"""Локальный монитор: события инструментов и уже записанный обмен с блоками."""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from uuid import uuid4

from .obd2 import decode_pid
from .profiles import CAR_CHANGING
from .uds import describe_request

TITLES = {
    "guide": "Инструкция моста", "status": "Состояние моста", "adapters": "Поиск адаптеров",
    "connect": "Подключение адаптера", "disconnect": "Отключение адаптера",
    "full_check": "Полная проверка машины", "first_contact": "Проверка связи",
    "obd_scan": "Опрос двигателя по OBD", "obd_live": "Чтение датчиков", "live_record": "Запись датчиков",
    "scan_modules": "Опрос блоков", "find_modules": "Поиск блоков", "read_dtcs": "Чтение ошибок",
    "diagnose": "Разбор неисправности", "next_step": "Выбор следующей проверки",
    "mixture_test": "Тест топливной смеси", "misfire_test": "Проверка пропусков зажигания",
    "o2_test": "Проверка лямбда-зондов", "battery_test": "Проверка АКБ и генератора",
    "warmup_test": "Наблюдение за прогревом", "ve_test": "Проверка наполнения двигателя",
    "diesel_test": "Проверка дизеля", "firmware": "Чтение версии ПО", "job_status": "Ход фоновой работы",
    "uds_read": "Чтение данных блока", "signals_read": "Чтение параметров", "report": "Подготовка отчёта",
    "clear_dtcs": "Стирание ошибок", "uds_change": "Изменение параметров блока",
    "can_send": "Отправка кадра CAN", "procedure_run": "Выполнение процедуры",
    "procedure_undo": "Откат процедуры", "param_scan": "Поиск параметров блока",
    "param_hunt": "Сопоставление параметров", "case_note": "Запись вывода по машине",
    "garage": "История мастерской", "car_info": "Сведения об автомобиле",
    "snapshot_list": "Поиск в архиве", "snapshot_review": "Просмотр замеров",
    "signals_find": "Поиск сигналов", "journal_tail": "Просмотр журнала", "share": "Обмен опытом",
    "block_catalog": "Каталог блоков", "service_find": "Подбор сервисной функции",
    "can_listen": "Прослушивание шины", "capture_start": "Начало записи шины",
    "capture_stop": "Остановка записи", "capture_list": "Список записей",
    "capture_decode": "Разбор записи шины", "capture_learn": "Разбор параметров сканера",
    "learn_label": "Привязка названия параметра", "procedure_draft": "Подготовка процедуры",
    "procedure_check": "Проверка условий процедуры", "procedure_list": "Список процедур",
    "procedure_reident": "Опознание блока для процедуры",
}
VIN = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b", re.I)


def summary(tool, result):
    if tool in ("report", "case_note", "garage", "snapshot_list", "snapshot_review", "share", "journal_tail", "guide", "capture_decode"):
        return ""
    lines = result.strip().splitlines()
    if tool == "next_step":
        for line in lines:
            if line.startswith("СЛЕДУЮЩИЙ ШАГ:"):
                return VIN.sub("•••", line.split(":", 1)[1].strip())[:300]
    return VIN.sub("•••", lines[0])[:240] if lines else ""


def _track_call(pending, row):
    call = row.get("call")
    if call and row.get("phase") == "start":
        pending[call] = row
    elif call and row.get("phase") == "end":
        pending.pop(call, None)


def _current_call(pending):
    # При равном приоритете показываем последний вызов. Опрос состояния остаётся в ленте.
    return max(reversed(pending.values()), default=None,
               key=lambda row: (bool(row.get("changing")), row.get("detail") not in ("status", "job_status")))


class Activity:
    """Свой файл на процесс. Наблюдатель не открывает транспорт и не берёт его замок."""
    def __init__(self, home):
        self.path = home / "logs" / "activity" / (uuid4().hex + ".jsonl")
        self.source = "MCP"
        self.journal = ""
        self.adapter = ""
        self.attached = False
        self.last_job = None
        self.pending = {}
        self.lock = threading.RLock()

    def write(self, category, title, detail="", **fields):
        with self.lock:
            row = dict(t=time.time(), category=category, title=title, detail=detail,
                       source=self.source, journal=self.journal, adapter=self.adapter,
                       attached=self.attached, **fields)
            _track_call(self.pending, row)
            event = dict(row, current=_current_call(self.pending))
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(event, ensure_ascii=False) + "\n")
            except OSError:
                pass  # Отказ журнала не прерывает диагностику.

    def start(self, name):
        call = uuid4().hex
        self.write("action", TITLES.get(name, name), name, phase="start", call=call,
                   changing=name in CAR_CHANGING)
        return call

    def end(self, name, call, result):
        failed = result.startswith(("ОШИБКА", "НЕТ ОТВЕТА", "ЗАНЯТО", "ОТКАЗ"))
        self.write("error" if failed else "action", TITLES.get(name, name), summary(name, result),
                   phase="end", call=call, changing=name in CAR_CHANGING)

    def background(self, job):
        if job is None:
            return
        with self.lock:
            finished = job.finished.is_set()
            state = (job.started, finished)
            if state != self.last_job:
                self.last_job = state
                self.write("error" if job.error else "action", job.title,
                           job.error or ("Фоновая работа завершена" if finished else "Запущено в фоне"),
                           phase="end" if finished else "start", call=f"job-{job.started}")


def tail(path, size=65536):
    """Только завершённые строки ограниченного хвоста, включая при параллельной записи."""
    try:
        with path.open("rb") as f:
            end = f.seek(0, 2)
            start = max(0, end - size)
            f.seek(start)
            if start:
                f.readline(size)
            data = f.read(size)
    except OSError:
        return []
    rows = []
    for line in data.split(b"\n")[:-1]:
        try:
            row = json.loads(line)
            if isinstance(row, dict) and isinstance(row.get("t"), (float, int)):
                rows.append(row)
        except (ValueError, UnicodeError):
            continue
    return rows


def exchange(row):
    req = str(row.get("req", ""))
    try:
        header = bytes.fromhex(req[:6])
    except ValueError:
        return None
    if not header:
        return None
    title = describe_request(header)
    if header[0] == 1 and len(header) >= 2:
        title = f"Чтение параметра OBD · PID {header[1]:02X}"
    elif header[0] == 9:
        title = "Чтение идентификации OBD"
    response = row.get("resp")
    if isinstance(response, list):
        # Несколько ЭБУ могут ответить на один функциональный запрос.
        answers = [str(x).split(":", 1) for x in response]
    else:
        answers = [[str(row.get("rx", "")), str(response)]] if response else []
    descriptions = []
    refused = False
    for answer in answers:
        if len(answer) == 2:
            addr, payload = answer
            if payload.upper().startswith("7F") and len(payload) >= 6:
                refused = True
                descriptions.append(f"{addr} · отказ {payload[4:6]}")
            else:
                value = f"{len(payload) // 2} байт"
                if len(req) == 4 and header[0] == 1 and payload[:4].upper() == "41" + req[2:].upper():
                    try:
                        reading = decode_pid(header[1], bytes.fromhex(payload[4:]))
                    except ValueError:
                        reading = None
                    if reading is not None:
                        label, number, unit = reading
                        value = f"{label} {number:g} {unit}".strip()
                descriptions.append(f"{addr} · {value}")
    detail = row.get("error") or ", ".join(descriptions) or "Нет ответа"
    return dict(t=row["t"], category="bus", title=title, detail=str(detail)[:240],
                tx=str(row.get("tx", "")), error=bool(row.get("error") or not descriptions or refused))


def snapshot(home: Path, selected=""):
    folder = home / "logs" / "activity"
    streams = []
    for path in folder.glob("*.jsonl"):
        try:
            streams.append((path.stat().st_mtime, path))
        except OSError:
            continue
    streams.sort(reverse=True)
    choices = [{"id": p.stem, "t": t} for t, p in streams[:20]]
    empty = dict(streams=choices, stream="", state={}, events=[], current=None, updated=0)
    if not choices:
        return empty
    path = next((p for _, p in streams if p.stem == selected), None) if selected else streams[0][1]
    if path is None:
        return empty
    actions = [r for r in tail(path) if r.get("category") in ("action", "error", "link")]
    if not actions:
        return empty
    state = actions[-1]
    journal = state.get("journal", "")
    frames = []
    if journal and re.fullmatch(r"[\w.-]+\.jsonl", journal):
        for row in tail(home / "logs" / "sessions" / journal):
            if row.get("kind") in ("request", "functional"):
                event = exchange(row)
                if event:
                    frames.append(event)
    if "current" in state:
        current = state["current"]
    else:
        # Старые журналы содержат только начало и конец вызовов.
        pending = {}
        for row in actions:
            _track_call(pending, row)
        current = _current_call(pending)
    latest = max(state["t"], max((f["t"] for f in frames), default=0))
    events = sorted(actions[-35:] + frames[-45:], key=lambda r: r["t"], reverse=True)
    return dict(streams=choices, stream=path.stem, state=state, events=events,
                current=current, updated=latest)
