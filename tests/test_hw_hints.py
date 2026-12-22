"""Подсказки по железу: переходник без драйвера узнаём по VID."""
import hashlib
import json
from types import SimpleNamespace

from bridge import hw_hints


def test_vasya_uses_vendor_driver_hint():
    devices = [{"FriendlyName": "Car2diag HEX-USB", "Status": "Error",
                "InstanceId": r"USB\VID_0403&PID_FA3F\TEST"}]
    for lines in (hw_hints.hints_from(devices), hw_hints.usb_lines(devices)):
        assert "ВАСЯ Диагност" in lines[0] and "vasya_report" in lines[0]
        assert "ELM327" not in lines[0]


def test_openport_identified_by_usb_id_without_friendly_name():
    devices = [{"Status": "Error", "InstanceId": r"USB\VID_0403&PID_CC4D\TEST"}]
    for lines in (hw_hints.hints_from(devices), hw_hints.usb_lines(devices)):
        assert "Tactrix Openport 2.0" in lines[0] and "J2534" in lines[0]
        assert "FTDI" not in lines[0]


def test_scanmatik_ndis_identified_by_exact_ids():
    devices = [{"Status": "Error", "InstanceId": f"USB\\VID_20A2&PID_{pid}\\TEST"}
               for pid in ("0001", "0002", "0003")]
    for lines in (hw_hints.hints_from(devices), hw_hints.usb_lines(devices)):
        assert all("Сканматик USB-NDIS" in line for line in lines[:2])
        assert "Сканматик" not in lines[2]


def test_ch340_without_driver():
    raw = ('[{"FriendlyName":"USB2.0-Serial","Status":"Error","Class":null,'
           '"InstanceId":"USB\\\\VID_1A86&PID_7523\\\\5&2B1"},'
           '{"FriendlyName":"Some printer","Status":"Error","Class":"Printer","InstanceId":"ROOT\\\\X"}]')
    out = hw_hints.hints_from(hw_hints.parse_devices(raw))
    assert len(out) == 1 and "CH340" in out[0] and "CH341SER" in out[0]


def test_single_object_and_garbage():
    one = '{"FriendlyName":"USB Serial Port (COM7)","Status":"OK","Class":"Ports","InstanceId":"FTDIBUS\\\\VID_0403+PID_6001"}'
    out = hw_hints.hints_from(hw_hints.parse_devices(one))
    assert out and "FTDI" in out[0] and "занять порт" in out[0]
    assert hw_hints.parse_devices("не json") == [] and hw_hints.parse_devices("") == []
    assert hw_hints.windows_hints() == [] or isinstance(hw_hints.windows_hints(), list)


def test_obdlink_classic_pairing_is_scoped_to_named_bluetooth_devices():
    for model in ("OBDLink MX+", "OBDLink LX"):
        device = {"FriendlyName": model, "Status": "Error", "InstanceId": r"BTHENUM\DEV_EXAMPLE"}
        hint, = hw_hints.hints_from([device])
        assert model in hint and "Pair" in hint and "COM" in hint and "1234" not in hint
        assert "Pair" not in " ".join(hw_hints.hints_from([{**device, "InstanceId": r"USB\VID_FFFF&PID_FFFF"}]))


def test_j2534_and_unknown_usb_devices():
    from bridge.hw_hints import hints_from
    out = hints_from([{"FriendlyName": "Scanmatik 2 PRO", "Status": "Error", "Class": "USB",
                       "InstanceId": "USB\\VID_1234&PID_5678\\0001"},
                      {"FriendlyName": "Неизвестное устройство", "Status": "Error", "Class": "",
                       "InstanceId": "USB\\VID_ABCD&PID_0001\\5&1"}])
    assert "Сканматик воткнут" in out[0] and "scanmatik.ru" in out[0]
    assert "USB-устройство без драйвера" in out[1] and "VID_ABCD PID_0001" in out[1]


def test_windows_inventory_reuses_pnp_and_matches_verified_cache(tmp_path, monkeypatch):
    cache = tmp_path / "logs" / "adapter_drivers"
    cache.mkdir(parents=True)
    payload = b"fixture CAB"
    package = cache / "cp210x.cab"
    package.write_bytes(payload)
    (cache / "cp210x.json").write_text(json.dumps({
        "package": package.name,
        "usb_ids": ["10C4:EA60"],
        "architecture": "AMD64",
        "min_windows_build": 26200,
        "catalog_signature": "Valid",
        "sha256": hashlib.sha256(payload).hexdigest().upper(),
    }), encoding="utf-8")
    devices = [
        {"FriendlyName": "CP210x", "Status": "Error", "InstanceId": r"USB\VID_10C4&PID_EA60\TEST"},
        {"FriendlyName": "OEM-UART", "Status": "Error", "InstanceId": r"USB\VID_10C4&PID_FFFF\TEST"},
    ]
    calls = []

    def pnp(cmd, timeout):
        calls.append(cmd)
        return json.dumps(devices)

    monkeypatch.setattr(hw_hints, "_run_ps", pnp)
    monkeypatch.setattr(hw_hints, "sys", SimpleNamespace(
        platform="win32", getwindowsversion=lambda: SimpleNamespace(build=26200)))
    monkeypatch.setenv("PROCESSOR_ARCHITEW6432", "AMD64")
    usb, hints = hw_hints.windows_inventory(tmp_path, include_hints=True)
    assert len(usb) == 2 and calls == [hw_hints.PS_CMD]
    assert "logs/adapter_drivers/cp210x.cab" in hints[0] and ".cab" not in hints[1]

    older = hw_hints.hints_from(devices, cache=cache, build=26100, arch="AMD64")
    other_arch = hw_hints.hints_from(devices, cache=cache, build=26200, arch="ARM64")
    package.write_bytes(b"corrupt")
    damaged = hw_hints.hints_from(devices, cache=cache, build=26200, arch="AMD64")
    assert all(".cab" not in lines[0] for lines in (older, other_arch, damaged))


def test_ftdi_bus_identifier_preserves_exact_product_id():
    identifier = r"FTDIBUS\VID_0403+PID_6001+SERIAL\0000"
    assert hw_hints.USB_ID.match(identifier).groups() == ("0403", "6001")
    assert hw_hints.USB_ID.match(r"FTDIBUS\COMPORT&VID_0403&PID_6001").groups() == ("0403", "6001")


# --- ELM327: следы в Windows и поиск, когда драйвер Сканматика уже стоит -------------------------
MAC = "001DA568988B"
ELM_TRACE = json.dumps({"dev": [], "drv": "", "elm": [
    {"FriendlyName": "OBDII", "Status": "OK", "Class": "Bluetooth", "Present": True,
     "InstanceId": f"BTHENUM\\DEV_{MAC}\\7&1A2B&0&BLUETOOTHDEVICE_{MAC}"},
    {"FriendlyName": "Стандартный последовательный порт по соединению Bluetooth (COM5)", "Status": "OK",
     "Class": "Ports", "Present": True,
     "InstanceId": f"BTHENUM\\{{00001101-0000-1000-8000-00805F9B34FB}}_LOCALMFG&0002\\7&1A2B&0&{MAC}_C00000000"},
    {"FriendlyName": "V-LINK", "Status": "Unknown", "Class": "Bluetooth", "Present": False,
     "InstanceId": "BTHENUM\\DEV_AABBCCDDEEFF\\7&1&0&BLUETOOTHDEVICE_AABBCCDDEEFF"},
    {"FriendlyName": "ScanX", "Status": "OK", "Class": "Bluetooth", "Present": True,
     "InstanceId": "BTHLE\\DEV_112233445566\\7&1&0&112233445566"},
    {"FriendlyName": "USB-SERIAL CH340", "Status": "Error", "Class": "", "Present": True,
     "InstanceId": "USB\\VID_1A86&PID_7523\\5&1"},
    {"FriendlyName": "USB Serial Port (COM7)", "Status": "Unknown", "Class": "Ports", "Present": False,
     "InstanceId": "FTDIBUS\\VID_0403+PID_6001+A1\\0000"},
    {"FriendlyName": "Car2diag", "Status": "OK", "Class": "USB", "Present": True,
     "InstanceId": "USB\\VID_0403&PID_FA3F\\1"}]}, ensure_ascii=False)


def test_elm_traces_name_port_and_missing_driver():
    lines = hw_hints.elm_lines(ELM_TRACE)
    assert len(lines) == 5, lines
    assert "«OBDII»" in lines[0] and "port='COM5'" in lines[0]
    assert "COM-порта нет" in lines[1] and "сейчас не на связи" in lines[1]
    assert "Bluetooth LE «ScanX»" in lines[2] and "adapter='ble'" in lines[2]
    assert "CH340" in lines[3] and "драйвера нет" in lines[3]
    assert "FTDI" in lines[4] and "сейчас не воткнут" in lines[4]
    assert hw_hints.elm_lines("мусор") == [] and hw_hints.elm_lines("[]") == []


def test_ready_j2534_driver_hides_only_its_own_hint():
    devices = [{"FriendlyName": "SCANMATIK 2", "Status": "OK", "InstanceId": "USB\\VID_20A2&PID_0001\\1"},
               {"FriendlyName": "USB2.0-Serial", "Status": "Error", "InstanceId": "USB\\VID_1A86&PID_7523\\1"}]
    assert len(hw_hints.hints_from(devices)) == 2
    (only,) = hw_hints.hints_from(devices, j2534_ready=True)
    assert "CH340" in only


def test_search_with_scanmatik_driver_still_reports_elm(monkeypatch, tmp_path):
    from bridge import monitor, server
    from bridge.transports import TransportError, ble, elm327, j2534
    driver = {"name": "SM2 USB", "vendor": "Scanmatik", "usable": True, "dll": "smj2534.dll", "dll_bits": 32,
              "helper": True}
    near = [{"address": "AA:BB:CC:DD:EE:01", "name": "Мой адаптер", "rssi": -40, "uuids": [], "elm": False}]
    monkeypatch.setattr(j2534, "list_devices", lambda: [driver])
    monkeypatch.setattr(elm327, "list_serial_ports", lambda: [])
    monkeypatch.setattr(ble, "available", lambda: True)
    monkeypatch.setattr(ble, "list_devices", lambda *a: near)
    monkeypatch.setattr(ble, "LAST_ERROR", "")
    monkeypatch.setattr(hw_hints, "windows_survey", lambda *a, **k: hw_hints.Survey())
    assert "Windows не успела ответить" in server.adapters()   # молчание - не «адаптера нет»
    found = hw_hints.Survey(True, elm=hw_hints.elm_lines(ELM_TRACE))
    monkeypatch.setattr(hw_hints, "windows_survey", lambda *a, **k: found)
    text = server.adapters()
    assert "«OBDII»" in text and "«Мой адаптер» ble:AA:BB:CC:DD:EE:01" in text

    # В журнал попадает находка, а не заголовок отчёта.
    logged = monitor.summary("adapters", text)
    assert "COM: не найдено" in logged and "OBDII" in logged and "SM2 USB" in logged

    class Absent:
        def __init__(self, **kwargs):
            pass

        def open(self):
            raise TransportError("адаптер не подключён к компьютеру")
    monkeypatch.setattr(j2534, "J2534Transport", Absent)
    answer = server.connect()
    assert "ДРАЙВЕР ЕСТЬ, АДАПТЕРА НЕТ" in answer and "ELM327: COM-портов нет" in answer
    assert "«OBDII»" in answer and "«Мой адаптер»" in answer


def test_one_windows_survey_feeds_every_section(monkeypatch):
    ch340 = {"FriendlyName": "USB2.0-Serial", "Status": "Error", "Class": "", "Present": True,
             "InstanceId": "USB\\VID_1A86&PID_7523\\1"}
    answer = json.dumps({"dev": [{"FriendlyName": "SCANMATIK #1", "Present": False}], "elm": [ch340], "now": [ch340],
                         "drv": ""})
    calls = []
    monkeypatch.setattr(hw_hints.sys, "platform", "win32")
    monkeypatch.setattr(hw_hints, "_run_ps", lambda cmd, timeout: calls.append(cmd) or answer)
    survey = hw_hints.windows_survey(None, j2534_ready=True)
    assert len(calls) == 1 and survey.answered
    assert "CH340" in survey.usb[0] and "CH340" in survey.hints[0] and "драйвера нет" in survey.elm[0]
    assert "SCANMATIK #1" in survey.scanmatik[0]

    def slow(cmd, timeout):
        raise hw_hints.subprocess.TimeoutExpired(cmd, timeout)
    monkeypatch.setattr(hw_hints, "_run_ps", slow)
    assert not hw_hints.windows_survey(None).answered
