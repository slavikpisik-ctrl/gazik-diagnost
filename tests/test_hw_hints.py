"""Подсказки по железу: переходник без драйвера узнаём по VID."""
from bridge import hw_hints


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


def test_j2534_and_unknown_usb_devices():
    from bridge.hw_hints import hints_from
    out = hints_from([{"FriendlyName": "Scanmatik 2 PRO", "Status": "Error", "Class": "USB",
                       "InstanceId": "USB\\VID_1234&PID_5678\\0001"},
                      {"FriendlyName": "Неизвестное устройство", "Status": "Error", "Class": "",
                       "InstanceId": "USB\\VID_ABCD&PID_0001\\5&1"}])
    assert "Сканматик воткнут" in out[0] and "scanmatik.ru" in out[0]
    assert "USB-устройство без драйвера" in out[1] and "VID_ABCD PID_0001" in out[1]
