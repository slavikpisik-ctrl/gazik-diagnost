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
