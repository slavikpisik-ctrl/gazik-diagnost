"""Прописать мост gazik в настройки приложения Claude для компьютера.

Тогда мост видит не только вкладка Code в этой папке, но и обычный чат
(в том числе облачный чат, открытый на ноутбуке): приложение передаёт ему
локальные инструменты.

Файл настроек: claude_desktop_config.json. Обычная установка держит его в
%APPDATA%\\Claude, пакетная - в %LOCALAPPDATA%\\Claude-Data\\<пакет> (её мы
пишем обязательно) и иногда в %LOCALAPPDATA%\\Packages\\Claude_*\\LocalCache\\Roaming\\Claude.
Существующие настройки не трогаем: только добавляем/обновляем запись
"gazik", перед записью кладём резервную копию.

Запуск: python setup/register_desktop.py <путь к python.exe из .venv> <корень проекта>
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import List, Tuple

NAME = "gazik"
OLD_NAMES = ("autodiag",)          # прежнее имя (Автодиаг): убираем, чтобы не было двух мостов


def config_paths(env=os.environ) -> List[Path]:
    found: List[Path] = []
    appdata = env.get("APPDATA")
    if appdata:
        found.append(Path(appdata) / "Claude" / "claude_desktop_config.json")
    local = env.get("LOCALAPPDATA")
    if local:
        packages = Path(local) / "Packages"
        if packages.is_dir():
            for pkg in sorted(packages.glob("Claude_*")):
                found.append(pkg / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json")
    # Пакетная версия Claude для Windows (проверено на ноутбуке 19.11.2026):
    # настройки в %LOCALAPPDATA%\Claude-Data\<пакет>\claude_desktop_config.json
    if local:
        data = Path(local) / "Claude-Data"
        if data.is_dir():
            for pkg in sorted(data.iterdir()):
                if pkg.is_dir():
                    found.append(pkg / "claude_desktop_config.json")
    # обычный путь - всегда; остальные - только если папка приложения есть
    return [p for i, p in enumerate(found)
            if i == 0 or p.parent.is_dir() and p.parent.parent.name == "Claude-Data"
            or p.parent.parent.is_dir() and p.parent.parent.parent.name == "LocalCache"]


def server_entry(python: str, root: str) -> dict:
    return {"command": python, "args": ["-m", "bridge.launcher"],   # пускач: обновления без перезапуска Claude
            "env": {"GAZIK_HOME": root, "PYTHONPATH": root, "PYTHONUTF8": "1"}}


def register(path: Path, entry: dict) -> Tuple[bool, str]:
    data: dict = {}
    if path.is_file():
        text = path.read_text(encoding="utf-8-sig").strip()
        if text:
            try:
                data = json.loads(text)
            except ValueError as exc:
                return False, f"{path}: файл настроек испорчен ({exc}), не трогаю"
            if not isinstance(data, dict):
                return False, f"{path}: неожиданный формат, не трогаю"
    servers = data.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    if servers.get(NAME) == entry and not any(n in servers for n in OLD_NAMES):
        return True, f"{path}: уже прописан"
    if path.is_file():
        backup = path.with_name(path.name + time.strftime(".bak-%Y%m%d-%H%M%S"))
        shutil.copy2(path, backup)
    for old in OLD_NAMES:
        servers.pop(old, None)
    servers[NAME] = entry
    data["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return True, f"{path}: прописан"


def main(argv: List[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    entry = server_entry(argv[1], argv[2])
    ok_any = False
    for path in config_paths():
        ok, text = register(path, entry)
        ok_any = ok_any or ok
        print(("  " if ok else "  ВНИМАНИЕ: ") + text)
    if not ok_any:
        print("  Не удалось прописать мост в приложение Claude (см. выше).")
        return 1
    print("  Перезапусти приложение Claude полностью (выход из трея), чтобы оно увидело мост.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
