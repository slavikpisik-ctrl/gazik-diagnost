"""Удержание блоков в особой диагностической сессии.

Блок, переведённый в расширенную сессию (10 03 и т.п.), сам возвращается в
обычную, если несколько секунд (обычно 5) не слышит тестер. Пока человек
читает и подтверждает следующую команду, проходит больше - и следующий шаг
процедуры получает отказ. Поэтому мост сам шлёт блоку 'я на связи' (3E 00)
каждые PERIOD секунд, пока блок не вернут в обычную сессию, не сбросят, или
пока с ним IDLE_LIMIT секунд не работали (тогда отпускаем: блок сам
вернётся в обычную сессию, это безопасно).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

PERIOD = 2.0          # как часто напоминать блоку о себе, с
IDLE_LIMIT = 600.0    # через сколько без команд отпустить блок, с
PING = b"\x3E\x00"

Key = Tuple[int, int]


@dataclass
class Held:
    tx: int
    rx: int
    session: int
    since: float
    last_io: float        # последний обмен с блоком (любой, включая напоминания)
    last_work: float      # последняя команда агента этому блоку


class Keepalive:
    def __init__(self, lock: threading.RLock,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.lock = lock
        self.clock = clock
        self.held: Dict[Key, Held] = {}
        self.events: List[str] = []           # что случилось с сессиями (для status)
        self.paused: Callable[[], bool] = lambda: False
        self.label: Callable[[int, int], str] = lambda tx, rx: f"{tx:03X}->{rx:03X}"
        self.transport = None
        self._pinging = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    # -- подключение к адаптеру ---------------------------------------------------
    def attach(self, transport) -> None:
        self.detach()
        self.transport = transport
        transport.observer = self.observe
        transport.before_request = self.before
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="keepalive", daemon=True)
        self._thread.start()

    def detach(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(2.0)
        self._thread = None
        if self.transport is not None:
            self.transport.observer = None
            self.transport.before_request = None
        self.transport = None
        self.held.clear()

    def release_all(self, why: str) -> None:
        for h in self.held.values():
            self._event(f"{self.label(h.tx, h.rx)}: удержание сессии снято ({why})")
        self.held.clear()

    # -- наблюдение за обменом ----------------------------------------------------------
    def observe(self, tx: int, rx: int, req: bytes, resp: bytes) -> None:
        """Вызывается адаптером после каждого полученного ответа."""
        now = self.clock()
        key = (tx, rx)
        held = self.held.get(key)
        if held is not None:
            held.last_io = now
            if not self._pinging:
                held.last_work = now
        if not req or not resp:
            return
        if req[0] == 0x10 and resp[0] == 0x50 and len(req) > 1:
            sub = req[1] & 0x7F
            if sub == 0x01:
                self.held.pop(key, None)
            else:
                self.held[key] = Held(tx, rx, sub, now, now, now)
        elif req[0] == 0x11 and resp[0] == 0x51:
            self.held.pop(key, None)       # после сброса блок уже в обычной сессии

    def before(self, tx: int, rx: int) -> None:
        """Вызывается адаптером перед каждым запросом: не забыть про остальных."""
        if not self._pinging:
            self.tick(exclude=(tx, rx))

    # -- напоминания -------------------------------------------------------------------
    def tick(self, exclude: Optional[Key] = None) -> None:
        """Напомнить о себе тем, кому пора. Вызывать, держа замок адаптера."""
        if self._pinging or self.transport is None or not self.held or self.paused():
            return
        now = self.clock()
        self._pinging = True
        old_mute = getattr(self.transport, "journal_mute", False)
        self.transport.journal_mute = True       # напоминания в журнал не пишем
        try:
            for key, held in list(self.held.items()):
                if key == exclude:
                    continue
                name = self.label(held.tx, held.rx)
                if now - held.last_work > IDLE_LIMIT:
                    self.held.pop(key, None)
                    self._event(f"{name}: отпущен после {IDLE_LIMIT / 60:.0f} мин без команд")
                    continue
                if now - held.last_io < PERIOD:
                    continue
                try:
                    resp = self.transport.request(held.tx, held.rx, PING, 0.5)
                    alive = resp[:1] == b"\x7E"
                except Exception:
                    alive = False
                if not alive:
                    self.held.pop(key, None)
                    self._event(f"{name}: блок перестал отвечать на 'я на связи', "
                                "сессия потеряна")
        finally:
            self.transport.journal_mute = old_mute
            self._pinging = False

    def sleep(self, seconds: float) -> None:
        """Пауза, во время которой блоки продолжают удерживаться."""
        deadline = self.clock() + max(0.0, seconds)
        while True:
            self.tick()
            left = deadline - self.clock()
            if left <= 0:
                return
            time.sleep(min(0.2, left))

    def describe(self) -> List[str]:
        now = self.clock()
        lines = [f"удерживаю сессию 0x{h.session:02X}: {self.label(h.tx, h.rx)}, "
                 f"{now - h.since:.0f} с" for h in self.held.values()]
        return lines + self.events[-5:]

    def _event(self, text: str) -> None:
        self.events.append(time.strftime("%H:%M:%S ") + text)
        del self.events[:-20]

    def _loop(self) -> None:
        while not self._stop.wait(min(0.5, PERIOD / 4)):
            if not self.held or self.paused():
                continue
            if not self.lock.acquire(timeout=0.1):
                continue                       # адаптер занят командой агента
            try:
                self.tick()
            except Exception:
                pass                           # напоминание не должно ронять мост
            finally:
                self.lock.release()
