"""Состояние моста: подключённый адаптер, журнал обмена, запись шины."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Dict, Optional
from uuid import uuid4

from .brands import BrandTable, home_dir, load_brand
from .capture import CaptureWriter
from .keepalive import Keepalive
from .monitor import Activity
from .transports.base import Transport


class ToolError(Exception):
    """Понятная агенту ошибка: текст уходит ему как есть."""


class CaptureJob:
    """Фоновая запись шины в файл."""

    def __init__(self, transport: Transport, path: Path, meta: Dict[str, str],
                 seconds: float) -> None:
        self.transport = transport
        self.path = path
        self.seconds = seconds
        self.started = time.time()
        self.error: Optional[str] = None
        self.stop = threading.Event()
        self.writer = CaptureWriter(path, meta)
        self._thread = threading.Thread(target=self._run, name="capture", daemon=True)
        self._timer = threading.Timer(seconds, self.stop.set)
        self._timer.daemon = True

    def start(self) -> None:
        self._thread.start()
        self._timer.start()

    def _run(self) -> None:
        try:
            self.transport.capture(self.stop, self.writer.on_frame)
        except Exception as exc:                  # любая беда записи не должна ронять мост
            self.error = str(exc)
        finally:
            self.writer.close()

    @property
    def active(self) -> bool:
        return self._thread.is_alive()

    def finish(self, wait: float = 8.0) -> None:
        self.stop.set()
        self._timer.cancel()
        self._thread.join(wait)


class Session:
    def __init__(self, home: Optional[Path] = None) -> None:
        self.home = home or home_dir()
        self.activity = Activity(self.home)
        self.transport: Optional[Transport] = None
        self.capture: Optional[CaptureJob] = None
        self.job = None                           # фоновый замер (jobs.Job): прогрев, долгая запись
        self.kwp_seen: set = set()                # (tx, rx) блоков, ответивших по KWP2000 (BMW E-серия)
        self.tp20_powertrain_dtcs: set[int] = set()
        self.obd_functional_mode01: set[int] = set()
        self.obd_pid_map: Optional[tuple[int, frozenset[int]]] = None
        self.vin: Optional[str] = None            # VIN машины на связи (для опыта машин)
        self.journal_path: Optional[Path] = None
        self.last_snapshot = ""
        self._lock = threading.Lock()
        # Один разговор с адаптером за раз: инструменты Claude вызываются в разных
        # потоках, а напоминания блокам идут из своего потока.
        self.io = threading.RLock()
        self.keepalive = Keepalive(self.io)
        self.keepalive.paused = lambda: self.capture is not None and self.capture.active
        self.keepalive.label = self.label
        self._last_table: Optional[BrandTable] = None

    # -- словари марок ------------------------------------------------------------
    def table(self, brand: str) -> BrandTable:
        table = load_brand(brand, self.home)      # читаем каждый раз: агент мог дополнить
        self._last_table = table
        return table

    def label(self, tx: int, rx: int) -> str:
        """Название блока по адресам (из последнего использованного словаря)."""
        if self._last_table is not None:
            m = self._last_table.by_pair(tx, rx)
            if m is not None:
                return m.label
        return f"блок {tx:03X}->{rx:03X}"

    # -- для пускача: можно ли сейчас перезапускать мост ---------------------------------
    def state_path(self):
        owner = os.environ.get("GAZIK_LAUNCHER", "")
        return self.home / "logs" / f"bridge_state_{owner}.json" if owner else None

    def publish_state(self) -> None:
        """Пускач читает этот файл: пока адаптер подключён или идёт фоновый замер - не перезапускать."""
        self.activity.background(self.job)
        path = self.state_path()
        if path is None:
            return
        job = self.job is not None and self.job.active and not self.job.finished.is_set()
        data = {"pid": os.getpid(), "connected": self.transport is not None, "job": bool(job),
                "job_kind": getattr(self.job, "kind", "") if job else "", "t": time.time()}
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass

    # -- адаптер -------------------------------------------------------------------
    def attach(self, transport: Transport, already_open: bool = False) -> None:
        # При первом подключении FullCheckJob сам открывает адаптер из своего потока.
        # При смене транспорта старый замер по-прежнему должен остановиться.
        job = self.job
        initial_job = self.transport is None and job is not None and job.running_here()
        self.detach(stop_job=not initial_job)
        self.last_snapshot = ""
        folder = self.home / "logs" / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        self.journal_path = folder / (time.strftime("%Y-%m-%d_%H%M%S_") + uuid4().hex[:12] + ".jsonl")
        transport.journal = self.write_journal
        if not already_open:
            transport.open()
        self.transport = transport
        self.activity.journal = self.journal_path.name
        self.activity.adapter = transport.describe()
        self.activity.attached = True
        self.activity.write("link", "Адаптер подключён", self.activity.adapter)
        self.publish_state()
        self.keepalive.attach(transport)
        self.write_journal({"t": time.time(), "kind": "connect", "adapter": self.activity.adapter})

    def detach(self, *, stop_job: bool = True) -> None:
        self.kwp_seen = set()
        self.tp20_powertrain_dtcs.clear()
        self.obd_functional_mode01.clear()
        self.obd_pid_map = None
        self.vin = None
        if stop_job and self.job is not None and self.job.active:
            self.job.stop()
        self.keepalive.detach()
        if self.capture is not None and self.capture.active:
            self.capture.finish()
        self.capture = None
        if self.transport is not None:
            try:
                self.transport.close()
            finally:
                self.transport = None
                self.activity.attached = False
                self.activity.write("link", "Адаптер отключён", self.activity.adapter)
                self.publish_state()

    def need(self) -> Transport:
        """Адаптер, готовый к обмену. Иначе - понятная ошибка."""
        if self.transport is None:
            raise ToolError("адаптер не подключён: сначала вызови connect() - он сам найдёт адаптер")
        if self.capture is not None and self.capture.active:
            raise ToolError("идёт запись шины: сначала останови её (capture_stop)")
        return self.transport

    # -- журнал --------------------------------------------------------------------
    def write_journal(self, record: dict) -> None:
        if self.journal_path is None:
            return
        with self._lock:
            with self.journal_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
