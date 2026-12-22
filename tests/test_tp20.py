"""Старые VAG: VW TP2.0 + KWP2000 на эмуляторе шины."""
import pytest

from bridge import server as srv
from bridge import tp20
from bridge.session import Session
from bridge.transports.sim import SimKwpEcu, SimRawCan, SimTp20Bus, old_vw_bus


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def make(bus=None, **kw):
    bus = bus or old_vw_bus()
    t = tp20.Tp20Transport(SimRawCan(bus), **kw)
    t.open()
    return bus, t


def test_channel_and_session():
    bus, t = make()
    resp = t.request(0x01, 0, tp20.IDENT, 1.0)
    assert resp[:2] == b"\x5A\x9B"
    text = tp20.decode_ident(resp)
    assert "03C906056DP" in text and "1.4l R4 TSI" in text
    engine = bus.ecus[0x01]
    assert engine.requests_seen[0] == b"\x10\x89"          # сессия открыта сама
    setup = [d for cid, d in bus.bus_log if cid == 0x200]
    assert setup[0][:2] == b"\x01\xC0"


def test_dtcs_and_clear():
    bus, t = make()
    resp = t.request(0x01, 0, tp20.READ_DTCS, 1.0)
    codes = tp20.decode_dtcs(resp)
    assert codes == ["16555 (= P0171), статус 0x60 - смесь слишком бедная, банк 1",
                     "17978 (= P1570), статус 0x60"]
    assert t.request(0x01, 0, tp20.CLEAR_DTCS, 1.0)[:1] == b"\x54"
    assert tp20.decode_dtcs(t.request(0x01, 0, tp20.READ_DTCS, 1.0)) == []


def test_silent_module():
    _, t = make()
    with pytest.raises(tp20.Tp20Silent):
        t.request(0x42, 0, tp20.IDENT, 0.2)


def test_long_messages_both_ways():
    """Ответ и запрос длиннее одного блока (15 пакетов): подтверждения по ходу."""
    long_ident = bytes(range(0x30, 0x7A)) * 2              # 148 байт
    bus = SimTp20Bus([SimKwpEcu(0x01, long_ident)])
    _, t = make(bus)
    resp = t.request(0x01, 0, tp20.IDENT, 1.0)
    assert resp == b"\x5A\x9B" + long_ident
    acks = [d for cid, d in bus.bus_log if d and d[0] >> 4 == 0xB and cid != 0x300]
    assert acks, "тестер подтверждал пакеты блока"
    big = b"\x31" + bytes(120)
    resp = t.request(0x01, 0, big, 1.0)
    assert resp == b"\x7F\x31\x11"                          # дошло целиком, блок ответил


def test_channel_reopens_after_idle():
    bus, t = make(idle_check=0.0)
    t.request(0x01, 0, tp20.IDENT, 1.0)
    bus.channels.clear()                                     # блок закрыл канал (долго молчали)
    bus.ecus[0x01].session = 0
    resp = t.request(0x01, 0, tp20.IDENT, 1.0)
    assert resp[:2] == b"\x5A\x9B"
    assert bus.ecus[0x01].requests_seen.count(b"\x10\x89") == 2


def test_one_channel_at_a_time():
    bus, t = make()
    t.request(0x01, 0, tp20.IDENT, 1.0)
    t.request(0x03, 0, tp20.IDENT, 1.0)
    assert len(bus.channels) == 1                           # канал двигателя закрыт (A8)


def test_codes():
    assert tp20.vag_code_text(16684) == "16684 (= P0300)"
    assert tp20.vag_code_text(17965) == "17965 (= P1557)"
    assert tp20.vag_code_text(1130) == "01130"
    assert tp20.decode_dtcs(b"\x58\x01\xFF\xFF\x88") == []


def test_read_dtcs_uses_packed_sae_after_powertrain_rejects_vag_format(s, monkeypatch):
    s.connect("sim", "vw-old", auto_check="no")
    transport = s.session.transport
    request = transport.request
    requests = []
    packed = True

    def audi_request(tx, rx, payload, timeout):
        if tx == 1:
            requests.append(payload)
            if packed:
                if payload == tp20.READ_DTCS:
                    return bytes.fromhex("7F 18 12")
                if payload == tp20.READ_POWERTRAIN_DTCS:
                    return bytes.fromhex("58 02 16 72 21 10 63 31")
        return request(tx, rx, payload, timeout)

    monkeypatch.setattr(transport, "request", audi_request)
    faults = s.read_dtcs("vag", "engine")
    assert "P1063, статус 0x31" in faults
    assert "P1672, статус 0x21" in faults
    assert requests == [tp20.READ_DTCS, tp20.READ_POWERTRAIN_DTCS]
    requests.clear()
    assert s.read_dtcs("vag", "engine") == faults
    assert requests == [tp20.READ_POWERTRAIN_DTCS]
    assert "P1063, статус 0x31" in s.uds_read("vag", "01", "18 00 FF 00")
    assert "01130" in s.read_dtcs("vag", "03")

    packed = False
    requests.clear()
    assert "16555 (= P0171)" in s.read_dtcs("vag", "engine")
    assert requests == [tp20.READ_POWERTRAIN_DTCS, tp20.READ_DTCS]
    requests.clear()
    assert "16555 (= P0171)" in s.read_dtcs("vag", "engine")
    assert requests == [tp20.READ_DTCS]

    packed = True
    s.read_dtcs("vag", "engine")
    assert s.session.tp20_powertrain_dtcs == {1}
    s.session.detach()
    assert not s.session.tp20_powertrain_dtcs


def test_read_dtcs_reports_truncated_tp20_reply(s, monkeypatch):
    s.connect("sim", "vw-old", auto_check="no")
    transport = s.session.transport
    request = transport.request

    def incomplete(tx, rx, payload, timeout):
        if tx == 1 and payload == tp20.READ_DTCS:
            return bytes.fromhex("58 01 10 63")
        return request(tx, rx, payload, timeout)

    monkeypatch.setattr(transport, "request", incomplete)
    assert "неполный ответ TP2.0" in s.read_dtcs("vag", "engine")


def test_rounds_preserve_readings_if_channel_closes(s, monkeypatch):
    s.connect("sim", "vw-old")
    transport = s.session.transport
    request = transport.request
    remaining = iter((True, False))

    def unstable_request(tx, rx, payload, timeout):
        if not next(remaining):
            raise tp20.Tp20Error("блок закрыл канал TP2.0")
        return request(tx, rx, payload, timeout)

    with monkeypatch.context() as patch:
        patch.setattr(transport, "request", unstable_request)
        out = s.uds_read("vag", "01", "21 01 *2")
    assert "21 01=" in out and "полных кругов 1 из 2" in out


def test_server_old_vw(s):
    o = s.connect("sim", "vw-old")
    assert "TP2.0" in o
    scan = s.scan_modules("vag", "core")
    assert "ответили: 5" in scan
    assert "[01] " in scan and "03C906056DP" in scan and "MK60EC1" in scan
    d = s.read_dtcs("vag", "engine")
    assert "16555 (= P0171)" in d and "17978 (= P1570)" in d
    alld = s.read_dtcs("vag")
    assert "Ответили блоков: 5" in alld and "01130" in alld and "ошибок нет" in alld
    r = s.uds_read("vag", "01", "21 01")
    assert "61 01" in r and "блок выполнил" in r
    assert "1.4l R4 TSI" in s.uds_read("vag", "engine", "1A 9B")
    assert "не чтение" in s.uds_read("vag", "01", "14 FF 00")
    c = s.clear_dtcs("vag", "brakes", "проверка")
    assert "стёрты" in c and "ошибок нет" in c
    assert "OBD-II недоступен" in s.obd_scan()
    assert "TP2.0" in s.procedure_run("vag", "x", "проверка")
    assert "нет адреса VAG" in s.read_dtcs("vag", "123:456")


def test_connect_errors(s):
    assert "J2534" in s.connect("elm327", "COM9", protocol="tp20")
    assert "protocol" in s.connect("sim", protocol="kwp1281")


def test_groups(s):
    s.connect("sim", "vw-old")
    r = s.uds_read("vag", "01", "21 01")
    assert "группа 001: 800 об/мин | 90 °C | 3.906 % | 14 В" in r
    assert tp20.format_group(9, b"\x61\x09\x63\x01\x02").endswith("[63 01 02] сырое")


def test_live_record_old_vw(s):
    s.connect("sim", "vw-old")
    r = s.live_record(1, "1,2", "vag", "01", period=0.1)
    assert "Записано" in r and "гр001.1, об/мин: 800 / 800 / 800" in r
    path = r.split(": ", 1)[1].split("\n")[0]
    text = open(path, encoding="utf-8-sig").read()
    assert text.startswith("время, с;гр001.1, об/мин") and ";3,906;" in text


def test_channel_dead_without_idle_check():
    """Канал умер, а проверка простоя не сработала (часы Windows шагают по ~16 мс):
    запрос должен сам переоткрыть канал и пройти."""
    bus, t = make(idle_check=3600.0)
    t.request(0x01, 0, tp20.IDENT, 1.0)
    bus.channels.clear()
    bus.ecus[0x01].session = 0
    assert t.request(0x01, 0, tp20.IDENT, 1.0)[:2] == b"\x5A\x9B"


class FlakyBus(SimTp20Bus):
    """Как Audi A6 03.12.2026: блок бросает канал посреди обмена и молчит на открытие ещё несколько попыток."""
    drop_on = b"\x21"
    drops = 0
    silent = 0

    def tester_frame(self, can_id, data):
        if can_id == 0x200 and self.silent > 0:
            self.silent -= 1
            self.bus_log.append((can_id, bytes(data)))
            return
        super().tester_frame(can_id, data)

    def _reply(self, ch, resp):
        if self.drops > 0 and ch["ecu"].requests_seen[-1][:1] == self.drop_on:
            self.drops -= 1
            self.channels = {k: v for k, v in self.channels.items() if v is not ch}
            self._emit(ch["rx"], b"\xA8")
            return
        super()._reply(ch, resp)


@pytest.fixture
def quick(monkeypatch):
    waited = []
    monkeypatch.setattr(tp20, "REOPEN_PAUSES", (0.01, 0.02, 0.03))
    monkeypatch.setattr(tp20, "_pause", waited.append)
    return waited


def flaky():
    bus = FlakyBus(list(old_vw_bus().ecus.values()))
    return make(bus)


def test_reading_survives_channel_closed_by_ecu(quick):
    bus, t = flaky()
    t.request(0x01, 0, tp20.IDENT, 0.3)
    bus.drops, bus.silent = 1, 2
    assert t.request(0x01, 0, b"\x21\x01", 0.3)[:2] == b"\x61\x01"
    assert t.recovered == 1 and quick == [0.01, 0.02, 0.03]
    t.request(0x01, 0, b"\x21\x02", 0.3)
    assert len(quick) == 3                                   # дальше без задержек


def test_change_is_never_repeated_after_channel_loss(quick):
    bus, t = flaky()
    t.request(0x01, 0, tp20.IDENT, 0.3)
    bus.drops, bus.drop_on = 1, b"\x14"
    with pytest.raises(tp20.Tp20Error, match="закрыл канал"):
        t.request(0x01, 0, tp20.CLEAR_DTCS, 0.3)
    assert bus.ecus[0x01].requests_seen.count(tp20.CLEAR_DTCS) == 1 and quick == []


def test_absent_blocks_do_not_slow_the_scan(quick):
    bus, t = flaky()
    t.request(0x01, 0, tp20.IDENT, 0.3)
    for addr in (0x42, 0x44):
        with pytest.raises(tp20.Tp20Silent):
            t.request(addr, 0, tp20.IDENT, 0.2)
    assert quick == []
    bus.silent = 99                                          # выключили зажигание
    t.links[0x01].close()
    with pytest.raises(tp20.Tp20Silent):
        t.request(0x01, 0, b"\x21\x01", 0.2)
    assert len(quick) == 3
    with pytest.raises(tp20.Tp20Silent):
        t.request(0x01, 0, b"\x21\x01", 0.2)
    assert len(quick) == 3                                   # второй раз полный круг не ждём


def test_first_request_waits_for_channel_left_by_previous_session(quick):
    bus, t = flaky()
    bus.silent = 1
    assert t.request(0x01, 0, tp20.IDENT, 0.3)[:2] == b"\x5A\x9B" and quick == [0.02]


def test_channel_test_from_ecu_is_answered():
    bus, t = make()
    t.request(0x01, 0, tp20.IDENT, 1.0)
    link = t.links[0x01]
    bus._emit(link.rx, b"\xA3")
    assert t.request(0x01, 0, b"\x21\x01", 1.0)[:2] == b"\x61\x01"
    assert (link.tx, tp20.CHANNEL_REPLY) in bus.bus_log


def test_silent_vag_on_can_points_to_tp20(s):
    s.connect("sim", "vw")
    assert "TP2.0" not in s.read_dtcs("vag", "all")          # современный VW отвечает как надо
    car = s.session.transport.car
    car.ecus[:] = car.ecus[:1]
    text = s.read_dtcs("vag", "all")
    assert "Ответили блоков: 1," in text and "protocol='tp20'" in text
