"""Подключение моста к другим ИИ (не Claude): готовые настройки MCP с путями этого компьютера.

python setup/register_other_ai.py <python.exe из .venv> <корень проекта> [--lmstudio]

Пишет setup/other_ai/mcp_lite.json, mcp_read.json, mcp_full.json - их содержимое вставляется
в настройки MCP любого клиента (LM Studio, Cursor, Gemini CLI, Jan, Continue...).
--lmstudio: добавить мост в LM Studio (~/.lmstudio/mcp.json, профиль lite). Чужие записи
не трогаем, перед записью - резервная копия.
"""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

NAME = "gazik"


def entry(python: str, root: str, profile: str) -> dict:
    return {"command": python, "args": ["-m", "bridge.server", "--profile", profile],
            "env": {"PYTHONPATH": root, "PYTHONUTF8": "1", "GAZIK_PROFILE": profile}}


def write_examples(python: str, root: str) -> Path:
    out = Path(root) / "setup" / "other_ai"
    out.mkdir(parents=True, exist_ok=True)
    for profile in ("lite", "read", "full"):
        data = {"mcpServers": {NAME: entry(python, root, profile)}}
        (out / f"mcp_{profile}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                                                 encoding="utf-8")
    return out


def add_to(config: Path, python: str, root: str, profile: str = "lite") -> None:
    data = {}
    if config.is_file():
        try:
            data = json.loads(config.read_text(encoding="utf-8") or "{}")
        except ValueError:
            raise SystemExit(f"{config}: файл испорчен (не JSON) - поправь руками, я его не трогаю")
        shutil.copy2(config, config.with_name(config.name + f".bak-{time.strftime('%Y%m%d_%H%M%S')}"))
    servers = data.setdefault("mcpServers", {})
    servers.pop("autodiag", None)                 # прежнее имя программы
    servers[NAME] = entry(python, root, profile)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv) -> int:
    if len(argv) < 3:
        print(__doc__)
        return 2
    python, root = argv[1], argv[2]
    out = write_examples(python, root)
    print(f"Настройки для других ИИ: {out}\\mcp_lite.json (локальные модели), mcp_read.json, mcp_full.json")
    if "--lmstudio" in argv:
        cfg = Path.home() / ".lmstudio" / "mcp.json"
        add_to(cfg, python, root)
        print(f"Мост прописан в LM Studio: {cfg} (профиль lite). Перезапусти LM Studio, "
              "в чате включи инструмент gazik и выбери модель с поддержкой инструментов (tool use).")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
