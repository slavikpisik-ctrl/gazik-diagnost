"""Мост для других ИИ: инструкция AGENTS.md, профили инструментов, готовые настройки MCP."""
import json
import sys
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.server.mcpserver import MCPServer

from bridge import agents_doc, profiles
from bridge import server as srv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "setup"))
import register_other_ai as reg  # noqa: E402


def _copy_server():
    new = MCPServer("copy")
    for t in srv.server._tool_manager.list_tools():
        new.add_tool(t.fn, name=t.name, description=t.description, annotations=t.annotations)
    return new


def test_agents_md_is_current():
    assert (ROOT / "AGENTS.md").read_text(encoding="utf-8") == agents_doc.build(), \
        "AGENTS.md устарел: python -m bridge.agents_doc"


def test_profiles():
    lite = _copy_server()
    profiles.apply(lite, "lite")
    names = {t.name for t in lite._tool_manager.list_tools()}
    assert names == set(profiles.LITE)
    assert all("\n\n" not in t.description for t in lite._tool_manager.list_tools())
    read = _copy_server()
    dropped = profiles.apply(read, "read")
    assert set(dropped) == set(profiles.CAR_CHANGING)
    left = {t.name for t in read._tool_manager.list_tools()}
    assert "misfire_test" in left and not left & set(profiles.CAR_CHANGING)


def test_guide_tool_explains_work_order():
    out = srv.guide()
    assert "Порядок работы" in out and "можно / нельзя" in out


def test_lite_over_stdio(home):
    async def run():
        p = StdioServerParameters(command=sys.executable, args=["-m", "bridge.server", "--profile", "lite"],
                                  env={"PYTHONPATH": str(ROOT), "AUTODIAG_HOME": str(home), "PYTHONUTF8": "1",
                                       "AUTODIAG_NO_EXTRAS": "1"})
        async with stdio_client(p) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                tools = {t.name for t in (await s.list_tools()).tools}
                assert tools == set(profiles.LITE)
                await s.call_tool("connect", {"adapter": "sim"})
                out = await s.call_tool("read_dtcs", {"brand": "hyundai-kia", "module": "engine"})
                assert out.content[0].text
    anyio.run(run)
    assert not (home / "logs" / "bridge_started.json").exists()


def test_register_examples_and_lmstudio(tmp_path):
    root = tmp_path / "autodiag"
    (root / "setup").mkdir(parents=True)
    reg.write_examples("C:/py.exe", str(root))
    lite = json.loads((root / "setup" / "other_ai" / "mcp_lite.json").read_text(encoding="utf-8"))
    assert lite["mcpServers"]["autodiag"]["args"][-1] == "lite"
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
    reg.add_to(cfg, "C:/py.exe", str(root))
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert set(data["mcpServers"]) == {"other", "autodiag"}
    assert list(tmp_path.glob("mcp.json.bak-*"))
