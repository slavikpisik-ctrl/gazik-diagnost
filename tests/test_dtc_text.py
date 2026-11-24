"""Расшифровка общих кодов ошибок."""
from bridge import dtc_text as d
from bridge.uds import Dtc


def test_table_and_series():
    assert d.describe("P0171") == "смесь слишком бедная, банк 1"
    assert d.describe("p0304") == "пропуски воспламенения в цилиндре 4"
    assert d.describe("P0310") == "пропуски воспламенения в цилиндре 10"
    assert d.describe("P0130").startswith("датчик кислорода Б1Д1 - цепь")
    assert d.describe("P0141") == "датчик кислорода Б1Д2 - цепь подогрева"
    assert d.describe("P0167") == "датчик кислорода Б2Д3 - цепь подогрева"
    assert d.describe("P0263") == "форсунка цилиндра 1 - неравномерность подачи"
    assert d.describe("P0296") == "форсунка цилиндра 12 - неравномерность подачи"
    assert d.describe("P0351") == "катушка зажигания цилиндра 1 - цепь"
    assert d.describe("P0755") == "электромагнит переключения B - неисправность"
    assert d.describe("P0736") == "неверное передаточное число: задняя передача"
    assert d.describe("U0100").startswith("нет связи с блоком двигателя")


def test_unknown_codes_are_not_invented():
    assert d.describe("P1570") == "код производителя: двигатель и КПП - смысл зависит от марки"
    assert d.describe("B1234").startswith("код производителя: кузов")
    assert d.describe("U0199") == "общий код SAE: сеть связи между блоками, потеря связи с блоком"
    assert d.describe("P0A1F").endswith("гибридный привод")
    assert not d.known("P1570") and d.known("P0420")
    assert d.with_text("P0420") == "P0420 - эффективность катализатора ниже порога, банк 1"
    assert d.describe("XYZ") == "не похоже на код OBD"


def test_uds_dtc_with_failure_type():
    text = Dtc(raw=bytes([0x03, 0x01, 0x00]), status=0x09).describe()
    assert text.startswith("P0301 00 - пропуски воспламенения в цилиндре 1 (")
    text = Dtc(raw=bytes([0x01, 0x18, 0x13]), status=0x08).describe()
    assert "P0118 13 - датчик температуры ОЖ - высокий сигнал (обрыв); обрыв" in text
