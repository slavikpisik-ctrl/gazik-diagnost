import sys, anyio
from pathlib import Path
from mcp import ClientSession, StdioServerParameters, stdio_client
ROOT = str(Path(__file__).resolve().parent.parent)

def test_mcp_stdio(home):
    async def run():
        p = StdioServerParameters(command=sys.executable, args=["-m", "bridge.server"],
                                  env={"PYTHONPATH": ROOT, "GAZIK_HOME": str(home), "PYTHONUTF8": "1"})
        async with stdio_client(p) as (r, w):
            async with ClientSession(r, w) as s:
                info = await s.initialize()
                assert info.server_info.icons[0].src.startswith("data:image/svg+xml,")
                tools = {t.name: t for t in (await s.list_tools()).tools}
                assert len(tools) == 56 and {"vasya_report", "snapshot_list", "snapshot_review", "mixture_test", "battery_test", "first_contact", "can_listen", "can_send",
                                  "service_find", "procedure_reident", "block_catalog", "firmware",
                                              "warmup_test", "job_status", "o2_test", "misfire_test", "capture_learn", "learn_label", "guide", "signals_find", "signals_read", "case_note", "garage", "share", "next_step", "procedure_undo", "param_scan", "param_hunt", "ve_test", "diesel_test", "car_info"} <= set(tools)
                for n in ("clear_dtcs", "uds_change", "procedure_run", "procedure_undo", "can_send"):
                    assert tools[n].meta["anthropic/requiresUserInteraction"] is True
                await s.call_tool("connect", {"adapter": "sim"})
                out = await s.call_tool("obd_scan", {})
                assert "P0171" in out.content[0].text
    anyio.run(run)
