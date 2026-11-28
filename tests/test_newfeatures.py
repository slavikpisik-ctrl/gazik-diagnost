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


def test_system_from_text():
    from bridge import service_match as sm
    assert sm.system_from_text("не развести колодки") == "epb"
    assert sm.system_from_text("не идёт регенерация сажевика") == "dpf"
    assert sm.system_from_text("после чистки дросселя плавают обороты") == "throttle"
    assert sm.system_from_text("прописать коды форсунок") == "injector"
    assert sm.system_from_text("сбросить ТО после замены масла") == "service_reset"
    assert sm.system_from_text("dpf") == "dpf"
    assert sm.system_from_text("стук в подвеске") == ""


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
        out = srv.service_find("не развести колодки", module="7A0:7A8")
        assert "Понял как" in out and "(epb)" in out and "procedure_run(brand='vw'" in out
        out = srv.service_find(complaint="ручник не отпускает", module="7A0:7A8")
        assert "procedure_run(brand='vw'" in out
        assert "Не понял" in srv.service_find("стук в подвеске", module="7A0:7A8")
        assert "service_find('epb')" in srv.next_step("не развести колодки")
    finally:
        srv.session.detach()
