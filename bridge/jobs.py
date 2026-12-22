"""Фоновые замеры: долгие тесты не держат вызов инструмента.

Claude Desktop обрывает вызов инструмента примерно через 60 с (MCP error -32001), и
настройки этого не меняют. Поэтому всё, что идёт минуты (прогрев, долгая запись живых
данных), крутится в своём потоке, а Claude спрашивает job_status - с ожиданием до 50 с.
Опрос адаптера идёт под общим замком моста (session.io) круг за кругом: между кругами
работают другие инструменты и напоминания блокам. Один фоновый замер за раз.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, List, Optional, TypeVar

WAIT_MAX = 50.0          # дольше одного вызова ждать нельзя: Claude оборвёт его на ~60 с
BLOCKING_MAX = 50.0      # инструмент, который ждёт дольше, - только фоном

T = TypeVar("T")
BUSY = object()          # замок занят другим инструментом: круг пропускаем


def mmss(seconds: Optional[float]) -> str:
    if seconds is None:
        return "?"
    s = max(0, int(round(seconds)))
    return f"{s // 60}:{s % 60:02d}"


def locked(lock, fn: Callable[[], T], timeout: float = 2.0):
    """fn() под замком моста. BUSY - замок держит другой инструмент (тест смеси и т.п.)."""
    if not lock.acquire(timeout=timeout):
        return BUSY
    try:
        return fn()
    finally:
        lock.release()


# Кого известить, что фоновый замер начался или кончился (мост пишет состояние для пускача)
ON_STATE: List = []


def _notify() -> None:
    for fn in list(ON_STATE):
        try:
            fn()
        except Exception:
            pass


class Job:
    """Фоновый замер. run() крутится в своём потоке; status() - текст для Claude."""

    kind = "job"
    title = "фоновый замер"

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.finished = threading.Event()
        self.started = time.time()
        self.error: Optional[str] = None
        self.reason = ""                    # почему закончился
        self.events: List[str] = []         # заметные события: будят ожидающий job_status
        self._thread = threading.Thread(target=self._main, name=self.kind, daemon=True)

    def start(self) -> None:
        self._thread.start()
        _notify()

    def _main(self) -> None:
        try:
            self.run()
        except Exception as exc:            # беда замера не должна ронять мост
            self.error = f"{type(exc).__name__}: {exc}"
        finally:
            self.finished.set()
            _notify()

    def run(self) -> None:                  # pragma: no cover - у наследников
        raise NotImplementedError

    @property
    def active(self) -> bool:
        return self._thread.is_alive()

    def running_here(self) -> bool:
        return threading.current_thread() is self._thread

    def stop(self, wait: float = 6.0) -> None:
        if not self.reason and not self.finished.is_set():
            self.reason = "stop"
        self.stop_event.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(wait)

    def wait(self, seconds: float) -> None:
        """Ждать конца замера или нового события, но не дольше seconds (и не дольше WAIT_MAX)."""
        seen = len(self.events)
        deadline = time.monotonic() + max(0.0, min(float(seconds), WAIT_MAX))
        while not self.finished.is_set() and len(self.events) == seen:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            self.finished.wait(min(0.5, left))

    def progress(self) -> str:             # pragma: no cover - у наследников
        raise NotImplementedError

    def result(self) -> str:               # pragma: no cover - у наследников
        raise NotImplementedError

    def status(self) -> str:
        if self.error:
            return f"{self.title}: сбой замера - {self.error}"
        if self.finished.is_set():
            return self.result()
        return self.progress()
