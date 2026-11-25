"""Быстрый опрос: несколько DID одним запросом 22 и учёт времени круга.

Блок по UDS может отдать несколько идентификаторов одним ответом (62 DID данные DID данные ...),
но длину данных каждого DID заранее не знаем. Поэтому первый круг - по одному (так узнаём длины),
дальше - пачками; блок не понял пачку или ответ не разобрать - до конца записи по одному."""
from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional

from .transports.base import NoResponse, TransportError

MAX_PER_REQUEST = 8          # больше DID в одном запросе блоки часто не принимают


def parse_multi_did(resp: Optional[bytes], asked: List[int], lens: Dict[int, int]) -> Optional[Dict[int, bytes]]:
    """62 DID данные DID данные ... -> {DID: данные}. Неподдержанные блок вправе пропустить.
    None - ответ не разобрать (чужой DID, обрыв, лишние байты)."""
    if not resp or resp[0] != 0x62:
        return None
    out: Dict[int, bytes] = {}
    i = 1
    while i < len(resp):
        if i + 2 > len(resp):
            return None
        did = (resp[i] << 8) | resp[i + 1]
        if did not in asked or did in out or did not in lens:
            return None
        n = lens[did]
        if i + 2 + n > len(resp):
            return None
        out[did] = resp[i + 2:i + 2 + n]
        i += 2 + n
    return out


class DidBatch:
    """Опрос списка DID одного блока: сначала по одному, потом пачками."""

    def __init__(self, ask: Callable[[bytes], bytes], dids: List[int], per: int = MAX_PER_REQUEST) -> None:
        self.ask = ask
        self.dids = list(dids)
        self.per = max(1, per)
        self.lens: Dict[int, int] = {}
        self.dead: set = set()            # не ответили в первом круге - не спрашиваем пачкой
        self.multi: Optional[bool] = None  # None - ещё не пробовали
        self.requests = 0

    def _single(self, did: int, first: bool) -> Optional[bytes]:
        req = bytes([0x22, did >> 8, did & 0xFF])
        self.requests += 1
        try:
            resp = self.ask(req)
        except (NoResponse, TransportError):
            return None                    # молчание - не приговор: спросим и в следующем круге
        if resp[:3] != bytes([0x62]) + req[1:3]:
            if first and resp[:2] == b"\x7F\x22":
                self.dead.add(did)         # блок прямо сказал «такого нет» - больше не спрашиваем
            return None
        self.lens[did] = len(resp) - 3
        return resp[3:]

    def read(self) -> Dict[int, Optional[bytes]]:
        out: Dict[int, Optional[bytes]] = {}
        self.rounds = getattr(self, "rounds", 0) + 1
        if self.rounds > 2:                # два круга молчал - не держим из-за него всю пачку
            self.dead |= {d for d in self.dids if d not in self.lens}
        live = [d for d in self.dids if d not in self.dead]
        if self.multi is not False and len(live) > 1 and all(d in self.lens for d in live):
            ok = True
            for i in range(0, len(live), self.per):
                batch = live[i:i + self.per]
                req = b"\x22" + b"".join(bytes([d >> 8, d & 0xFF]) for d in batch)
                self.requests += 1
                try:
                    got = parse_multi_did(self.ask(req), batch, self.lens)
                except (NoResponse, TransportError):
                    got = None
                if got is None or len(got) < len(batch):
                    ok = False
                    break
                out.update(got)
            if ok:
                self.multi = True
                for d in self.dids:
                    out.setdefault(d, None)
                return out
            self.multi = False             # блок не умеет пачкой - дальше по одному
            out = {}
        first = not self.lens and not self.dead
        for d in self.dids:
            out[d] = None if d in self.dead else self._single(d, first)
        return out


def timed(sample: Callable[[], list]) -> Callable[[], list]:
    """Обёртка круга опроса: запоминает, сколько длился каждый круг (sample.took)."""
    took: List[float] = []

    def run() -> list:
        t0 = time.monotonic()
        try:
            return sample()
        finally:
            took.append(time.monotonic() - t0)
    run.took = took                        # type: ignore[attr-defined]
    return run


def round_text(took: Optional[List[float]], requests: int = 0) -> str:
    """Строка для отчёта: сколько длится круг опроса и что с этим делать."""
    if not took:
        return ""
    avg = sum(took) / len(took)
    line = f"Круг опроса: в среднем {avg:.2f} с (самый долгий {max(took):.2f} с)"
    if requests:
        line += f", запросов на круг ~{requests / len(took):.1f}"
    if avg > 0.5:
        line += (". Для разгонов это медленно (цель - 0,5 с): оставь 3-5 главных параметров "
                 "или пиши OBD отдельно от параметров блока")
    return line
