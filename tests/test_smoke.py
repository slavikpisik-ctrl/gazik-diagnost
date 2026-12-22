import json
import threading
import time

import pytest

from bridge import keepalive as ka
from bridge import procedures as procs
from bridge import server as srv
from bridge.brands import load_brand
from bridge.capture import decode_frames, render
from bridge.safety import Risk, classify
from bridge.session import Session
from bridge.transports.base import NoResponse, TransportError
from bridge.transports.elm327 import Elm327Transport
from bridge.transports.j2534 import J2534Transport
from bridge.transports.sim import EPB_STATE_DID, SimEcu, SimTransport, audi_car, demo_car
from tests.fakes import FakeElm, FakeJ2534Api


@pytest.fixture
def s(home, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(home))
    yield srv
    srv.session.detach()


def epb(s):
    return s.session.transport.car.ecu("parking_brake")


def test_sim_flow(s):
    assert "Подключено" in s.connect("sim")
    o = s.obd_scan()
    assert "XSIMCAR0000000001" in o and "P0171" in o and "P0301" in o
    assert "обороты: 800" in s.obd_live()
    assert "ответили: 5" in s.scan_modules("sim")
    d = s.read_dtcs("sim")
    assert "C0035 00" in d and "U0100 00" in d
    assert "не чтение" in s.uds_read("sim", "parking_brake", "31 01 0F 01")
    assert "запрещено" in s.uds_change("sim", "engine", "34 00", "x")
    assert "блок выполнил" in s.uds_change("sim", "parking_brake", "10 03", "сессия")
    assert "блок выполнил" in s.uds_change("sim", "parking_brake", "31 01 0F 01", "сервис")
    assert "62 0F 10 01" in s.uds_read("sim", "parking_brake", "22 0F 10")
    assert "0x33" in s.uds_change("sim", "parking_brake", "31 01 0F 03", "калибровка")
    assert "удерживаю сессию 0x03" in s.status()
    assert "стёрты" in s.clear_dtcs("sim", "engine", "проверка")
    assert "7E8" in s.clear_dtcs("sim", "obd", "проверка")
    assert "Запись пошла" in s.capture_start("t1", 5)
    assert "удерживаю" not in s.status()          # запись шины снимает удержание
    assert "procedure_draft" in s.capture_stop()
    r = s.capture_decode("t1", "sim", actions_only=True)
    assert "31 01 0F 02" in r and "10 03" in r     # тормоз был разведён - сканер свёл
    assert "=>" in s.journal_tail()


def test_audi_sim(s):
    s.connect("sim", "audi")
    o = s.obd_scan()
    assert "Audi" in o and "vag" in o
    m = s.scan_modules("vag", timeout=0.01)
    assert "ответили: 8" in m and "[53]" in m
    assert "процедур пока нет" in s.procedure_list("vag")


def _fast_keepalive(monkeypatch, s, s3=0.4):
    monkeypatch.setattr(ka, "PERIOD", 0.1)
    s.connect("sim")
    epb(s).s3 = s3


def test_session_expires_without_keepalive(s, monkeypatch):
    _fast_keepalive(monkeypatch, s)
    s.session.keepalive.detach()                  # как было в 0.1
    assert "блок выполнил" in s.uds_change("sim", "parking_brake", "10 03", "сессия")
    time.sleep(0.8)
    out = s.uds_change("sim", "parking_brake", "31 01 0F 01", "сервис")
    assert "0x7F" in out                          # блок уже вернулся в обычную сессию


def test_keepalive_holds_session(s, monkeypatch):
    _fast_keepalive(monkeypatch, s)
    assert "блок выполнил" in s.uds_change("sim", "parking_brake", "10 03", "сессия")
    time.sleep(1.2)                               # 3 тайм-аута блока подряд
    out = s.uds_change("sim", "parking_brake", "31 01 0F 01", "сервис")
    assert "блок выполнил" in out and epb(s).dids[EPB_STATE_DID] == b"\x01"
    assert "удерживаю сессию" in s.status()
    assert "блок выполнил" in s.uds_read("sim", "parking_brake", "10 01")
    assert "удерживаю" not in s.status()          # вернули в обычную - отпустили
    journal = s.journal_tail(200)
    assert "3E00" not in journal                  # напоминания не засоряют журнал


def test_learning_loop(s):
    """Сканер делает функцию -> черновик из записи -> мост повторяет сам."""
    s.connect("sim")
    s.capture_start("open1", 5)
    s.capture_stop()
    assert epb(s).dids[EPB_STATE_DID] == b"\x01"  # сканер развёл
    d = s.procedure_draft("open1", "sim", "epb_open", "Стояночный тормоз: развести поршни")
    assert "learned/epb_open.json" in d and "31 01 0F 01" in d and "пауза 3 с" in d
    s.capture_start("close1", 5)
    s.capture_stop()
    assert epb(s).dids[EPB_STATE_DID] == b"\x00"  # сканер свёл
    s.procedure_draft("close1", "sim", "epb_close", "Стояночный тормоз: свести поршни")
    lst = s.procedure_list("sim")
    assert "epb_open" in lst and "epb_close" in lst and "НЕЛЬЗЯ" not in lst
    assert "Проверка пройдена" in s.procedure_check("sim", "epb_open")

    raw = json.loads((s.session.home / "brands/sim/learned/epb_open.json").read_text("utf-8"))
    assert raw["status"] == "learned" and raw["module"] == "parking_brake"
    assert [st["send"] for st in raw["steps"]] == ["10 03", "31 01 0F 01", "22 0F 10"]   # + проверка результата
    assert raw["steps"][2]["check"] is True and raw["kind"] == "epb"
    assert raw["finally"][0]["send"] == "10 01"

    out = s.procedure_run("sim", "epb_open", "разведёт задние поршни")
    assert out.startswith("ГОТОВО") and "первый запуск" in out
    assert epb(s).dids[EPB_STATE_DID] == b"\x01" and epb(s).session == 0x01
    out = s.procedure_run("sim", "epb_close", "сведёт задние поршни")
    assert out.startswith("ГОТОВО") and epb(s).dids[EPB_STATE_DID] == b"\x00"
    assert "procedure_run" in s.journal_tail(200)
    assert "уже есть" in s.procedure_draft("open1", "sim", "epb_open", "повтор")


def test_procedure_stops_on_wrong_answer(s):
    s.connect("sim")
    folder = s.session.home / "brands/sim/learned"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "bad_expect.json").write_text(json.dumps({
        "title": "ждёт не тот ответ", "module": "parking_brake",
        "steps": [{"send": "10 03", "expect": "50 03"},
                  {"send": "31 01 0F 01", "expect": "71 01 0F 09"},
                  {"send": "31 01 0F 02"}],
        "finally": [{"send": "10 01"}]}), "utf-8")
    out = s.procedure_run("sim", "bad_expect", "проверка")
    assert out.startswith("НЕ ВЫШЛО") and "ОСТАНОВЛЕНО на шаге 2" in out
    assert "в конце 1" in out and epb(s).session == 0x01   # блок вернули в обычную сессию
    assert b"\x31\x01\x0F\x02" not in epb(s).requests_seen


def test_procedure_refusals(s):
    s.connect("sim")
    folder = s.session.home / "brands/sim/learned"
    folder.mkdir(parents=True, exist_ok=True)
    for name, steps in (("flash", ["10 03", "34 00 44 00 00 00 00 00 00 10 00"]),
                        ("seed", ["10 03", "27 01"])):
        (folder / f"{name}.json").write_text(json.dumps(
            {"title": name, "module": "parking_brake",
             "steps": [{"send": x} for x in steps]}), "utf-8")
    assert "НЕЛЬЗЯ" in s.procedure_check("sim", "flash")
    out = s.procedure_run("sim", "seed", "проверка")
    assert "не запущена" in out and "ключ" in out
    assert b"\x27\x01" not in epb(s).requests_seen
    (folder / "broken.json").write_text("{ не json", "utf-8")
    assert "ФАЙЛ С ОШИБКОЙ" in s.procedure_list("sim")


def slow_down(monkeypatch):
    """Эмулятор отвечает мгновенно; настоящий адаптер ждёт шину, и потоки
    успевают переключиться. Делаем эмулятор таким же медленным."""
    original = SimTransport.recv_frame

    def slow(self, timeout):
        time.sleep(0.002)
        return original(self, timeout)
    monkeypatch.setattr(SimTransport, "recv_frame", slow)


def test_parallel_calls_do_not_collide(s, monkeypatch):
    slow_down(monkeypatch)
    s.connect("sim")
    errors = []

    def worker():
        for _ in range(5):
            for out in (s.obd_live("0C,0D"), s.read_dtcs("sim", "brakes"),
                        s.uds_read("sim", "body", "22 F1 87")):
                if "ОШИБКА" in out or "НЕТ ОТВЕТА" in out:
                    errors.append(out)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors


def test_elm(home):
    t = Elm327Transport("COMX", serial_factory=lambda p, b: FakeElm(audi_car()))
    t.open()
    assert t.is_can and t.protocol_num == 6
    assert t.request(0x713, 0x77D, b"\x22\xF1\x87")[3:].startswith(b"SIM907379C")
    assert any(p[:2] == b"\x49\x02" for _, p in t.request_functional(0x7DF, b"\x09\x02"))
    with pytest.raises(NoResponse):
        t.request(0x7A0, 0x7A8, b"\x3E\x00", 0.05)
    with pytest.raises(TransportError):
        t.request(0x713, 0x77D, bytes(9))
    c = Elm327Transport("COMX", serial_factory=lambda p, b: FakeElm(audi_car(), fc_supported=False))
    c.open()
    with pytest.raises(TransportError):
        c.request(0x713, 0x77D, b"\x22\xF1\x87")
    k = Elm327Transport("COMX", serial_factory=lambda p, b: FakeElm(demo_car(), protocol=3))
    k.open()
    assert not k.is_can
    from bridge import obd2
    vin = obd2.decode_vin([p for _, p in k.request_functional(0x7DF, b"\x09\x02")], False)
    assert vin == "XSIMCAR0000000001"


def test_j2534():
    api = FakeJ2534Api(demo_car(), reject_can_id_both=True)
    api.capture_frames = [(1000, 0x7A0, b"\x02\x10\x03"), (2000, 0x7A8, b"\x02\x50\x03")]
    t = J2534Transport(api=api)
    t.open()
    assert t.request(0x7E0, 0x7E8, b"\x22\xF1\x90")[3:] == b"XSIMCAR0000000001"
    assert t.request(0x7C0, 0x7C8, b"\x2E\x0A\x10" + bytes(10))[:1] == b"\x7F"
    assert len(t.request_functional(0x7DF, b"\x01\x00", 0.05)) == 2
    assert t.voltage() == 12.35
    got, stop = [], threading.Event()
    th = threading.Thread(target=t.capture, args=(stop, lambda *a: got.append(a)))
    th.start()
    api.capture_done.wait(2)
    stop.set()
    th.join(2)
    assert [g[1] for g in got] == [0x7A0, 0x7A8]
    assert t.request(0x7E0, 0x7E8, b"\x3E\x00") == b"\x7E\x00"


TP20 = [(0x200, "01 C0 00 10 00 03 01"), (0x201, "00 D0 00 03 40 07 01"),
        (0x740, "A0 0F 8A FF 32 FF"), (0x300, "A1 0F 8A FF 4A FF"),
        (0x740, "10 00 02 10 89"), (0x300, "B1"), (0x300, "10 00 02 50 89"),
        (0x740, "B1"), (0x740, "11 00 02 21 01"), (0x300, "B2"),
        (0x300, "21 00 1A 61 01 01 00 00"), (0x300, "22 27 00 00 22 00 80 1A"),
        (0x300, "23 32 4B 25 02 7A 25 00"), (0x300, "14 00 25 00 00 25 00 00")]


def test_tp20_and_safety(home):
    d = decode_frames([(i * 0.01, c, bytes.fromhex(h)) for i, (c, h) in enumerate(TP20)])
    assert [e.request.hex() for e in d.exchanges] == ["1089", "2101"]
    assert d.exchanges[0].response.hex() == "5089" and len(d.exchanges[1].response) == 26
    assert "TP2.0" in render(d)
    table = load_brand("vag", home)
    draft = procs.draft_from_capture(d, table, None, "old_audi", "проба", "test")
    assert "TP2.0" in draft.blocked and procs.problems(draft, table)
    assert classify(b"\x22\xF1\x90")[0] == Risk.READ
    assert classify(b"\x2E\x00")[0] == Risk.CHANGE
    assert classify(b"\x36")[0] == Risk.BLOCKED and classify(b"\x10\x02")[0] == Risk.BLOCKED


def test_live_record_obd(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "leak")
    r = srv.live_record(1, "0C,06,05", period=0.1)
    assert "обороты, об/мин" in r and "краткосрочная коррекция, банк 1, %" in r
    path = r.split(": ", 1)[1].split("\n")[0]
    head = open(path, encoding="utf-8-sig").readline()
    assert head.startswith("время, с;обороты, об/мин;")
    assert "укажи what" in srv.live_record(1, "", "sim", "engine")
    srv.session.detach()


def test_renault_dictionary():
    from pathlib import Path
    from bridge import obd2
    from bridge.brands import load_brand
    t = load_brand("renault", Path(__file__).resolve().parent.parent)
    assert [m.key for m in t.modules if m.core] == ["engine", "gearbox", "uch", "cluster"]
    assert (t.find("26").tx, t.find("26").rx) == (0x745, 0x765)
    assert t.find("51").name == "Приборная панель"
    assert t.find("01").name == "Блок Renault, адрес 01"
    pairs = [(m.tx, m.rx) for m in t.modules]
    assert len(pairs) == len(set(pairs)) and len(pairs) > 80
    assert all(m.tx <= 0x7FF and m.rx <= 0x7FF for m in t.modules)
    assert obd2.brand_from_vin("UU1ABC12345678901") == ("Dacia", "renault")


def test_toyota_dictionary_and_kwp_ident(home, monkeypatch):
    from pathlib import Path
    from bridge import obd2
    from bridge import server as srv
    from bridge.brands import load_brand
    from bridge.session import Session
    t = load_brand("toyota", Path(__file__).resolve().parent.parent)
    assert t.ident == [b"\x1A\x88\x01"]
    assert (t.find("airbag").tx, t.find("airbag").rx) == (0x780, 0x788)
    assert obd2.brand_from_vin("JTHBA30G455012345") == ("Lexus", "toyota")
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "toyota")
    scan = srv.scan_modules("toyota", "core")
    assert "89661-SIM00" in scan                      # двигатель - по UDS
    assert "89170-SIM10" in scan and "88650-SIM20" in scan   # старые - по KWP 1A 88 01
    assert "ответили: 3" in scan
    srv.session.detach()


def test_find_modules_sim(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "lada")
    out = srv.find_modules("lada")
    assert "ответили: 3" in out
    assert "7E0 -> 7E8 (смещение +8): [engine] Двигатель - 21129-SIM0000" in out
    assert "7B1 -> 7B9 (смещение +8): нет в словаре - SIM-ABS-9.1" in out
    assert "70A -> 774 (смещение +6A): нет в словаре" in out
    assert '"tx": "0x70A", "rx": "0x774"' in out
    assert "ошибок: 1" in srv.read_dtcs("lada", "7B1:7B9")       # найденный блок сразу читается
    srv.session.detach()


def test_find_modules_elm():
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import lada_car
    from tests.fakes import FakeElm
    car = lada_car()
    fake = FakeElm(car)
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: fake)
    t.open()
    found = t.probe([0x7E0, 0x70A, 0x7B1, 0x7C0], 0.05)
    assert found == {0x7E0: [0x7E8], 0x70A: [0x774], 0x7B1: [0x7B9]}
    assert "ATCRA" in fake.commands and fake.cm is None          # маска сброшена
    assert t.request(0x7E0, 0x7E8, b"\x22\xF1\x87", 1.0)[:3] == b"\x62\xF1\x87"
    t.close()


def test_find_modules_j2534_and_tp20_raw():
    from bridge import tp20
    from bridge.transports.j2534 import J2534RawCan
    from bridge.transports.sim import lada_car, old_vw_bus
    t = J2534Transport(api=FakeJ2534Api(lada_car()))
    t.open()
    assert t.probe([0x7E0, 0x70A, 0x7C0], 0.05) == {0x7E0: [0x7E8], 0x70A: [0x774]}
    assert t.request(0x7E0, 0x7E8, b"\x22\xF1\x87")[:3] == b"\x62\xF1\x87"   # канал вернулся
    t.close()

    class BusAsCar:                                   # шина TP2.0 под видом машины для фейка
        def __init__(self, bus):
            self.bus = bus

        def tester_frame(self, can_id, data):
            self.bus.tester_frame(can_id, data)

        def pop_frame(self):
            return self.bus.out.popleft() if self.bus.out else None

    raw = J2534RawCan(J2534Transport(api=FakeJ2534Api(BusAsCar(old_vw_bus()))))
    old = tp20.Tp20Transport(raw)
    old.open()
    assert "03C906056DP" in tp20.decode_ident(old.request(0x01, 0, tp20.IDENT, 1.0))
    old.close()


def test_china_by_vin():
    from pathlib import Path
    from bridge import obd2
    from bridge.brands import load_brand
    assert obd2.brand_from_vin("LS5A3DKE0NA000001") == ("Changan", "changan")
    assert obd2.brand_from_vin("X9XFF4BAXJ0000001")[1] == "china"
    assert obd2.brand_from_vin("LFV2A21K0A0000001") == ("FAW-Volkswagen", "vag")
    t = load_brand("china", Path(__file__).resolve().parent.parent)
    assert [m.key for m in t.modules] == ["engine", "gearbox"]


def test_connect_auto(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports import elm327, j2534
    from bridge.transports.sim import kia_car
    from tests.fakes import FakeElm
    monkeypatch.setattr(srv, "session", Session(home))
    monkeypatch.setattr(j2534, "list_devices", lambda: [])
    monkeypatch.setattr(elm327, "list_serial_ports", lambda: [])
    assert "не подключено ни одного" in srv.connect()
    assert "не виден" in srv.status()
    ports = [{"port": "COM3", "description": "USB Serial (занят другой программой)"},
             {"port": "COM7", "description": "Стандартный последовательный порт по соединению Bluetooth"}]
    monkeypatch.setattr(elm327, "list_serial_ports", lambda: ports)

    def factory(port, baud):
        if port == "COM3":
            raise OSError("порт занят")
        return FakeElm(kia_car())
    monkeypatch.setattr(elm327, "_pyserial_factory", factory)
    out = srv.connect()
    assert out.startswith("Подключено: ELM327 на COM7")
    assert "P0171" in srv.obd_scan() or "Сохранённые" in srv.obd_scan()
    srv.session.detach()


def test_full_check(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports import elm327, j2534
    monkeypatch.setattr(srv, "session", Session(home))
    monkeypatch.setattr(j2534, "list_devices", lambda: [])
    monkeypatch.setattr(elm327, "list_serial_ports", lambda: [])
    assert "Адаптер не найден" in srv.full_check()            # без адаптера - честно, одной фразой
    srv.connect("sim", "kia")
    out = srv.full_check("троит на холодную")
    assert "== Машина и общий OBD ==" in out and "Z94SIMKIA00000001" in out
    assert "== Ошибки всех блоков (hyundai-kia) ==" in out and "Ответили блоков" in out
    assert "== Разбор ==" in out and "P0171" in out
    srv.session.detach()
    srv.connect("sim", "vw-old")
    old = srv.full_check()
    assert "TP2.0" in old and "16555 (= P0171)" in old
    srv.session.detach()


@pytest.mark.parametrize("late_gearbox", (False, True))
def test_full_check_connects_and_reuses_obd_results(s, monkeypatch, late_gearbox):
    transport = SimTransport(profile="kia")
    transport.open()
    monkeypatch.setattr(s, "_auto_transport", lambda *_: transport)
    if late_gearbox:
        transport.car.ecus.append(SimEcu("gearbox", 0x7E1, 0x7E9, obd=True,
                                        obd_pids={0: b"\x00" * 4}, obd_stored=[b"\x10\x63"]))
        request = transport.request_functional
        first_stored = True

        def late_reply(tx, payload, timeout):
            nonlocal first_stored
            replies = request(tx, payload, timeout)
            if first_stored and payload == b"\x03":
                first_stored = False
                return [(cid, data) for cid, data in replies if cid != 0x7E9]
            return replies

        monkeypatch.setattr(transport, "request_functional", late_reply)

    result = s.full_check("троит на холодную")

    assert "== Разбор ==" in result and "P0171" in result
    assert "троит на холодную" in result
    assert not s.session.job.stop_event.is_set()
    rows = [json.loads(line) for line in s.session.journal_path.read_text("utf-8").splitlines()]
    functional = [row["req"] for row in rows if row.get("kind") == "functional"]
    assert functional.count("0902") == functional.count("07") == 1
    assert functional.count("03") == (2 if late_gearbox else 1)
    if late_gearbox:
        assert "P1063" in result.split("== Разбор ==", 1)[1]


def test_kline_kwp_on_emulator(home, monkeypatch):
    """K-line: Лада «Январь» на KWP2000 через J2534, быстрая инициализация (эмулятор)."""
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports.j2534 import J2534KLine, kwp_frame, kwp_parse
    from bridge.transports.sim import SimKLineApi, lada_kline_bus
    assert kwp_frame(0x10, b"\x18\x02\xFF\x00") == bytes.fromhex("84 10 F1 18 02 FF 00")
    assert kwp_parse(bytes.fromhex("83 F1 10 C1 EF 8F 00")) == (0xF1, 0x10, b"\xC1\xEF\x8F")
    monkeypatch.setattr(srv, "session", Session(home))
    out = srv.connect("sim", "lada-kline", protocol="kline")
    assert "K-line 10400" in out and "быстрая инициализация" in out
    scan = srv.obd_scan()
    assert "XTA21124050000001" in scan and "P0171" in scan
    d = srv.read_dtcs("lada", "10:F1")
    assert "P0171 - смесь слишком бедная, банк 1 (статус 0xE0)" in d
    assert "21124-1411020-SIM" in srv.uds_read("lada", "10:F1", "1A 80")
    assert "Подсос" in srv.diagnose("плавают обороты", "idle")
    assert "адресом KWP" in srv.read_dtcs("lada")
    c = srv.clear_dtcs("lada", "10:F1", "проверка")
    assert "стёрты" in c and "ошибок нет" in c
    t = srv.session.transport
    assert isinstance(t, J2534KLine)
    t.last_io -= 10                                         # тишина > 5 с: блок забыл сессию
    assert "ошибок нет" in srv.read_dtcs("lada", "10:F1")    # мост сам разбудил его заново
    srv.session.detach()


def test_kline_iso9141_obd_only():
    from bridge.transports.j2534 import J2534KLine, J2534Transport
    from bridge.transports.sim import SimKLineApi, lada_kline_bus
    t = J2534KLine(J2534Transport(api=SimKLineApi(lada_kline_bus())), "iso9141")
    t.open()
    answers = t.request_functional(0x7DF, b"\x01\x0C", 0.3)
    assert answers and answers[0][1][:2] == b"\x41\x0C"
    try:
        t.request(0x10, 0, b"\x18\x02\xFF\x00", 0.5)
        assert False, "ISO 9141 не для блоков"
    except Exception as exc:
        assert "только для общего OBD" in str(exc)


def test_client_report(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "leak")
    srv.diagnose("плавают обороты", "idle")
    out = srv.report("Подсос воздуха во впуске. 1) Дымогенератор. 2) Заменить треснувший патрубок <ВКВ>.",
                     service="СТО Тест", customer="Иванов")
    assert out.startswith("Лист готов:")
    path = out.split(": ", 1)[1].split("\n")[0]
    page = open(path, encoding="utf-8").read()
    assert "XSIMCAR0000000001" in page and "P0171 - смесь слишком бедная, банк 1" in page
    assert "СТО Тест" in page and "Иванов" in page and "&lt;ВКВ&gt;" in page
    srv.session.detach()


def test_more_brands():
    from pathlib import Path
    from bridge import obd2
    from bridge.brands import available_brands, load_brand
    root = Path(__file__).resolve().parent.parent
    for brand in ("ford", "mazda", "nissan", "psa"):
        assert brand in available_brands(root)
        t = load_brand(brand, root)
        pairs = [(m.tx, m.rx) for m in t.modules]
        assert len(pairs) == len(set(pairs)) and t.find("engine")
    assert (load_brand("ford", root).find("abs").tx, load_brand("ford", root).find("abs").rx) == (0x760, 0x768)
    assert (load_brand("psa", root).find("bsi").tx, load_brand("psa", root).find("bsi").rx) == (0x752, 0x652)
    assert load_brand("toyota", root).find("eps").tx == 0x7A1
    assert obd2.brand_from_vin("VF3LCYHZPHS000001") == ("Peugeot", "psa")
    assert obd2.brand_from_vin("1FMCU9GD0LUA00001")[1] == "ford"
    assert obd2.brand_from_vin("LS5A2DKE0RA000001") == ("Changan", "changan")
    ch = load_brand("changan", root)
    assert (ch.find("engine").tx, ch.find("b780").rx) == (0x7E0, 0x788) and len(ch.modules) == 26
    assert len({(m.tx, m.rx) for m in ch.modules}) == 26


def test_honda_29bit_over_j2534():
    from pathlib import Path
    from bridge import obd2
    from bridge.brands import load_brand
    from bridge.transports.sim import SimCar, SimEcu
    t = load_brand("honda", Path(__file__).resolve().parent.parent)
    eps = t.find("eps")
    assert (eps.tx, eps.rx) == (0x18DA30F1, 0x18DAF130)
    assert obd2.brand_from_vin("JHMFK7H50HX000001") == ("Honda", "honda")
    car = SimCar([SimEcu("eps", 0x18DA30F1, 0x18DAF130, dids={0xF187: b"39990-SIM-A010"})], brand="honda")
    j = J2534Transport(api=FakeJ2534Api(car))
    j.open()
    assert j.request(0x18DA30F1, 0x18DAF130, b"\x22\xF1\x87")[3:] == b"39990-SIM-A010"
    j.close()


def test_elm327_29bit_honda():
    """ELM327 сам переключается на 29-битный CAN для блока Honda и обратно для общего OBD."""
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import SimCar, SimEcu, _engine
    from tests.fakes import FakeElm
    car = SimCar([_engine("JHMSIMHONDA000001", b"37805-SIM", b"SIM K20"),
                  SimEcu("eps", 0x18DA30F1, 0x18DAF130, dids={0xF187: b"39990-SIM-A010-LONG-NAME"})],
                 brand="honda")
    fake = FakeElm(car)
    t = Elm327Transport("COM9", serial_factory=lambda p, b: fake)
    t.open()
    assert t.request(0x18DA30F1, 0x18DAF130, b"\x22\xF1\x87", 1.0)[3:] == b"39990-SIM-A010-LONG-NAME"
    assert t.protocol_num == 7 and "ATCP18" in fake.commands and "ATSHDA30F1" in fake.commands
    vin = t.request_functional(0x7DF, b"\x09\x02", 1.0)          # общий OBD - снова 11 бит
    assert t.protocol_num == 6 and vin
    t.close()


def _car_29bit():
    from bridge.transports.sim import SimCar, SimEcu, _engine
    return SimCar([_engine("1C4SIMJEEP0000001", b"68SIM-ENG", b"SIM 3.6"),
                   SimEcu("eps", 0x18DA30F1, 0x18DAF130, dids={0xF187: b"68SIM-EPS"}),
                   SimEcu("srs", 0x18DAC0F1, 0x18DAF1C0, dids={0xF187: b"68SIM-ORC"})], brand="chrysler")


def test_find_modules_29bit_elm_and_j2534():
    """Поиск блоков по 29-битным адресам 18DAxxF1: и через ELM327, и через J2534."""
    from bridge.transports.elm327 import Elm327Transport
    from tests.fakes import FakeElm
    wanted = [0x18DA00F1 | (ta << 8) for ta in (0x10, 0x30, 0x55, 0xC0)]
    fake = FakeElm(_car_29bit())
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: fake)
    t.open()
    found = t.probe(wanted, 0.05)
    assert found == {0x18DA30F1: [0x18DAF130], 0x18DAC0F1: [0x18DAF1C0]}
    assert t.request_functional(0x7DF, b"\x09\x02", 1.0) and t.protocol_num == 6   # снова 11 бит
    t.close()
    j = J2534Transport(api=FakeJ2534Api(_car_29bit()))
    j.open()
    assert j.probe(wanted, 0.05) == {0x18DA30F1: [0x18DAF130], 0x18DAC0F1: [0x18DAF1C0]}
    assert j.request(0x18DA30F1, 0x18DAF130, b"\x22\xF1\x87")[3:] == b"68SIM-EPS"
    j.close()


def test_find_modules_29bit_tool(home, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session
    from bridge.transports.sim import SimTransport
    monkeypatch.setattr(srv, "session", Session(home))
    srv.session.attach(SimTransport(_car_29bit()))
    out = srv.find_modules("", "28", "CF", bits=29)
    assert "ответили: 2" in out
    assert "18DA30F1 -> 18DAF130 (блок 30): нет в словаре - 68SIM-EPS" in out
    srv.session.detach()


def test_subaru_and_chrysler_tables():
    from pathlib import Path
    from bridge import obd2
    from bridge.brands import load_brand
    root = Path(__file__).resolve().parent.parent
    assert obd2.brand_from_vin("JF2SJAAC1EH000001")[1] == "subaru"
    assert obd2.brand_from_vin("1C4RJFAG5FC000001")[1] == "chrysler"
    jeep = load_brand("chrysler", root)
    abs_ = jeep.find("abs")
    assert (abs_.tx, abs_.rx) == (0x747, 0x4C7)                     # ответ ниже запроса на 0x280
    assert jeep.find("eps29").tx == 0x18DA30F1
    sub = load_brand("subaru", root)
    assert (sub.find("eps").tx, sub.find("eps").rx) == (0x746, 0x74E)


def test_gm_table_and_gmlan_replies():
    """GM: ответ блока = запрос + 0x400; «тестер на связи» отвечает одним байтом 7E;
    номер детали приходит числом в 4 байтах."""
    from pathlib import Path
    from bridge import obd2, server as srv
    from bridge.brands import Module, load_brand
    from bridge.transports.base import probe_reply
    root = Path(__file__).resolve().parent.parent
    assert obd2.brand_from_vin("XUFJA696JB3000001")[1] == "gm"
    assert obd2.brand_from_vin("X9L21230090000001")[1] == "lada"
    cam = load_brand("gm", root).find("camera")
    assert cam.rx - cam.tx == 0x400
    assert probe_reply(bytes([0x01, 0x7E, 0, 0, 0, 0, 0, 0]))
    assert not probe_reply(bytes([0x02, 0x7F, 0x3E]))

    class OneEcu:
        def request(self, tx, rx, data, timeout=1.0):
            return b"\x5A\x9C" + (12345678).to_bytes(4, "big")
    m = Module(key="bcm", name="Кузов", tx=0x241, rx=0x641)
    assert srv._ident_extra(OneEcu(), m, [b"\x1A\x9C"], 0.3) == "номер детали 12345678"


def test_bmw_extended_addressing_tools(home, monkeypatch):
    """BMW: блоки по расширенной адресации (6F1 + адрес первым байтом, ответ 6xx с F1),
    коды номером BMW, старый KWP-блок читается и стирается своим способом."""
    from bridge import server as srv
    from bridge.session import Session
    monkeypatch.setattr(srv, "session", Session(home))
    srv.connect("sim", "bmw")
    out = srv.read_dtcs("bmw", "all")
    assert "Двигатель (DME/DDE) (6F1->612, адрес 12)" in out
    assert "480A14 - код производителя" in out and "2A8200 - код производителя" in out
    assert "5020 - код производителя (статус 0x24)" in out and "(по KWP2000)" in out
    assert "P0480" not in out                                   # не переводим в P-коды
    found = srv.find_modules("bmw")
    assert "ответили: 4" in found and "адрес 60 (6F1 -> 660): [kombi]" in found
    assert "SIM-KOMBI-XXXXXXXXXXXXXX" in found                  # длинный ответ собран
    one = srv.uds_read("bmw", "dme", "22 F1 87")
    assert "SIM-DME-8.6" in one
    cleared = srv.clear_dtcs("bmw", "egs", "тест эмулятора")
    assert "ошибки стёрты" in cleared and "ошибок нет" in cleared
    srv.session.detach()


def test_bmw_over_elm327_and_j2534():
    from tests.fakes import FakeElm
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import bmw_car
    for make in ("elm", "j2534"):
        if make == "elm":
            t = Elm327Transport("COM9", serial_factory=lambda port, baud: FakeElm(bmw_car()))
        else:
            t = J2534Transport(api=FakeJ2534Api(bmw_car()))
        t.open()
        assert t.probe_ext(0x6F1, list(range(0x00, 0x80)), 0.01) == {
            0x12: [0x612], 0x18: [0x618], 0x29: [0x629], 0x60: [0x660]}
        t.ext_addr.update({(0x6F1, 0x612): 0x12, (0x6F1, 0x660): 0x60})
        assert t.request(0x6F1, 0x660, b"\x22\xF1\x87")[3:] == b"SIM-KOMBI-" + b"X" * 14
        assert t.request(0x6F1, 0x612, b"\x19\x02\x0D")[:3] == b"\x59\x02\xFF"
        assert t.request_functional(0x7DF, b"\x09\x02", 1.0)[0][1][3:] == b"WBASIMBMW00000001"
        t.close()


def test_bmw_elm_clone_without_cea():
    import pytest
    from tests.fakes import FakeElm
    from bridge.transports.base import TransportError
    from bridge.transports.elm327 import Elm327Transport
    from bridge.transports.sim import bmw_car
    t = Elm327Transport("COM9", serial_factory=lambda port, baud: FakeElm(bmw_car(), supports_cea=False))
    t.open()
    t.ext_addr[(0x6F1, 0x612)] = 0x12
    with pytest.raises(TransportError, match="ATCEA"):
        t.request(0x6F1, 0x612, b"\x22\xF1\x87")
    assert t.request_functional(0x7DF, b"\x09\x02", 1.0)                        # OBD работает


def test_bmw_capture_draft_and_run(s):
    """Запись шины BMW: обмен по расширенной адресации разбирается, черновик собирается
    только для DME (сессия в DSC в него не попадает), мост повторяет процедуру сам."""
    from bridge.transports.sim import BMW_ADAPT_DID
    s.connect("sim", "bmw")
    s.capture_start("bmw1", 5)
    s.capture_stop()
    dme = s.session.transport.car.ecu("dme")
    assert dme.dids[BMW_ADAPT_DID] == b"\x00"                     # сканер сбросил
    r = s.capture_decode("bmw1", "bmw")
    assert "Найден обмен BMW" in r and "6F1[12]->612" in r and "SIM-KOMBI" not in r.split("Найден")[0]
    assert "Двигатель (DME/DDE)" in r and "31 01 0F 20" in r
    d = s.procedure_draft("bmw1", "bmw", "dme_adapt_reset", "DME: сброс адаптаций")
    assert "31 01 0F 20" in d
    raw = json.loads((s.session.home / "brands/bmw/learned/dme_adapt_reset.json").read_text("utf-8"))
    chk = f"22 {BMW_ADAPT_DID >> 8:02X} {BMW_ADAPT_DID & 0xFF:02X}"        # проверка результата
    assert raw["module"] == "dme" and [st["send"] for st in raw["steps"]] == ["10 03", "31 01 0F 20", chk]
    assert raw["kind"] == "adapt_reset"
    dme.dids[BMW_ADAPT_DID] = b"\x01"
    out = s.procedure_run("bmw", "dme_adapt_reset", "сбросит адаптации DME")
    assert out.startswith("ГОТОВО") and dme.dids[BMW_ADAPT_DID] == b"\x00"
    assert dme.session == 0x01                                     # вернули в обычную сессию


def test_find_modules_low_range_guard(s):
    """Адреса ниже 600 без явного разрешения не опрашиваем: там рабочие сообщения блоков."""
    from bridge import obd2
    s.connect("sim")
    assert "low_ok=True" in s.find_modules("gm", "240", "25F")
    assert "Опрошено адресов: 32" in s.find_modules("gm", "240", "25F", low_ok=True)
    assert obd2.brand_from_vin("WDF4476031000001X")[1] == "mercedes"
    assert "Ответили блоков: 0" in s.read_dtcs("mercedes", "all")   # пустой словарь не ломает


def test_uds_read_waits_for_requested_identifier(s, monkeypatch):
    s.connect("sim")
    engine = s.session.transport.car.ecu("engine")
    handle = engine.handle

    def delayed_reply(req, functional):
        replies = handle(req, functional)
        if req == bytes.fromhex("22 F1 89"):
            return [bytes.fromhex("62 F1 88") + b"OLD"] + replies
        return replies

    monkeypatch.setattr(engine, "handle", delayed_reply)
    out = s.uds_read("sim", "engine", "22 F1 89")
    assert "62 F1 89" in out and "0042" in out and "OLD" not in out, out


def test_uds_response_matches_single_did_and_negative_service():
    from bridge.uds import is_response_to, parse_response

    request = bytes.fromhex("22 F1 89")
    for raw in ("62 F1 88 01", "62 F1", "7F 21 31", "7F 22"):
        response = bytes.fromhex(raw)
        assert not is_response_to(request, response)
        result = parse_response(request, response)
        assert not result.ok and result.nrc is None
        assert "не соответствует запросу" in result.describe()
    refusal = bytes.fromhex("7F 22 31")
    assert is_response_to(request, refusal)
    assert parse_response(request, refusal).nrc == 0x31
