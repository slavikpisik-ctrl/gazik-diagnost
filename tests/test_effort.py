import json

from bridge import brain, effort


def test_estimate_words_and_levels():
    m, needs = effort.estimate(1, "Осмотр шлангов")
    assert m == 10 and needs == []
    m, needs = effort.estimate(2, "Давление топлива манометром")
    assert m == 45 and needs == ["манометр"]
    m, needs = effort.estimate(3, "Снять клапанную крышку, проверить метки ГРМ")
    assert "разборка" in needs and "разборка ГРМ" in needs and m >= 130


def test_override_from_brand(tmp_path):
    d = tmp_path / "brands" / "kia" / "learned"
    d.mkdir(parents=True)
    (d / "effort.json").write_text(json.dumps({"манометр": 25}), encoding="utf-8")
    assert effort.estimate(2, "Давление топлива манометром", tmp_path, "kia") == (25, [])
    assert effort.estimate(2, "Давление топлива манометром", tmp_path, "vw")[0] == 45


def test_plan_cheap_first_and_total():
    top = [("a", 9), ("b", 3)]
    checks = {"a": [(3, "Дымогенератор во впуск", "", ""), (1, "Осмотр шлангов", "", "")],
              "b": [(1, "Сделай mixture_test()", "", ""), (2, "Мультиметром питание", "", "")]}
    lines, total = effort.plan(top, checks, {"a": "Подсос (x)", "b": "Датчик"})
    assert "Осмотр шлангов" in lines[0] and "[Подсос]" in lines[0]
    assert not any("mixture_test" in l for l in lines)
    assert total == sum(int(l.split("~")[1].split(" ")[0]) for l in lines)


def test_render_adds_plan():
    st = brain.State()
    st.diagnosed = True
    st.causes = {"vacuum_leak": 5}
    out = brain.render(st, {"vacuum_leak": "Подсос"}, {}, True, None,
                       {"vacuum_leak": [(1, "Осмотр впуска", "", "")]})
    assert "ПЛАН РУКАМИ" in out and "~10 мин" in out and "Если пройти всё" in out
