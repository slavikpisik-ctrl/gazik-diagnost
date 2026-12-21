from bridge import server as srv
from bridge.session import Session


RUSSIAN_REPORT = """ВАСЯ Диагност
VIN: WAUZZZ4F48N000001
Адрес 01: Двигатель
Номер детали контроллера: 4F9 910 401 B HW: 4F0 907 401 C
Компонент и/или версия: 3.0L V6TDI 0030
004195 - Регулирование давления топлива
  P1063 - 001 - Давление ниже заданного
  Момент неисправности:
    Обороты: 1827 об/мин
    Давление: 720 бар
Адрес 02: Коробка передач
Коды неисправностей не найдены.
"""


def test_vasya_reads_saved_report_without_adapter(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(tmp_path))
    folder = tmp_path / "logs" / "vasya"
    folder.mkdir(parents=True)
    name = "Scan-WAUZZZ4F48N000001.txt"
    (folder / name).write_bytes(RUSSIAN_REPORT.encode("cp1251"))
    text = srv.vasya_report(name=name)
    assert "блоков 2, записей ошибок 1" in text
    assert "4F9 910 401 B" in text and "P1063" in text
    assert "Стоп-кадр · Обороты: 1827 об/мин · Давление: 720 бар" in text
    assert "[02] Коробка передач\n  Ошибок нет по отчёту." in text
    assert "WAUZZZ4F48N000001" not in text
    assert "ОШИБКА" in srv.vasya_report(name="../secret.txt")


def test_vasya_reads_latest_file_and_filters_by_address(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "session", Session(tmp_path))
    folder = tmp_path / "logs" / "vasya"
    folder.mkdir(parents=True)
    (folder / "scan.txt").write_text(RUSSIAN_REPORT, encoding="utf-16")
    (folder / "other.txt").write_text("Обычный текст", encoding="utf-8")
    text = srv.vasya_report(module="01")
    assert "P1063" in text and "[02]" not in text
    assert "нет блока 09" in srv.vasya_report(module="09")


def test_vasya_reads_vcds_text_from_chat():
    text = srv.vasya_report(report_text="""Address 01: Engine (J623)
Part No SW: 03L 906 018
HW: 03L 907 309 N
Component: R4 2.0l TDI 1294
Revision: H04
Dataset Number: 04L906018A 0001
ASAM Dataset: EV_ECM20TDI A01010
ROD: EV_ECM20TDI.rod
P0087 - 00 - Fuel Rail/System Pressure Too Low
Freeze Frame:
  Voltage: 13.2 V
  Absolute Pres.: 2400.0 mbar
  IDE00188 Fuel high pressure: actual value: 720.0 bar
  Kraftstoffhochdruck Sollwert: 980,0 bar
P0191 - 00 - Fuel Rail Pressure Sensor
""")
    assert "записей ошибок 2" in text
    assert "P0087" in text and "P0191" in text and "Voltage: 13.2 V" in text
    assert "Absolute Pres.: 2400.0 mbar" in text and "actual value: 720.0 bar" in text
    assert "Kraftstoffhochdruck Sollwert: 980,0 bar" in text
    assert "HW: 03L 907 309 N" in text and "ASAM Dataset: EV_ECM20TDI A01010" in text
    assert "ROD: EV_ECM20TDI.rod" in text
    assert "Revision: H04" in text and "Dataset Number: 04L906018A 0001" in text
