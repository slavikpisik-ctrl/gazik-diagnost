"""Сырая шина CAN: прослушка, поиск сигнала по действию человека, отправка с защитой."""
import pytest

from bridge import bus
from bridge import server as srv
from bridge.session import Session
from bridge.transports.elm327 import Elm327Transport
from bridge.transports.j2534 import J2534Transport
from bridge.transports.sim import demo_car, kia_car
from tests.fakes import FakeElm, FakeJ2534Api


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def _frames():
    out = []
    for k in range(200):                     # 4 с по 20 мс
        t = k * 0.02
        after = t >= 2.0
        out.append((t, 0x100, bytes([k & 0x0F, 0x01 if after else 0x00, 0, 0])))   # счётчик + выключатель
        out.append((t, 0x200, bytes([0, 0, (60 if after else 10) + (k % 2), 0])))   # аналог с дрожью
        out.append((t, 0x300, bytes([0x55, 0xAA])))                                  # стоит на месте
        if after:
            out.append((t, 0x400, bytes([0x01])))                                    # появился
    return out


def test_diff_finds_switch_and_shift_and_ignores_counters():
    d = bus.diff(_frames(), 2.0)
    kinds = {(c.can_id, c.byte): c for c in d.changes}
    assert kinds[(0x100, 1)].kind == "switch" and kinds[(0x100, 1)].bits == 0x01
    assert kinds[(0x200, 2)].kind == "shift"
    assert (0x100, 0) not in kinds and not any(c.can_id == 0x300 for c in d.changes)
    assert d.appeared == [0x400] and d.gone == []
    stats = {s.can_id: s for s in bus.summarize(_frames(), 4.0)}
    assert stats[0x100].hz == 50 and stats[0x300].varying == []
    text = "\n".join(bus.render_diff(d))
    assert "100 байт 1: было 00 -> стало 01 (бит 0) - чёткое переключение" in text


def test_flag_next_to_counter_is_found():
    """Флаг тормоза в одном байте со счётчиком: побитно всё равно находится."""
    frames = [(k * 0.02, 0x2A0, bytes([((k & 0x0F) << 4) | (1 if k * 0.02 >= 2.0 else 0)]))
              for k in range(200)]
    d = bus.diff(frames, 2.0)
    assert [(c.can_id, c.byte, c.kind, c.bits) for c in d.changes] == [(0x2A0, 0, "switch", 0x01)]
    assert "2A0 байт 0 бит 0: было 0 -> стало 1" in "\n".join(bus.render_diff(d))


def test_can_listen_finds_brake_pedal(s):
    s.connect("sim")
    out = s.can_listen(seconds=6, mark_after=3)
    assert "разных ID 5" in out and "1A0" in out
    assert "1A0 байт 0: было 00 -> стало 01 (бит 0) - чёткое переключение" in out
    assert "0C9 байт 0" not in out                     # счётчик не выдаём за сигнал
    path = out.rsplit("Все кадры: ", 1)[1].strip()
    assert open(path, encoding="utf-8-sig").readline().startswith("время, с;ID")
    only = s.can_listen(seconds=2, ids="1A0")
    assert "разных ID 1" in only


def test_can_send_guards(s):
    s.connect("sim")
    car = s.session.transport.car
    out = s.can_send("7DF", "02 01 0D", "OBD скорость сырым кадром")
    assert "7E8  03 41 0D 00" in out
    assert "уже шлёт блок машины" in s.can_send("1A0", "01 1E 00 00 00 00 00 00", "подмена тормоза")
    assert "запрещён" in s.can_send("7E0", "02 10 02", "сессия программирования")
    assert "запрещён" in s.can_send("7E0", "03 34 00 44", "прошивка")
    assert "запрещён" in s.can_send("6F1", "12 02 10 02", "BMW: программирование")
    assert "reason" in s.can_send("7DF", "02 01 00", " ")
    car.ecu("engine").obd_pids[0x0D] = b"\x1E"
    assert "машина едет (30 км/ч)" in s.can_send("7DF", "02 01 00", "на ходу")
    journal = s.journal_tail(50)
    assert "can_send" in journal


def test_raw_over_j2534():
    car = kia_car()
    api = FakeJ2534Api(car)
    api.capture_frames = [(int(ts * 1e6), cid, data) for ts, cid, data in car.broadcast(0, 1.0)]
    t = J2534Transport(api=api)
    t.open()
    got = []
    t.listen(1.0, lambda ts, cid, data: got.append(cid), None)
    assert {0x0C9, 0x1A0, 0x12D} <= set(got)
    replies = t.send_raw([(0x7DF, b"\x02\x01\x0D\x00\x00\x00\x00\x00")], 0.05, 0.2)
    assert any(cid == 0x7E8 and data[1:3] == b"\x41\x0D" for _, cid, data in replies)
    assert t.request(0x7E0, 0x7E8, b"\x22\xF1\x90")[:3] == b"\x62\xF1\x90"   # диагностика жива
    t.close()


def test_raw_over_elm327():
    car = demo_car()
    fake = FakeElm(car)
    fake.atma_window = 0.5
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: fake)
    t.open()
    got = []
    t.listen(0.3, lambda ts, cid, data: got.append(cid), None)
    assert {0x0C9, 0x1A0} <= set(got)
    got.clear()
    t.listen(0.3, lambda ts, cid, data: got.append(cid), [0x1A0])
    assert set(got) == {0x1A0} and "ATCRA1A0" in fake.commands
    replies = t.send_raw([(0x7DF, b"\x02\x01\x0D")], 0.05, 0.2)
    assert any(cid == 0x7E8 for _, cid, _ in replies) and "ATCAF0" in fake.commands
    assert t.request_functional(0x7DF, b"\x09\x02", 1.0)       # после - снова обычная диагностика
    assert fake.caf is True


def test_first_contact(s):
    s.connect("sim", "kia")
    out = s.first_contact()
    assert "ИТОГ: работает - адаптер, OBD двигателя, блоки марки hyundai-kia, сырая шина" in out
    assert "коды: P0171" in out


def test_first_contact_over_j2534(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    car = kia_car()
    api = FakeJ2534Api(car)
    api.capture_frames = [(int(ts * 1e6), cid, data) for ts, cid, data in car.broadcast(0, 1.0)]
    t = J2534Transport(api=api)
    t.open()
    monkeypatch.setattr(srv, "session", Session(home))
    srv.session.attach(t, already_open=True)
    out = srv.first_contact()
    srv.session.detach()
    assert "J2534" in out and "OBD двигателя" in out.split("ИТОГ")[1]
    assert "обмен блоков виден" in out
