"""Учёба у сканера: живые данные из записи шины -> названия и масштабы -> live_record."""
import pytest

from bridge import learn
from bridge import server as srv
from bridge.capture import CaptureWriter
from bridge.session import Session


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def _sf(can_id, payload):
    """Однокадровое ISO-TP сообщение."""
    data = bytes([len(payload)]) + payload
    return can_id, data + b"\x55" * (8 - len(data))


def write_capture(home, name="scanner_live"):
    """Как будто Сканматик 40 с опрашивал 3 DID: обороты (x4), ОЖ (+40), константу."""
    path = home / "logs" / "captures" / f"{name}.log"
    w = CaptureWriter(path, {"started": "test", "note": "экран параметров"})
    for i in range(80):
        t = i * 0.5
        rpm = 750 if t < 15 else (750 + (t - 15) * 350 if t < 20 else 2500)
        ect = 60 + int(t / 2)
        for j, (did, data) in enumerate(((0xF40C, int(rpm * 4).to_bytes(2, "big")), (0x1001, bytes([ect + 40])),
                                         (0x1002, b"\x12\x34"))):
            req = bytes([0x22, did >> 8, did & 0xFF])
            w.on_frame(t + j * 0.1, *_sf(0x7E0, req))
            w.on_frame(t + j * 0.1 + 0.01, *_sf(0x7E8, bytes([0x62, did >> 8, did & 0xFF]) + data))
    w.close()
    return name


def test_learn_table_and_labels(s, home):
    name = write_capture(home)
    out = s.capture_learn(name, "hyundai-kia")
    assert "22 F40C" in out and "поле 0:2: сырое 3000..10000" in out, out
    assert "22 1002" in out and "ничего не меняется" in out

    out = s.learn_label(name, "hyundai-kia", "22 F40C", "Обороты", "750-2500", unit="об/мин")
    assert "поле 0:2 x 0.25 +0" in out and "совпадает" in out, out
    out = s.learn_label(name, "hyundai-kia", "22 1001", "ОЖ", "60@0; 79@39.5", unit="°C")
    assert "x 1 -40" in out, out
    stored = learn.params_for(home, "hyundai-kia", 0x7E0, "22 F40C")
    assert stored[0]["name"] == "Обороты" and stored[0]["scale"] == 0.25

    s.connect("sim", "kia")
    eng = s.session.transport.car.ecu("engine")
    eng.dids[0xF40C] = (812 * 4).to_bytes(2, "big")
    out = s.live_record(seconds=2, what="F40C", brand="hyundai-kia", module="engine", period=0.2)
    assert "Обороты, об/мин [22 F40C.0]: 812" in out, out


def test_fit_snaps_to_round_scale():
    assert learn.fit([(3000, 750.0), (10000, 2500.0)]) == (0.25, 0.0)
    k, b = learn.fit([(100, 60.0), (139, 99.0)])
    assert (k, b) == (1.0, -40.0)
    assert learn.parse_shown("-20-80")[1] == [(None, -20.0), (None, 80.0)]


def test_unknown_request_is_explained(s, home):
    name = write_capture(home)
    out = s.learn_label(name, "hyundai-kia", "22 ABCD", "X", "1-2")
    assert "нет удачных чтений" in out
