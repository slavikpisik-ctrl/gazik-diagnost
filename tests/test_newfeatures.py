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


def test_service_match_fingerprint_and_score():
    from bridge import service_match as sm
    a = sm.fingerprint({"supplier_id": "Bosch", "supplier_hw": "0 265 956 123 AB", "system_name": "EPB"})
    b = sm.fingerprint({"supplier_hw": "0265956123", "oem_part": "4H0907801"})
    assert a["supplier"] == "Bosch" and a["supplier_hw"] == "0265956123"
    assert sm.score(a, b) >= 100 and sm.confidence(sm.score(a, b)) == "тот же блок"
    # другой поставщик и другое железо - мимо
    c = sm.fingerprint({"supplier_id": "Mando", "supplier_hw": "58910XYZ"})
    assert sm.score(a, c) == 0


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
        assert "procedure_run(brand='vw'" in out and "подъёмник" in out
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
        out = srv.procedure_reident("sim", "epb_old")
        assert "Bosch" in out and "0265956123" in out
        saved = _j.loads((learned / "epb_old.json").read_text(encoding="utf-8"))
        assert saved["module_id"]["supplier"] == "Bosch"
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
    assert sm.epb_direction("развести и потом свести") == "both"
    assert sm.epb_direction("чтение ошибок") == ""


def _epb(path, name, title, hw, supplier="Bosch"):
    import json as _j
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.json").write_text(_j.dumps({
        "title": title, "module": "7A0:7A8", "kind": "epb", "status": "verified",
        "module_id": {"supplier": supplier, "supplier_hw": hw, "name": "EPB"},
        "steps": [{"send": "31 01 0F 01", "say": title}]}, ensure_ascii=False), encoding="utf-8")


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
        assert "ВНИМАНИЕ: для этого блока записано только «развести»" in out
        assert "procedure_run(brand='vw'" in out and "[развести]" in out
        assert "procedure_run(brand='ford'" not in out and "СПРАВОЧНО" in out
        assert "bmw" not in out                                  # совпал только поставщик - не показываем
        _epb(b / "hyundai-kia" / "learned", "epb_close", "EPB свести (рабочий режим)", "0265956123")
        out2 = srv.service_find("epb", module="7A0:7A8")
        assert "Пара есть" in out2 and "ВНИМАНИЕ" not in out2 and "[свести]" in out2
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
        out = srv.next_step("меняем задние колодки, развести суппорта")
        assert out.startswith("СЕРВИСНАЯ ФУНКЦИЯ") and "Bosch" in out and "procedure_run" in out, out
        close = srv.next_step("сведи")
        assert "Однозначной записи" in close and "epb_service" not in close
        _epb(vw, "epb_close", "EPB свести колодки", "0265956123")
        close = srv.next_step("сведи")
        assert "epb_close" in close and "epb_service" not in close
        plain = srv.next_step("скрип колодок при торможении")
        assert "СЕРВИСНАЯ ФУНКЦИЯ" not in plain
    finally:
        srv.session.detach()
