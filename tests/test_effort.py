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
    assert effort.estimate(2, "Давление топлива манометром", tmp_path, "kia") == (25, ["манометр"])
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


def test_minutes_in():
    assert effort.minutes_in("нашли подсос за 25 мин") == 25
    assert effort.minutes_in("ушло за 1,5 ч") == 90
    assert effort.minutes_in("всё ок, 3 мин тишины") == 0


def test_match_prefers_precise():
    cands = ["Осмотр и прослушка впуска на ХХ: шланги вентиляции картера, патрубок после ДМРВ",
             "Дымогенератор во впуск"]
    assert effort.match("дымогенератором во впуск нашли треснувший патрубок", cands) == cands[1]
    assert effort.match("поменяли свечи", cands) == ""


def test_learn_average(tmp_path):
    assert effort.learn(tmp_path, "kia", "Дымогенератор во впуск", 30) == (0, 30)
    assert effort.learn(tmp_path, "kia", "Дымогенератор во впуск", 60) == (30, 40)
    m, needs, own = effort.estimate_full(3, "Дымогенератор во впуск", tmp_path, "kia")
    assert (m, own) == (40, True) and "дымогенератор" in needs


def test_case_note_learns_from_plan(tmp_path):
    import shutil
    from pathlib import Path
    from bridge import server as srv
    from bridge.session import Session
    shutil.copytree(Path(__file__).resolve().parent.parent / "brands", tmp_path / "brands")
    old = srv.session
    srv.session = Session(tmp_path)
    try:
        srv.connect("sim", "leak")
        srv.obd_scan()
        srv.diagnose("плавают обороты на холостом, бедная смесь", "idle")
        assert "ПЛАН РУКАМИ" in srv.next_step()
        out = srv.case_note("дымогенератором во впуск нашли трещину патрубка, за 25 мин")
        assert "Дымогенератор во впуск" in out and "~25 мин" in out
        assert "~25 мин (по опыту мастерской)" in srv.next_step()
    finally:
        srv.session.detach()
        srv.session = old
