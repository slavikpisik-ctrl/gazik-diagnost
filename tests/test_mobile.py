"""Мобильный приёмник не знает VIN, не подключается к адаптеру и не открывает MCP."""
import http.client
import json
from pathlib import Path
import shutil
import subprocess
import threading

import pytest

from bridge import mobile
from bridge.mobile_obd import FRAME_READS, READS, analyze, demo_packet


def test_scanx_on_simulator_separates_gearbox():
    eng, box = analyze(demo_packet())["blocks"]
    assert eng["ecu"] == "7E8" and box["ecu"] == "7E9"
    assert eng["stored"][0]["code"] == "P0171" and box["stored"] == []
    assert "Подсос" in eng["causes"][0]["title"] and "впуска" in eng["plan"][0]["check"]
    assert "+25.0%" in eng["facts"][0]
    assert not box["plan"] and [s["id"] for s in box["sensors"]] == ["0D"]
    assert {s["id"]: s["value"] for s in eng["sensors"]}["0C"] == 800
    frame = eng["frame"]
    assert "frame" not in box and frame["code"] == "P0171" and not frame["partial"]
    assert {s["id"]: s["value"] for s in frame["sensors"]}["0C"] == 780
    assert "записан на холостом" in str(eng["causes"][0]["why"])


def test_mobile_frame_under_load_changes_plan_only_when_checked():
    packet = demo_packet("pump")
    engine = analyze(packet)["blocks"][0]
    assert "Недолив" in engine["causes"][0]["title"]
    assert "3400 об/мин" in str(engine["facts"]) and "95 км/ч" in str(engine["facts"])
    # Совместимость с обычным циклом и клиентом 1.49.0.
    packet["answers"] = {k: packet["answers"][k] for k in READS}
    ordinary = analyze(packet)["blocks"][0]
    assert "frame" not in ordinary and "Подсос" in ordinary["causes"][0]["title"]
    assert engine["sensors"] == ordinary["sensors"]


@pytest.mark.parametrize("marker", [
    "NO DATA", "7E8 05 42 02 00 00 00", "7E8 05 42 02 00 03 01", "7E8 05 42 02 01 01 71",
    "7E9 05 42 02 00 01 71", "7E8 05 41 02 00 01 71", "7E8 04 42 02 00 01",
])
def test_mobile_unconfirmed_frame_does_not_change_diagnosis(marker):
    packet = demo_packet("pump")
    packet["answers"]["020200"] = marker
    engine, box = analyze(packet)["blocks"]
    assert engine["frame"] is None and "frame" not in box
    assert "Подсос" in engine["causes"][0]["title"]
    assert "стоп-кадр" not in str(engine["facts"])


def test_partial_extended_frame_filters_other_pid_frame_and_ecu():
    packet = demo_packet("pump")
    packet["protocol"] = "9"
    answers = packet["answers"]
    for cmd, raw in answers.items():
        answers[cmd] = raw.replace("7E8 ", "18 DA F1 10 ").replace("7E9 ", "18 DA F1 18 ")
    answers["020C00"] = "18 DA F1 18 05 42 0C 00 35 20\r18 DA F1 10 05 42 0C 01 35 20"
    answers["020400"] = "18 DA F1 10 04 42 05 00 C7"
    answers["020600"] = "18 DA F1 22 04 42 06 00 7F"
    engine, box = analyze(packet)["blocks"]
    assert engine["frame"]["partial"] and "frame" not in box
    assert {s["id"] for s in engine["frame"]["sensors"]} == {"05", "07", "0D"}
    assert "Подсос" in engine["causes"][0]["title"]
    assert "под нагрузкой" not in str(engine["causes"])


@pytest.mark.parametrize("rpm,speed", [("00 00", "00"), ("03 20", "00"), ("0C 30", "28")])
def test_stopped_cranking_or_moving_frame_is_not_idle(rpm, speed):
    packet = demo_packet()
    packet["answers"]["020C00"] = f"7E8 05 42 0C 00 {rpm}"
    packet["answers"]["020D00"] = f"7E8 04 42 0D 00 {speed}"
    assert "записан на холостом" not in str(analyze(packet))


@pytest.mark.parametrize("rpm,load", [
    ("00 00", "7E8 04 42 04 00 E6"),
    ("35 20", "7E8 04 42 04 00 14"),
    ("35 20", "NO DATA"),
])
def test_frame_fuel_delivery_requires_measured_load_and_running_engine(rpm, load):
    packet = demo_packet("pump")
    packet["answers"]["020C00"] = f"7E8 05 42 0C 00 {rpm}"
    packet["answers"]["020400"] = load
    assert "код записан под нагрузкой" not in str(analyze(packet)["blocks"][0]["causes"])


def test_frame_never_substitutes_a_missing_live_ecu_or_a_complete_request_set():
    packet = demo_packet()
    packet["answers"].update(dict.fromkeys(READS, "NO DATA"))
    with pytest.raises(ValueError, match="Нет полных ответов"):
        analyze(packet)
    packet = demo_packet()
    del packet["answers"][FRAME_READS[-1]]
    with pytest.raises(ValueError, match="Неверный набор"):
        analyze(packet)


def test_extended_can_multiframe_interleaved():
    answers = dict.fromkeys(READS, "NO DATA")
    answers["03"] = ("18 DA F1 10 10 08 43 03 03 01 01 71\r"
                     "18 DA F1 18 02 43 00\r18 DA F1 10 21 12 34 55 55 55 55 55")
    answers["07"] = "18DAF1100447010301"
    eng, box = analyze({"protocol": "7", "answers": answers})["blocks"]
    assert [c["code"] for c in eng["stored"]] == ["P0301", "P0171", "P1234"]
    assert "производителя" in eng["stored"][-1]["text"]
    assert eng["pending"][0]["code"] == "P0301"
    assert box["stored"] == [] and box["pending"] is None
    assert "цилиндра 1 и 1" not in str(eng["plan"])


def test_codes_only_includes_each_ecu_and_marks_missing_pending(receiver):
    packet = demo_packet()
    packet["answers"] = {"03": packet["answers"]["03"], "07": "NO DATA",
                         "0100": "0100\rSEARCHING...\r7EA 06 41 00 80 00 00 00"}
    status, payload = request(receiver, "/scan", json.dumps(packet))
    engine, gearbox, silent = json.loads(payload)["blocks"]
    assert status == 200 and engine["ecu"] == "7E8" and gearbox["ecu"] == "7E9"
    assert engine["stored"][0]["code"] == "P0171" and gearbox["stored"] == []
    assert engine["pending"] is None and gearbox["pending"] is None
    assert silent["ecu"] == "7EA" and silent["stored"] is None and silent["pending"] is None
    assert not any(engine[k] for k in ("causes", "facts", "plan", "sensors"))
    packet["answers"].pop("07")
    assert request(receiver, "/scan", json.dumps(packet))[0] == 422


@pytest.mark.parametrize("reply", ["NO DATA", "7E8 02 47 00", "7E8 02 43 01", "7E8 04 43 01 00 00",
                                   "7E8 10 08 43 03 03 01 01 71\r7E8 22 04 20",
                                   "7E8 02 43 00\rBUFFER FULL", "7E8 02 43 00\r7E8 04 43 01 01 71"])
def test_missing_or_corrupt_is_not_zero_codes(reply):
    packet = demo_packet()
    packet["answers"]["03"] = reply
    assert analyze(packet)["blocks"][0]["stored"] is None


def test_wrong_pid_cannot_turn_missing_rpm_into_battery_fault():
    packet = demo_packet()
    packet["answers"].update({"010C": "7E8 04 41 10 00 00", "0142": "7E8 04 41 42 2A F8"})
    engine = analyze(packet)["blocks"][0]
    assert "0C" not in [s["id"] for s in engine["sensors"]]
    assert not any("АКБ" in c["title"] for c in engine["causes"])


@pytest.fixture
def receiver():
    with mobile.Receiver() as server:
        assert server.server_address[0] == "127.0.0.1"
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        try:
            yield server
        finally:
            server.shutdown()
            worker.join()


def request(server, path, data=None, key=True):
    conn = http.client.HTTPConnection(*server.server_address, timeout=3)
    try:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + server.key
        conn.request("GET" if data is None else "POST", path, data, headers)
        reply = conn.getresponse()
        assert reply.getheader("Cache-Control") == "no-store"
        assert not reply.getheader("Access-Control-Allow-Origin")
        content = reply.read()
        assert server.key.encode() not in content
        return reply.status, content
    finally:
        conn.close()


def test_only_authenticated_reports_no_transport(receiver):
    for path in mobile.FILES:
        assert request(receiver, path)[0] == 200
    for path in ("/mcp", "/../team/astra.md", "/scan", "/logs", "/?token=x"):
        assert request(receiver, path)[0] == 404
    for path in ("/check", "/demo", "/scan"):
        assert request(receiver, path, "{}", key=False)[0] == 401
    assert request(receiver, "/check", "{}")[0] == 200
    assert request(receiver, "/demo", "{}") == request(receiver, "/scan", json.dumps(demo_packet()))
    assert request(receiver, "/clear_dtcs", "{}")[0] == 404
    assert request(receiver, "/scan", "{" * 1000)[0] == 400
    assert request(receiver, "/scan", " " * (mobile.MAX_BODY + 1))[0] == 413
    for invalid in ({"04": "OK"}, {"0902": "NO DATA"}, {"03": 0}, {"03": "x" * 8193}):
        packet = demo_packet()
        packet["answers"].update(invalid)
        assert request(receiver, "/scan", json.dumps(packet))[0] == 422
    for invalid in ([], {"protocol": "6", "answers": dict.fromkeys(READS, "NO DATA")},
                    {"protocol": "3", "answers": demo_packet()["answers"]}):
        assert request(receiver, "/scan", json.dumps(invalid))[0] == 422


def test_serve_only_in_private_network(monkeypatch):
    called = []
    monkeypatch.setattr(shutil, "which", lambda _: "tailscale")
    monkeypatch.setattr(subprocess, "call", lambda args: called.append(args))
    for config in ({"TCP": {"8443": {}}}, {"AllowFunnel": {"host:443": True}}):
        monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: json.dumps(config))
        with pytest.raises(SystemExit):
            mobile.serve_private("http://127.0.0.1:8768")
    assert not called
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **k: b"{}")
    mobile.serve_private("http://127.0.0.1:8768")
    assert called == [["tailscale", "serve", "--https=8443", "http://127.0.0.1:8768"]]


@pytest.mark.skipif(not shutil.which("node"), reason="Проверка Web Bluetooth требует Node.js")
def test_web_bluetooth_client():
    test = Path(__file__).with_name("scanx.cjs")
    out = subprocess.check_output(["node", str(test)], input=json.dumps(demo_packet()).encode(), timeout=15)
    assert analyze(json.loads(out)) == analyze(demo_packet())  # ELM может вернуть эхо команды
