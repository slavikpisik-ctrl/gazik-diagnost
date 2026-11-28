"""Наборы инструментов моста для разных ИИ.

full - всё (Claude Desktop, вкладка Code): опасные действия есть, ИИ обязан спрашивать человека.
read - только чтение: ничего, что меняет машину (стирание ошибок, запись в блок, свои кадры
       в шину, процедуры). По умолчанию для чужих ИИ и для режима HTTP.
lite - для локальных моделей (LM Studio и т.п.): только чтение и ~22 главных инструмента
       с короткими описаниями - маленькой модели проще выбрать и не запутаться.
Профиль выбирает человек в настройке своего ИИ (--profile), а не сама модель.
"""
from __future__ import annotations

from typing import List

CAR_CHANGING = ("clear_dtcs", "uds_change", "can_send", "procedure_run", "procedure_undo")
LITE = ("guide", "adapters", "connect", "disconnect", "status", "full_check", "job_status",
        "read_dtcs", "obd_live", "live_record", "diagnose", "mixture_test", "misfire_test",
        "battery_test", "report", "signals_find", "signals_read", "case_note", "garage", "next_step",
        "snapshot_list", "snapshot_review")
PROFILES = {
    "full": "все инструменты; то, что меняет машину, - только после «да» человека",
    "read": "только чтение: стирание ошибок, запись в блоки, свои кадры и процедуры убраны",
    "lite": "для локальных моделей: только чтение, 22 главных инструмента, короткие описания",
}


def short(text: str) -> str:
    """Первый абзац описания."""
    head = (text or "").strip().split("\n\n", 1)[0]
    return " ".join(head.split())


def apply(server, profile: str) -> List[str]:
    """Оставить в мосте инструменты профиля. Возвращает убранные."""
    if profile not in PROFILES:
        raise ValueError(f"профиль: {', '.join(PROFILES)}")
    tm = server._tool_manager
    names = [t.name for t in tm.list_tools()]
    drop: List[str] = []
    if profile in ("read", "lite"):
        drop += [n for n in CAR_CHANGING if n in names]
    if profile == "lite":
        drop += [n for n in names if n not in LITE and n not in drop]
    for n in drop:
        server.remove_tool(n)
    if profile == "lite":
        for t in tm.list_tools():
            t.description = short(t.description)
    return drop
