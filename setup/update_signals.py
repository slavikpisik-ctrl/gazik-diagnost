"""Обновить базы сигналов из открытых источников (нужен git и интернет).

python setup/update_signals.py [папка_для_загрузки]
python setup/update_signals.py --discover 12 [--all]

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
import io
import re
import zipfile
from urllib.error import URLError
from urllib.request import urlopen, Request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SIG = ROOT / "signals"
PREFERRED_MAKES = set("audi bmw mercedes opel porsche volkswagen vw skoda seat cupra "
                      "byd changan chery exeed geely gwm great haval jaecoo jetour li lynk mg "
                      "nio omoda tank xpeng zeekr leapmotor".split())


def _new_repos(out: Path):
    wanted_path = out / "WANTED.txt"
    wanted = set(wanted_path.read_text(encoding="utf-8-sig").lower().split()) if wanted_path.is_file() else set()
    candidates = []
    page = 1
    while True:
        url = f"https://api.github.com/orgs/OBDb/repos?per_page=100&sort=pushed&page={page}"
        with urlopen(Request(url, headers={"User-Agent": "Gazik-Diagnost"}), timeout=30) as response:
            repos = json.load(response)
        for repo in repos:
            name = repo["name"]
            if repo["archived"] or repo["fork"] or (out / f"{name}.json").exists():
                continue
            if re.fullmatch(r"[A-Za-z0-9]+-[A-Za-z0-9-]+", name):
                candidates.append(repo)
        if len(repos) < 100:
            break
        page += 1

    def priority(repo):
        name = repo["name"].lower()
        return name not in wanted and name.split("-", 1)[0] not in PREFERRED_MAKES

    return sorted(candidates, key=priority)


def _download_profile(name: str, branch: str) -> bytes:
    url = f"https://codeload.github.com/OBDb/{name}/zip/{branch}"
    for timeout in (15, 30):
        try:
            with urlopen(url, timeout=timeout) as response:
                return response.read(32 * 1024 * 1024 + 1)
        except (URLError, TimeoutError) as error:
            if timeout == 30:
                print(f"OBDb: {name} пропущен, архив недоступен ({error})", file=sys.stderr, flush=True)
    return b""


def discover(limit: int = 8, *, all_profiles: bool = False) -> int:
    """Пополнить OBDb новыми наборами. В режиме --all список GitHub читается один раз."""
    out = SIG / "obdb"
    manifest = out / "SOURCES.tsv"
    header, *lines = manifest.read_text(encoding="utf-8").splitlines()
    known = {line.split("\t")[0] for line in lines}
    added = 0
    if limit <= 0:
        return 0
    for repo in _new_repos(out):
        name = repo["name"]
        dest = out / f"{name}.json"
        if dest.exists():
            continue
        raw = _download_profile(name, repo["default_branch"])
        if not raw or len(raw) > 32 * 1024 * 1024:
            continue
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            sha = archive.comment.decode("ascii")
            root = archive.namelist()[0].split("/")[0]
            if not re.fullmatch("[0-9a-f]{40}", sha) or root + "/LICENSE" not in archive.namelist():
                continue
            license_text = archive.read(root + "/LICENSE").decode("utf-8-sig")
            if "Attribution-ShareAlike 4.0 International" not in license_text:
                continue
            gens = {}
            for path in archive.namelist():
                if not re.fullmatch(re.escape(root) + r"/signalsets/v3/[^/]+\.json", path):
                    continue
                data = json.loads(archive.read(path))
                if data.get("commands"):
                    gens[Path(path).stem] = data
        if not gens:
            continue
        if name in known:
            lines = [line for line in lines if line.split("\t")[0] != name]
        lines.append(f"{name}\thttps://github.com/OBDb/{name}\t{sha}")
        staging = manifest.with_suffix(".tsv.tmp")
        staging.write_text("\n".join([header, *sorted(lines)]) + "\n", encoding="utf-8")
        tmp = dest.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(gens, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        staging.replace(manifest)
        tmp.replace(dest)
        known.add(name)
        added += 1
        print(name, sha, flush=True)
        if added % limit == 0:
            if not all_profiles:
                break
            print(f"OBDb, добавлено за проход: {added}", flush=True)
    return added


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
    rows = {line.split("\t")[0]: line for line in src.read_text(encoding="utf-8").splitlines()[1:]
            if line.strip()} if src.exists() else {}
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
            rows[name] = f"{name}\thttps://github.com/OBDb/{name}\t{commit(dest)}"
    src.write_text("repo\turl\tcommit\n" + "\n".join(sorted(rows.values())) + "\n", encoding="utf-8")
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
    if argv[1:2] == ["--discover"]:
        options = argv[2:]
        sizes = [arg for arg in options if arg != "--all"]
        if len(sizes) > 1 or (sizes and not re.fullmatch(r"[+-]?\d+", sizes[0])):
            print("Использование: update_signals.py --discover [число] [--all]", file=sys.stderr)
            return 2
        print("OBDb:", discover(int(sizes[0]) if sizes else 8, all_profiles="--all" in options))
        return 0
    work = Path(argv[1]) if len(argv) > 1 else Path(tempfile.mkdtemp(prefix="gazik_signals_"))
    print("OBDb:", obdb(work), "моделей/марок")
    print("opendbc:", opendbc(work), "файлов DBC")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
