"""Собрать присланный опыт (пакеты bridge/share.py) в общую базу Газик Диагноста.

python setup/merge_shared.py <пакет.json или папка с пакетами>
python setup/merge_shared.py --url https://gazik-share.<имя>.workers.dev --token <READ_TOKEN>

Что делает (своё не перезаписывает, только добавляет):
- выученные параметры живых данных -> brands/<марка>/learned/live/params.json;
- выводы по маркам -> brands/<марка>/learned/notes.jsonl (повторы отбрасываются);
- что блоки поддерживают -> brands/<марка>/learned/support_stats.json: запрос -> [ответил, спрашивали];
- присланные процедуры -> brands/<марка>/learned/shared/<имя>.json - НА ПРОВЕРКУ: рабочими сами
  не становятся; block_catalog показывает их паспорта и пути к файлам для проверки.
Пакеты - чужие данные: только читаются как JSON, ничего из них не выполняется.
"""
from __future__ import annotations

import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, Iterable, List

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from bridge import catalog

done_path = ROOT / "logs" / "share" / "merged.json"


def _load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default
    except ValueError:
        return default


def merge_bundle(data: Dict) -> Dict[str, int]:
    stat = {"params": 0, "notes": 0, "procedures": 0, "support": 0}
    if data.get("program") != "gazik-diagnost":
        return stat
    if "blocks" in data:
        stat["blocks"] = catalog.import_observations(ROOT, data["blocks"])
    for brand, item in (data.get("learned") or {}).items():
        brand = "".join(ch for ch in str(brand).lower() if ch.isalnum() or ch in "-_")
        if not brand or not (ROOT / "brands" / brand).is_dir():
            continue
        base = ROOT / "brands" / brand / "learned"
        params = item.get("params") or {}
        if params:
            path = base / "live" / "params.json"
            mine = _load_json(path, {})
            for tx, reqs in params.items():
                for req, specs in reqs.items():
                    have = mine.setdefault(tx, {}).setdefault(req, [])
                    keys = {(x["pos"], x["size"]) for x in have}
                    for sp in specs:
                        if (sp.get("pos"), sp.get("size")) not in keys:
                            sp = dict(sp, source="общая база: " + str(sp.get("source", ""))[:120])
                            have.append(sp)
                            stat["params"] += 1
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(mine, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        notes = item.get("notes") or []
        if notes:
            path = base / "notes.jsonl"
            existing = set(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else set()
            texts = {json.loads(l).get("text") for l in existing if l.strip()}
            with path.open("a", encoding="utf-8") as fh:
                for n in notes:
                    if n.get("text") and n["text"] not in texts:
                        fh.write(json.dumps(dict(n, shared=True), ensure_ascii=False) + "\n")
                        texts.add(n["text"])
                        stat["notes"] += 1
        for name, proc in (item.get("procedures") or {}).items():
            safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_")[:60]
            dest = base / "shared" / f"{safe}.json"
            if safe and not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(json.dumps(proc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
                stat["procedures"] += 1
    for car in data.get("cars") or []:
        brand = str(car.get("brand") or "").lower()
        if not brand or not (ROOT / "brands" / brand).is_dir():
            continue
        path = ROOT / "brands" / brand / "learned" / "support_stats.json"
        stats = _load_json(path, {})
        for key, ok in (car.get("support") or {}).items():
            row = stats.setdefault(str(key), [0, 0])
            row[0] += 1 if ok else 0
            row[1] += 1
            stat["support"] += 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(stats, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    return stat


def _remote(url: str, token: str) -> Iterable[tuple]:
    q = urllib.parse.urlencode({"token": token})
    with urllib.request.urlopen(f"{url.rstrip('/')}/list?{q}", timeout=30) as r:
        keys: List[str] = json.loads(r.read().decode("utf-8"))
    for key in keys:
        q = urllib.parse.urlencode({"token": token, "key": key})
        with urllib.request.urlopen(f"{url.rstrip('/')}/get?{q}", timeout=30) as r:
            yield key, json.loads(r.read().decode("utf-8"))


def main(argv: List[str]) -> int:
    done = set(_load_json(done_path, []))
    if "--url" in argv:
        url = argv[argv.index("--url") + 1]
        token = argv[argv.index("--token") + 1] if "--token" in argv else ""
        source = _remote(url, token)
    elif len(argv) > 1:
        path = Path(argv[1])
        paths = [path] if path.is_file() else sorted(path.glob("*.json"))
        source = ((str(p), _load_json(p, {})) for p in paths)
    else:
        print(__doc__)
        return 2
    total = {"blocks": 0, "packets": 0, "params": 0, "notes": 0, "procedures": 0, "support": 0}
    for key, data in source:
        if key in done:
            continue
        for k, v in merge_bundle(data).items():
            total[k] += v
        total["packets"] += 1
        done.add(key)
    done_path.parent.mkdir(parents=True, exist_ok=True)
    done_path.write_text(json.dumps(sorted(done), ensure_ascii=False) + "\n", encoding="utf-8")
    print("Собрано:", total)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
