"""Обновить базы сигналов из открытых источников (нужен git и интернет).

python setup/update_signals.py [папка_для_загрузки]

OBDb (github.com/OBDb/<Марка-Модель>, CC BY-SA 4.0): репозитории из signals/obdb/SOURCES.tsv
плюс новые из signals/obdb/WANTED.txt (по одному имени на строку). Из каждого берутся только
signalsets/v3/*.json; описания и отладочные фильтры убираются, остальное - как в источнике.
opendbc (github.com/commaai/opendbc, MIT): все .dbc из opendbc/dbc.
Скачанное - только данные (JSON и DBC): код из этих репозиториев не запускается.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIG = ROOT / "signals"


def clone(url: str, dest: Path) -> bool:
    r = subprocess.run(["git", "clone", "-q", "--depth", "1", url, str(dest)], capture_output=True, text=True)
    return r.returncode == 0


def commit(repo: Path) -> str:
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def obdb(work: Path) -> int:
    out = SIG / "obdb"
    names = []
    src = out / "SOURCES.tsv"
    if src.is_file():
        names += [l.split("\t")[0] for l in src.read_text(encoding="utf-8").splitlines()[1:] if l.strip()]
    wanted = out / "WANTED.txt"
    if wanted.is_file():
        names += [l.strip() for l in wanted.read_text(encoding="utf-8").splitlines() if l.strip()]
    rows = []
    for name in sorted(set(names)):
        dest = work / "obdb" / name
        if not clone(f"https://github.com/OBDb/{name}", dest):
            print("нет:", name)
            continue
        gens = {}
        for f in sorted((dest / "signalsets" / "v3").glob("*.json")):
            d = json.loads(f.read_text(encoding="utf-8"))
            for c in d.get("commands", []):
                c.pop("dbgfilter", None)
                for s in c.get("signals", []):
                    s.pop("description", None)
                    s.pop("suggestedMetric", None)
            gens[f.stem] = d
        if gens:
            (out / f"{name}.json").write_text(json.dumps(gens, ensure_ascii=False, separators=(",", ":")),
                                              encoding="utf-8")
            rows.append(f"{name}\thttps://github.com/OBDb/{name}\t{commit(dest)}")
    src.write_text("repo\turl\tcommit\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return len(rows)


def opendbc(work: Path) -> int:
    dest = work / "opendbc"
    if not clone("https://github.com/commaai/opendbc", dest):
        print("opendbc не скачался")
        return 0
    out = SIG / "opendbc"
    base = dest / "opendbc" / "dbc"
    n = 0
    for f in base.rglob("*.dbc"):
        target = out / f.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, target)
        n += 1
    shutil.copy2(dest / "LICENSE", out / "LICENSE")
    (out / "SOURCE.txt").write_text(f"https://github.com/commaai/opendbc commit {commit(dest)}: opendbc/dbc (только .dbc)\n",
                                    encoding="utf-8")
    return n


def main(argv) -> int:
    work = Path(argv[1]) if len(argv) > 1 else Path(tempfile.mkdtemp(prefix="gazik_signals_"))
    print("OBDb:", obdb(work), "моделей/марок")
    print("opendbc:", opendbc(work), "файлов DBC")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
