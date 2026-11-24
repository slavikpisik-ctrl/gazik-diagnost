import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
import register_desktop as rd  # noqa: E402


def test_merge_keeps_existing_settings(tmp_path):
    env = {"APPDATA": str(tmp_path / "roam"), "LOCALAPPDATA": str(tmp_path / "local")}
    store = tmp_path / "local/Packages/Claude_abc123/LocalCache/Roaming/Claude"
    store.mkdir(parents=True)
    paths = rd.config_paths(env)
    assert len(paths) == 2
    paths[0].parent.mkdir(parents=True)
    paths[0].write_text(json.dumps({"mcpServers": {"other": {"command": "x"}},
                                    "globalShortcut": "Ctrl+Space"}), "utf-8")
    entry = rd.server_entry(r"C:\gazik-diagnost\.venv\Scripts\python.exe", r"C:\gazik-diagnost")
    for p in paths:
        assert rd.register(p, entry)[0]
    merged = json.loads(paths[0].read_text("utf-8"))
    assert merged["globalShortcut"] == "Ctrl+Space"
    assert set(merged["mcpServers"]) == {"other", "gazik"}
    assert list(paths[0].parent.glob("*.bak-*"))            # резервная копия есть
    assert json.loads(paths[1].read_text("utf-8"))["mcpServers"]["gazik"] == entry
    assert "уже прописан" in rd.register(paths[0], entry)[1]


def test_broken_config_is_not_touched(tmp_path):
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text("{ сломано", "utf-8")
    ok, text = rd.register(cfg, rd.server_entry("py", "root"))
    assert not ok and "не трогаю" in text
    assert cfg.read_text("utf-8") == "{ сломано"


def test_packaged_claude_data_path(tmp_path):
    """Пакетный Claude: настоящие настройки в Claude-Data, рядом свои параметры."""
    env = {"APPDATA": str(tmp_path / "roam"), "LOCALAPPDATA": str(tmp_path / "local")}
    real = tmp_path / "local/Claude-Data/claude_pzs8sxrjxfjjc"
    real.mkdir(parents=True)
    cfg = real / "claude_desktop_config.json"
    cfg.write_text(json.dumps({"preferences": {"coworkPreferredBrowser": "built_in"}}), "utf-8")
    paths = rd.config_paths(env)
    assert cfg in paths
    entry = rd.server_entry("py", "root")
    assert rd.register(cfg, entry)[0]
    data = json.loads(cfg.read_text("utf-8"))
    assert data["preferences"]["coworkPreferredBrowser"] == "built_in"
    assert data["mcpServers"]["gazik"] == entry


def test_old_name_is_replaced(tmp_path):
    """Программа звалась «Автодиаг» (ключ autodiag): после установки - один мост gazik."""
    cfg = tmp_path / "claude_desktop_config.json"
    cfg.write_text(json.dumps({"mcpServers": {"autodiag": {"command": "old"}, "other": {"command": "x"}}}), "utf-8")
    entry = rd.server_entry(r"C:\gazik-diagnost\.venv\Scripts\python.exe", r"C:\gazik-diagnost")
    assert rd.register(cfg, entry)[0]
    assert set(json.loads(cfg.read_text("utf-8"))["mcpServers"]) == {"other", "gazik"}
