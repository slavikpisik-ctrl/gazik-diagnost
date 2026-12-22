"""Обмен опытом: обезличенные данные диагностики - в общую базу для обучения и обновлений.

Только с согласия человека (logs/share/consent.json; установщик спрашивает один раз, потом -
инструмент share). Что уходит: то, чему мост научился, без данных клиента:
  - наблюдения каталога: марка, известный поставщик, номер железа, вид функции;
  - выученные параметры и процедуры (brands/*/learned), общие выводы по маркам;
  - по машинам: марка, первые 10 знаков VIN (производитель, модель, мотор, год - БЕЗ серийного
    номера), чем подключались, на какие запросы базы сигналов блоки отвечали, выводы диагноста;
  - сводка сессий: какие инструменты, сколько, какие ошибки моста (без VIN и без сырых данных).
Номера телефонов и VIN в тексте выводов вычищаются. Ничего не уходит, пока человек не согласился.

Куда: адрес в setup/share.json ("url") или переменная GAZIK_SHARE_URL - HTTPS POST (JSON).
Адреса нет - пакет кладётся в logs/share/outbox: его можно отправить вручную.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, List, Optional

from . import __version__, catalog

VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
PHONE_RE = re.compile(r"(?<![\w/])(?:\+7|8)[\s\-(]*\d{3}[\s\-)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)")


def folder(home: Path) -> Path:
    return home / "logs" / "share"


def consent(home: Path) -> Optional[bool]:
    p = folder(home) / "consent.json"
    try:
        record = json.loads(p.read_text(encoding="utf-8"))
        enabled = record.get("enabled") if isinstance(record, dict) else None
        return enabled if isinstance(enabled, bool) else None
    except (OSError, ValueError):
        return None


def set_consent(home: Path, enabled: bool) -> None:
    p = folder(home) / "consent.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = NamedTemporaryFile(dir=p.parent, mode="w", encoding="utf-8", delete=False)
    pending = Path(tmp.name)
    try:
        with tmp:
            json.dump({"enabled": enabled, "t": time.strftime("%Y-%m-%d %H:%M")}, tmp)
            tmp.write("\n")
        pending.replace(p)
    finally:
        pending.unlink(missing_ok=True)


def scrub(text: str) -> str:
    text = VIN_RE.sub(lambda m: m.group(0)[:10] + "*******", text)
    return PHONE_RE.sub("[телефон]", text)


def _short_vin(vin: str) -> str:
    return (vin or "")[:10]


def _learned(home: Path) -> Dict[str, Dict]:
    out: Dict[str, Dict] = {}
    for brand_dir in sorted((home / "brands").glob("*/learned")):
        brand = brand_dir.parent.name
        item: Dict = {}
        params = brand_dir / "live" / "params.json"
        if params.is_file():
            item["params"] = json.loads(params.read_text(encoding="utf-8"))
        procs = {}
        for f in sorted(brand_dir.glob("*.json")):
            try:
                procs[f.stem] = json.loads(f.read_text(encoding="utf-8"))
            except ValueError:
                continue
        if procs:
            item["procedures"] = procs
        notes = brand_dir / "notes.jsonl"
        if notes.is_file():
            item["notes"] = [json.loads(scrub(l)) for l in notes.read_text(encoding="utf-8").splitlines() if l.strip()]
        if item:
            out[brand] = item
    return out


def _cars(home: Path) -> List[Dict]:
    from . import experience
    cars = []
    for rec in experience.cars(home):
        cars.append({"vin10": _short_vin(rec.get("vin", "")), "brand": rec.get("brand", ""),
                     "visits": rec.get("visits", 0), "adapter": rec.get("adapter", ""),
                     "support": experience.signal_support(rec),
                     "notes": [scrub(n.get("text", "")) for n in rec.get("notes", [])]})
    return cars


def _sessions(home: Path, since: float) -> Dict:
    kinds: Dict[str, int] = {}
    errors: List[str] = []
    for p in sorted((home / "logs" / "sessions").glob("*.jsonl")):
        if p.stat().st_mtime < since:
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            k = str(e.get("kind") or e.get("req", "")[:2] or "?")
            kinds[k] = kinds.get(k, 0) + 1
            if e.get("error"):
                errors.append(scrub(str(e["error"]))[:200])
    return {"events": kinds, "errors": errors[-50:]}


def bundle(home: Path) -> Dict:
    last = folder(home) / "last_sent.json"
    since = 0.0
    if last.is_file():
        try:
            since = float(json.loads(last.read_text(encoding="utf-8")).get("t", 0))
        except ValueError:
            pass
    return {"program": "gazik-diagnost", "version": __version__, "made": time.strftime("%Y-%m-%d %H:%M"),
            "blocks": catalog.export_observations(home), "learned": _learned(home), "cars": _cars(home), "sessions": _sessions(home, since)}


def url(home: Path) -> str:
    env = os.environ.get("GAZIK_SHARE_URL", "").strip()
    if env:
        return env
    cfg = home / "setup" / "share.json"
    if cfg.is_file():
        try:
            return str(json.loads(cfg.read_text(encoding="utf-8")).get("url", "")).strip()
        except ValueError:
            return ""
    return ""


def send(home: Path, data: Dict, timeout: float = 15.0) -> str:
    """Отправить пакет (если есть адрес) или положить в outbox. Возвращает, что случилось."""
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    target = url(home)
    stopped = "отправка отменена: нет действующего согласия"
    if not consent(home):
        return stopped
    outcome = "адрес общей базы не настроен"
    if target.startswith("https://"):
        try:
            req = urllib.request.Request(target, data=body, method="POST",
                                         headers={"Content-Type": "application/json; charset=utf-8",
                                                  "User-Agent": f"gazik-diagnost/{__version__}"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = resp.status
        except Exception as exc:
            outcome = f"не отправилось ({exc.__class__.__name__})"
        else:
            if 200 <= status < 300:
                (folder(home) / "last_sent.json").write_text(json.dumps({"t": time.time()}), encoding="utf-8")
                return f"отправлено ({len(body) // 1024 + 1} КБ)"
            outcome = f"не отправилось (HTTP {status})"

    # Пока шёл запрос, мастер мог отключить обмен. Повторную отправку не готовим.
    if not consent(home):
        return stopped
    out = folder(home) / "outbox"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{time.strftime('%Y%m%d_%H%M%S')}_share.json"
    path.write_bytes(body)
    return f"{outcome} - пакет сохранён: {path}"
