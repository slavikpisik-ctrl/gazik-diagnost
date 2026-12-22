import re
import shutil
from pathlib import Path

from bridge import experience, obd2


def test_cleared_assess():
    assert obd2.cleared_assess(5, 1, 10, 3)[0] is True
    assert obd2.cleared_assess(5, 1, 10, 0)[0] is True          # 2+ признака и без мониторов
    assert obd2.cleared_assess(5, None, None, 0)[0] is False    # один признак, мониторы готовы
    assert obd2.cleared_assess(10000, 255, 65535, 0)[0] is False


def test_notes_for_codes(tmp_path):
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    experience.brand_note(tmp_path, "sim", "P0171 - трещина патрубка впуска на этом моторе", about="подсос")
    r = experience.notes_for_codes(tmp_path, "sim", ["P0171", "P0300"])
    assert r and "P0171" in r[0].get("codes", [])
    assert experience.notes_for_codes(tmp_path, "sim", ["P0420"]) == []


def _sess(tmp_path, fault):
    from bridge import server as srv
    from bridge.session import Session
    if not (tmp_path / "brands").exists():
        shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    srv.session = Session(tmp_path)
    srv.connect("sim", fault)
    return srv


def test_obd_scan_cleared_warning(tmp_path):
    srv = _sess(tmp_path, "cleared")
    try:
        assert "недавно стёрты" in srv.obd_scan()
    finally:
        srv.session.detach()


def test_obd_scan_no_false_warning(tmp_path):
    srv = _sess(tmp_path, "leak")
    try:
        assert "недавно стёрты" not in srv.obd_scan()
    finally:
        srv.session.detach()


def test_obd_scan_code_notes(tmp_path):
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    experience.brand_note(tmp_path, "sim", "P0171 тут обычно трещина патрубка впуска", about="подсос")
    srv = _sess(tmp_path, "leak")
    try:
        out = srv.obd_scan()
        assert "Выводы по этим кодам" in out and "патрубка впуска" in out
    finally:
        srv.session.detach()


def test_report_visit_summary(tmp_path):
    srv = _sess(tmp_path, "leak")
    try:
        srv.obd_scan()
        srv.diagnose("плавают обороты, бедная смесь", "idle")
        srv.next_step()
        srv.mixture_test()
        r = srv.report("Подсос во впуске.", customer="Иван")
        html = Path(r.split(": ", 1)[1].splitlines()[0]).read_text(encoding="utf-8")
        assert "Что сделали на диагностике" in html and "тест топливной смеси" in html
        assert "Что осталось проверить" in html
    finally:
        srv.session.detach()


def test_read_identity_requires_matching_did_and_service_refusal():
    from types import SimpleNamespace
    from unittest.mock import Mock

    from bridge import server as srv, service_match as sm
    from bridge.transports.base import NoResponse

    module = SimpleNamespace(tx=0x780, rx=0x788)
    for refusal in (bytes.fromhex("7F2211"), bytes.fromhex("7F227F")):
        transport = Mock()
        transport.request.return_value = refusal
        assert srv._read_identity(transport, module) == {}
        assert [c.args[2].hex() for c in transport.request.call_args_list] == ["22f187", "22f192"]

    for first in (NoResponse("timeout"), bytes.fromhex("7F2231"), bytes.fromhex("7F1911"),
                  bytes.fromhex("7F227F"), b"\x62\xf1\x95stale"):
        transport = Mock()
        transport.request.side_effect = [
            first, bytes.fromhex("7F2211"), *([bytes.fromhex("7F2231")] * 5),
            b"\x62\xf1\x95SW1", bytes.fromhex("7F2231"),
        ]
        assert srv._read_identity(transport, module) == {"supplier_sw_ver": "SW1"}
        assert transport.request.call_count == len(sm.IDENT_DIDS)


def test_service_match_fingerprint_and_score():
    from bridge import service_match as sm
    a = sm.fingerprint({"supplier_id": "Bosch", "supplier_hw": "0 265 956 123 AB", "system_name": "EPB"})
    b = sm.fingerprint({"supplier_hw": "0265956123", "oem_part": "4H0907801"})
    assert a["supplier"] == "Bosch" and a["supplier_hw"] == "0265956123"
    assert sm.score(a, b) >= 100 and sm.confidence(sm.score(a, b)) == "тот же блок"
    # другой поставщик и другое железо - мимо
    c = sm.fingerprint({"supplier_id": "Mando", "supplier_hw": "58910XYZ"})
    assert sm.score(a, c) == 0


def test_epb_passport_keeps_oem_revision_and_legacy_number():
    from bridge import service_match as sm
    raw = {"oem_part": "PART 10", "oem_hw": "HW2", "oem_sw": "0009",
           "supplier_id": "Bosch", "supplier_hw": "1234567 AB"}
    fp = sm.fingerprint(raw)
    assert sm.passport_text(raw) == sm.passport_text(fp)
    assert "номер железа 1234567 AB" in sm.passport_text(fp) and "ПО OEM 0009" in sm.passport_text(fp)
    assert "основа номера железа 1234567" in sm.passport_text({"supplier_hw": "1234567"})
    assert "нет данных" in sm.passport_text({})
    assert sm._epb_difference(fp, {**fp, "oem_part": "part10", "oem_sw": "0010"}) == "отличается версия ПО OEM"
    assert sm._epb_difference(fp, {**fp, "oem_part": "XYZ", "oem_sw": "0010"}) == ""


def test_service_match_similar_hardware_is_never_runnable():
    from bridge import service_match as sm
    target = {"supplier": "Bosch", "supplier_hw": "0265956123", "supplier_sw": "SW123"}
    similar = {"supplier": "Bosch", "supplier_hw": "0265956999", "supplier_sw": "SW123"}
    score = sm.score(target, similar)
    assert sm.SHOW_MIN <= score < sm.RUN_MIN
    assert sm.confidence(score) == "то же семейство блоков"

    identical = {**target}
    assert sm.score(target, identical) >= sm.RUN_MIN


def test_service_find_similar_hardware_does_not_offer_run(tmp_path, monkeypatch):
    import json
    from bridge import server as srv
    from bridge.session import Session

    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    learned = tmp_path / "brands" / "vw" / "learned"
    learned.mkdir(parents=True, exist_ok=True)
    (learned / "epb_similar.json").write_text(json.dumps({
        "title": "Развести колодки", "module": "7A0:7A8", "kind": "epb", "status": "verified",
        "module_id": {"supplier": "Bosch", "supplier_hw": "0265956999", "supplier_sw": "SW123"},
        "steps": [{"send": "31 01 0F 01", "say": "развести"}]
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(srv, "session", Session(tmp_path))
    monkeypatch.setattr(srv, "_read_identity", lambda *_: {
        "supplier_id": "Bosch", "supplier_hw": "0265956123", "supplier_sw": "SW123"})
    try:
        srv.connect("sim", "leak")
        result = srv.service_find("epb", module="7A0:7A8", brand="sim")
        assert "СПРАВОЧНО, не запускать" in result
        assert "procedure_run(" not in result
    finally:
        srv.session.detach()


def test_service_find_cross_brand(tmp_path):
    import json as _j
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    vw = tmp_path / "brands" / "vw" / "learned"
    vw.mkdir(parents=True, exist_ok=True)
    (vw / "epb_service.json").write_text(_j.dumps({
        "title": "EPB: развести колодки (сервисный режим)", "module": "7A0:7A8", "kind": "epb",
        "status": "verified",
        "module_id": {"supplier": "Bosch", "supplier_hw": "0265956123", "name": "EPB"},
        "steps": [{"send": "31 01 0F 01", "say": "развести"}],
        "final": {"send": "31 01 0F 02", "say": "свести обратно"}}, ensure_ascii=False), encoding="utf-8")
    srv.session = Session(tmp_path)
    try:
        srv.connect("sim", "leak")
        out = srv.service_find("epb", module="7A0:7A8")
        assert "Bosch" in out and "тот же блок" in out
        assert "procedure_check(brand='vw'" in out and "подъёмник" in out
        # нет процедуры для дросселя с таким блоком
        assert "пока нет" in srv.service_find("throttle", module="7A0:7A8")
    finally:
        srv.session.detach()


def test_procedure_reident_and_list(tmp_path):
    import json as _j
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    learned = tmp_path / "brands" / "sim" / "learned"
    learned.mkdir(parents=True, exist_ok=True)
    (learned / "epb_old.json").write_text(_j.dumps({
        "title": "EPB сервисный режим", "module": "7A0:7A8", "kind": "epb", "status": "verified",
        "steps": [{"send": "31 01 0F 01", "say": "развести"}]}, ensure_ascii=False), encoding="utf-8")
    srv.session = Session(tmp_path)
    try:
        srv.connect("sim", "leak")
        before = srv.procedure_list("sim")
        assert "Без паспорта блока" in before and "epb_old" in before
        assert "Паспорт в записи — нет данных" in srv.procedure_check("sim", "epb_old")
        out = srv.procedure_reident("sim", "epb_old")
        assert "Bosch" in out and "0265956123" in out
        saved = _j.loads((learned / "epb_old.json").read_text(encoding="utf-8"))
        assert saved["module_id"]["supplier"] == "Bosch"
        assert "поставщик Bosch" in srv.procedure_check("sim", "epb_old")
        after = srv.procedure_list("sim")
        assert "блок Bosch" in after and "ищется по железу" in after
    finally:
        srv.session.detach()


def test_catalog_record_where_summary(tmp_path):
    from bridge import catalog, service_match as sm
    fp = sm.fingerprint({"supplier_id": "Bosch", "supplier_hw": "0265956123", "system_name": "EPB"})
    catalog.record(tmp_path, fp, "vw", "recorded", kind="epb")
    catalog.record(tmp_path, fp, "sim", "read", kind="epb")
    catalog.record(tmp_path, fp, "vw", "read")           # не понижает recorded
    w = catalog.where(tmp_path, fp, exclude="sim")
    assert w == [("vw", "есть запись функции")]
    rows = catalog.summary(tmp_path, "epb")
    assert rows and rows[0]["supplier"] == "Bosch" and len(rows[0]["brands"]) == 2
    assert catalog.summary(tmp_path, "dpf") == []


def test_catalog_filters_observed_abs_and_epb_references():
    from bridge import catalog

    home = Path(__file__).resolve().parent.parent
    epb = {row["hw"]: row for row in catalog.summary(home, "epb")}
    assert "VW Passat CC 35, Tiguan 5N, блок 53" in epb["3AA 907 801 H"]["brands"][0][1]
    assert "EV_Brake1ESCEPBTRW" in epb["5N0 614 109 CF"]["brands"][0][1]
    assert "3550100-CQ09" not in epb
    abs_rows = {row["hw"]: row for row in catalog.summary(home, "abs")}
    assert "CAN 500, 780 → 788" in abs_rows["3550100-CQ09"]["brands"][0][1]


def test_service_find_lists_other_makes(tmp_path):
    import json as _j
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    vw = tmp_path / "brands" / "vw" / "learned"
    vw.mkdir(parents=True, exist_ok=True)
    (vw / "epb_service.json").write_text(_j.dumps({
        "title": "EPB развести колодки", "module": "7A0:7A8", "kind": "epb", "status": "verified",
        "module_id": {"supplier": "Bosch", "supplier_hw": "0265956123", "name": "EPB"},
        "steps": [{"send": "31 01 0F 01", "say": "развести"}]}, ensure_ascii=False), encoding="utf-8")
    srv.session = Session(tmp_path)
    try:
        srv.connect("sim", "leak")
        srv.obd_scan()                              # читает VIN -> марка машины известна
        out = srv.service_find("epb", module="7A0:7A8")
        assert "встречается ещё на: vw" in out
        cat = srv.block_catalog("epb")
        assert "Bosch" in cat and "sim" in cat     # чтение записалось в каталог
    finally:
        srv.session.detach()


def test_guess_kind_from_complaint():
    from bridge import procedures as p
    assert p.guess_kind("развести колодки на хонгчи") == "epb"
    assert p.guess_kind("суппорт не отходит, нужен сервисный режим") == "epb"
    assert p.guess_kind("не идёт регенерация фап") == "dpf"
    assert p.guess_kind("обучить дроссельную заслонку") == "throttle"
    assert p.guess_kind("сбросить межсервисный интервал") == "service_reset"
    assert p.guess_kind("поменять свечи") == ""


def test_service_find_by_complaint(tmp_path):
    import json as _j
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    vw = tmp_path / "brands" / "vw" / "learned"
    vw.mkdir(parents=True, exist_ok=True)
    (vw / "epb_service.json").write_text(_j.dumps({
        "title": "EPB развести колодки", "module": "7A0:7A8", "kind": "epb", "status": "verified",
        "module_id": {"supplier": "Bosch", "supplier_hw": "0265956123", "name": "EPB"},
        "steps": [{"send": "31 01 0F 01", "say": "развести"}]}, ensure_ascii=False), encoding="utf-8")
    srv.session = Session(tmp_path)
    try:
        srv.connect("sim", "leak")
        out = srv.service_find("надо развести колодки, суппорт не отходит", module="7A0:7A8")
        assert out.startswith("Понял как: стояночный тормоз") and "(epb)" in out
        assert "procedure_check(brand='vw'" in out
        nope = srv.service_find("поменять свечи", module="7A0:7A8")
        assert nope.startswith("Не понял") and "epb" in nope
    finally:
        srv.session.detach()


def test_epb_direction_words():
    from bridge import service_match as sm
    assert sm.epb_direction("EPB развести колодки") == "open"
    assert sm.epb_direction("свести обратно, рабочий режим") == "close"
    assert sm.epb_direction("выйти из сервисного режима") == "close"
    assert sm.epb_direction("epb close") == "close"
    assert sm.epb_direction("Exit brake pad maintenance mode") == "close"
    assert sm.epb_direction("Enter brake pad maintenance mode") == "open"
    assert sm.epb_direction("Enter service mode, then exit service mode") == "both"
    assert sm.epb_direction("развести и потом свести") == "both"
    assert sm.epb_direction("чтение ошибок") == ""


def _epb(path, name, title, hw, supplier="Bosch"):
    import json as _j
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.json").write_text(_j.dumps({
        "title": title, "module": "7A0:7A8", "kind": "epb", "status": "verified",
        "module_id": {"supplier": supplier, "supplier_hw": hw, "name": "EPB"},
        "steps": [{"send": "31 01 0F 01", "say": title}]}, ensure_ascii=False), encoding="utf-8")


def test_record_summary_tracks_replacement_and_removal(tmp_path):
    import json
    import os
    from bridge import service_match as sm
    folder = tmp_path / "brands" / "sim" / "learned"
    _epb(folder, "saved", "EPB close", "0265956123")
    record = folder / "saved.json"
    assert sm._procedures(tmp_path)[0]["title"] == "EPB close"
    stat = record.stat()
    replacement = folder / "saved.tmp"
    replacement.write_bytes(record.read_bytes().replace(b"close", b"opens"))
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    replacement.replace(record)
    assert sm._procedures(tmp_path)[0]["title"] == "EPB opens"
    data = json.loads(record.read_text(encoding="utf-8"))
    data["blocked"] = True
    record.write_text(json.dumps(data), encoding="utf-8")
    assert sm._procedures(tmp_path) == []
    record.unlink()
    assert sm._procedures(tmp_path) == []


def test_service_find_epb_pair_and_safety(tmp_path):
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    b = tmp_path / "brands"
    _epb(b / "vw" / "learned", "epb_open", "EPB развести колодки", "0265956123")        # тот же блок
    _epb(b / "ford" / "learned", "epb_open", "EPB развести колодки", "0265956999")      # то же семейство
    _epb(b / "bmw" / "learned", "epb_open", "EPB развести колодки", "0204000111")       # только поставщик
    srv.session = Session(tmp_path)
    try:
        srv.connect("sim", "leak")
        srv.obd_scan()
        out = srv.service_find("epb", module="7A0:7A8")
        assert "Среди показанных записей найдено «развести»" in out
        assert "procedure_check(brand='vw'" in out and "[развести]" in out
        assert "procedure_run(brand='ford'" not in out and "СПРАВОЧНО" in out
        assert "bmw" not in out                                  # совпал только поставщик - не показываем
        _epb(b / "hyundai-kia" / "learned", "epb_close", "EPB свести (рабочий режим)", "0265956123")
        out2 = srv.service_find("epb", module="7A0:7A8")
        assert "отдельные записи обоих движений" in out2 and "[свести]" in out2
        import json
        close = b / "hyundai-kia" / "learned" / "epb_close.json"
        entry = json.loads(close.read_text(encoding="utf-8"))
        entry["blocked"] = "неполная запись"
        close.write_text(json.dumps(entry), encoding="utf-8")
        _epb(b / "vw" / "learned", "combined", "EPB развести и свести", "0265956123")
        remaining = srv.service_find("epb", module="7A0:7A8")
        assert "отдельные записи обоих движений" not in remaining
        assert "epb_close" not in remaining and "procedure_run(" not in remaining
    finally:
        srv.session.detach()


def test_service_find_similar_only_not_runnable(tmp_path):
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    _epb(tmp_path / "brands" / "ford" / "learned", "epb_open", "EPB развести колодки", "0265956999")
    srv.session = Session(tmp_path)
    try:
        srv.connect("sim", "leak")
        out = srv.service_find("epb", module="7A0:7A8")
        assert "только для похожего" in out and "procedure_run(" not in out
        assert "тормоз - только тот же блок" in out
    finally:
        srv.session.detach()


def test_service_find_epb_checks_full_passport_and_reads_catalog_once(tmp_path, monkeypatch):
    import json

    from bridge import server as srv, service_match as sm
    from bridge.session import Session

    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    learned = tmp_path / "brands" / "vw" / "learned"
    _epb(learned, "epb_candidate", "Exit brake pad maintenance mode", "0265956123")
    file = learned / "epb_candidate.json"
    procedure = json.loads(file.read_text(encoding="utf-8"))
    ids = {"supplier_hw": "0 265 956 123 AB", "supplier_sw": "AB123", "supplier_sw_ver": "1.02"}
    procedure["module_id"] = sm.fingerprint(ids)
    file.write_text(json.dumps(procedure), encoding="utf-8")
    monkeypatch.setattr(srv, "session", Session(tmp_path))
    live = {**ids, "supplier_sw_ver": "1.03"}
    monkeypatch.setattr(srv, "_read_identity", lambda *_: live)
    load = sm._procedures
    loads = []

    def counted(home):
        loads.append(home)
        return load(home)

    monkeypatch.setattr(sm, "_procedures", counted)
    srv.connect("sim", "leak", auto_check="no")
    try:
        different_software = srv.service_find("свести колодки", module="7A0:7A8", brand="sim")
        assert "отличается версия ПО" in different_software and "procedure_check(" not in different_software
        assert len(loads) == 1
        live.update(supplier_hw="0265956123 AC", supplier_sw_ver="1.02")
        different_hardware = srv.service_find("свести колодки", module="7A0:7A8", brand="sim")
        assert "отличается номер железа" in different_hardware and "procedure_check(" not in different_hardware
        live.update(supplier_hw="0265956123AB")
        matching = srv.service_find("свести колодки", module="7A0:7A8", brand="sim")
        assert "procedure_check(brand='vw', name='epb_candidate')" in matching
    finally:
        srv.session.detach()


def test_vag_epb_search_finds_requested_direction_in_abs_and_reuses_vin(tmp_path, monkeypatch):
    from bridge import server as srv
    from bridge.session import Session

    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    learned = tmp_path / "brands" / "vag" / "learned"
    _epb(learned, "open_53", "EPB развести колодки", "111222333")
    _epb(learned, "close_03", "EPB свести колодки", "444555666")
    for n in range(6):
        _epb(learned, f"abs_open_{n}", "EPB развести колодки", "444555666")
    monkeypatch.setattr(srv, "session", Session(tmp_path))
    checked = []

    def identity(_, module):
        checked.append(module.addr)
        hw = "111222333" if module.addr == "53" else "444555666"
        return {"supplier_id": "Bosch", "supplier_hw": hw}

    monkeypatch.setattr(srv, "_read_identity", identity)
    srv.connect("sim", "vw", auto_check="no")
    try:
        opened = srv.service_find("развести колодки")
        assert "open_53" in opened and checked == ["53"]
        checked.clear()
        closed = srv.service_find("свести колодки")
        assert "close_03" in closed and "[03]" in closed and checked == ["53", "03"]
        journal = srv.session.journal_path.read_text(encoding="utf-8")
        assert journal.count('"req": "0902"') == 1
    finally:
        srv.session.detach()


def test_service_request_words():
    from bridge import server as srv
    assert srv.service_request("замена задних колодок, развести суппорта") == "epb"
    assert srv.service_request("подключись, разведи колодки") == "epb"
    assert srv.service_request("сведи") == "epb"
    assert srv.service_request("после замены масла сбросить ТО") == "service_reset"
    assert srv.service_request("обучить дроссель после чистки") == "throttle"
    for fault in ("скрип колодок при торможении", "пробуксовка сцепления", "грязный дроссель плавают обороты",
                  "горит лампа сажевого фильтра", "троит на холодную"):
        assert srv.service_request(fault) == "", fault


def test_next_step_service_complaint_goes_to_service_find(tmp_path):
    """1.38: жалоба про сервисную функцию - next_step сразу подбирает её по паспорту блока."""
    import json as _j
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    vw = tmp_path / "brands" / "vw" / "learned"
    vw.mkdir(parents=True, exist_ok=True)
    (vw / "epb_service.json").write_text(_j.dumps({
        "title": "EPB: развести колодки (сервисный режим)", "module": "7A0:7A8", "kind": "epb",
        "status": "verified",
        "module_id": {"supplier": "Bosch", "supplier_hw": "0265956123", "name": "EPB"},
        "steps": [{"send": "31 01 0F 01", "say": "развести"}],
        "final": {"send": "31 01 0F 02", "say": "свести обратно"}}, ensure_ascii=False), encoding="utf-8")
    srv.session = Session(tmp_path)
    try:
        assert "СЕРВИСНАЯ ФУНКЦИЯ" in srv.next_step("развести колодки")          # без адаптера - подсказка
        srv.connect("sim", "leak", auto_check="no")
        from unittest.mock import patch
        from bridge import service_match
        with patch.object(service_match, "_procedures", wraps=service_match._procedures) as lookup:
            out = srv.next_step("меняем задние колодки, развести суппорта")
        assert lookup.call_count == 1
        assert out.startswith("СЕРВИСНАЯ ФУНКЦИЯ") and "Bosch" in out and "procedure_run" in out, out
        journal_before = srv.session.journal_path.read_bytes()
        close = srv.next_step("сведи")
        assert "В базе нет записи EPB для этого движения" in close and "epb_close_" in close
        assert "epb_service" not in close and srv.session.journal_path.read_bytes() == journal_before
        _epb(vw, "epb_close", "EPB свести колодки", "0265956123")
        close = srv.next_step("сведи")
        assert "epb_close" in close and "epb_service" not in close
        plain = srv.next_step("скрип колодок при торможении")
        assert "СЕРВИСНАЯ ФУНКЦИЯ" not in plain
    finally:
        srv.session.detach()
