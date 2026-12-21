"""AGENTS.md - инструкция для любого ИИ (не только Claude): что это, как подключиться, как работать.

Список инструментов собирается из самого моста, поэтому не отстаёт от кода:
    python -m bridge.agents_doc        - переписать AGENTS.md в корне проекта
Тест проверяет, что AGENTS.md совпадает с тем, что выдаёт build().
"""
from __future__ import annotations

from pathlib import Path

from . import __version__
from .profiles import CAR_CHANGING, LITE, PROFILES, short

HEAD = """# Газик Диагност - инструкция для ИИ (любой модели)

**In English, briefly:** Gazik Diagnost is an MCP server (Model Context Protocol) that connects an AI
to a real car through an OBD diagnostic adapter (ELM327, J2534 such as Scanmatik) or a simulator.
Connect it as an MCP server (stdio command or local HTTP, see below), call the tool `guide` first,
then follow the work order. Talk to the human in Russian, briefly. Never invent command bytes;
anything that changes the car requires the human's explicit "да". Flashing and memory writes are
blocked inside the bridge.

Версия моста: {version}. Пользователь - диагност мультимарочного сервиса, пишет коротко, часто у машины.

## Команда
Над проектом работают два ИИ: Astra (ведущий разработчик) и Claude (рутина). Роли, правила и
переписка - `TEAM.md` и папка `team/`: каждый пишет только в свой файл, перед работой - `git pull`.

## Цель
Не список кодов, а план: самая вероятная причина неисправности и кратчайший путь до устранения -
что проверить первым, чем, что значит результат, что менять.

## Как подключить мост к своему ИИ
Мост - обычный MCP-сервер. Подходит любой ИИ-клиент с поддержкой MCP: LM Studio (локальные модели
на этом же ноутбуке), Claude Desktop / Claude Code, Cursor, Gemini CLI, Continue, Jan и другие.

**Вариант 1 - команда (stdio), так умеют почти все клиенты.** В настройки MCP клиента
(обычно файл mcp.json, раздел "mcpServers"):
```json
{{
  "mcpServers": {{
    "gazik": {{
      "command": "<папка Газик Диагноста>\\\\.venv\\\\Scripts\\\\python.exe",
      "args": ["-m", "bridge.server", "--profile", "lite"],
      "env": {{"PYTHONPATH": "<папка Газик Диагноста>", "PYTHONUTF8": "1"}}
    }}
  }}
}}
```
Обычно папка Газик Диагноста - `C:\\Users\\<имя>\\Documents\\gazik-diagnost`. Готовые файлы
с правильными путями кладёт установщик: `setup\\other_ai\\mcp_lite.json`, `mcp_read.json`, `mcp_full.json`.
Для LM Studio: `setup\\LMSTUDIO.bat` сам прописывает мост в LM Studio (профиль lite).

**Вариант 2 - адрес (HTTP), для клиентов, которые просят URL.** Запустить `setup\\GAZIK_HTTP.bat`
(окно держать открытым), адрес MCP: `http://127.0.0.1:8766/mcp`. Мост слушает только этот
компьютер - из интернета к машине не подключиться, и так и должно остаться.

**Профиль** (`--profile`) выбирает человек, не модель:
{profiles}

Адаптер за раз держит кто-то один: Claude, другой ИИ или окно «Газик Диагност» с кнопками. Перед
работой другим ИИ закрой окно и отключи адаптер в Claude (disconnect).

## Порядок работы
1. `guide` - эта инструкция. `status` - что подключено.
   Если мастер просит «разведи колодки» или «сведи», сразу вызови `next_step(symptoms='слова мастера')`.
   Для подбора записи подключайся через `connect(auto_check='no')`. Сверь направление и паспорт блока
   через `procedure_check`. На каждое движение получи отдельное «да», когда мастер убрал руки от механизма.
2. `adapters` - что есть на компьютере; `connect()` - мост сам выберет адаптер (J2534, потом ELM327).
   Старые машины: K-line - `connect(protocol='kline')`; VW/Skoda/Audi ~2004-2012 - `protocol='tp20'`.
   Без машины: `connect(adapter='sim', port='misfire')` - эмулятор с неисправностью.
3. `full_check(symptoms, brand)` - опознание, коды всех блоков, живые данные, разбор. Если не успел
   за ~45 с - доделывает фоном: ход и итог - `job_status(wait_seconds=45)`.
4. По жалобе - точечный тест (каждый выдаёт вывод и план):
   - троит, трясёт, P030x - `misfire_test` (прогретый: 15 с ХХ, потом ровно 2500);
   - смесь, коррекции, P0171/P0172, «не тянет» - `mixture_test` (ХХ, потом 2500);
   - не заводится, садится АКБ - `battery_test`;
   - перегрев, долго греется, термостат - `warmup_test` (фоном);
   - лямбды, катализатор, P0420 - `o2_test`;
   - плавающее в поездке - `live_record(seconds=600)` фоном, потом `job_status`.
   - параметры блоков, которых нет в общем OBD (пробег, шины, коробка...) - `signals_find` / `signals_read`;
   - всё остальное - `diagnose(symptoms)`.
   После каждого разбора и теста - `next_step()`: мост сам пересчитает причины и скажет следующий шаг и план рукам (минуты, подъёмник, итог).
5. Итог человеку: 1-3 строки - причина и план по шагам. Лист для клиента - `report`.
   Прошлый визит без адаптера: `snapshot_list(query)` → `snapshot_review(name, before)`.
   Для листа по этому замеру укажи `report(findings, snapshot=name)`.
   Для текстового отчёта ВАСИ Диагност или VCDS используй `vasya_report(module='01')`.
   Если отчёт лежит в нестандартной папке, передай текст или положи .txt в `logs/vasya`.
6. Вывод - в опыт: `case_note`. В конце - `disconnect`.
Перед тестом сначала скажи человеку, что делать у машины (держать 2500, завести и т.п.), потом вызывай.

## Правила: можно / нельзя
- Свободно: читать коды, живые данные, идентификацию, искать блоки, писать журнал и записи шины.
- Только после прямого «да» человека в чате: стереть ошибки (`clear_dtcs`), изменить настройку
  блока (`uds_change`), отправить свой кадр в шину (`can_send`), выполнить процедуру (`procedure_run`),
  откатить записанные параметры (`procedure_undo`). Новые значения (коды форсунок) - только со слов
  человека; прежние мост сам сохраняет перед записью.
  Спроси, дождись «да», сделай, скажи, что сделано. Разрешение не переносится на следующие действия.
- Нельзя (мост сам не пропустит): прошивка блоков, запись памяти, обход защитных шлюзов (VAG SFD,
  FCA SGW), подбор ключей доступа. Сервисные команды (тормоза, адаптации) не выдумывать: только
  повтор того, что записано с настоящего сканера (`capture_start` -> функция на сканере ->
  `capture_stop` -> `procedure_draft`).
- Байты команд никогда не придумывать. Не знаешь - скажи и предложи записать со сканера.
- Не делать вид, что проверил то, что не проверял. Предположение помечай «(?)».

## Базы сигналов и опыт машин
- `signals_find(make, model, year, query)` - что можно прочитать у этой модели по открытой базе
  OBDb (700+ профилей: пробег, давление шин, коробка, АКБ, климат...);
  `signals_read(...)` - прочитать и расшифровать. Для VIN сохраняются успешные чтения и явные отказы блока.
- `can_listen(brand=...)` - расшифровать кадры шины по базе opendbc.
- Мост помнит машины: `obd_scan` скажет «знакомая машина» и прошлые выводы. В конце работы
  запиши вывод: `case_note(text)` (что нашли, что помогло); общий для марки / мотора -
  `case_note(text, brand, about, general=True)`. `garage(brand, about)` - опыт прошлых машин.
- Общая база: если человек согласился (`share(consent='да')` - только с его слов), обезличенный опыт
  после каждого `disconnect` уходит в общую базу, и с обновлениями она приходит всем. `share()` -
  показать, что уходит (без полного VIN, телефонов и сырых записей).

## Учёба у сканера
Живые данные с названиями: `capture_start`, человек держит на своём сканере экран параметров и
меняет режим (ХХ - газ), `capture_stop`, `capture_learn(name, brand)`, потом
`learn_label(name, brand, request, title, shown)` по 2-3 числам с экрана сканера.
Сканера нет - автопоиск, только чтение: `param_scan(brand, module)` (перебор DID/LID, фоном), потом
`param_hunt(brand, module)`, пока мастер даёт ХХ - 2500 - ХХ: найденное по совпадению с OBD - в
словарь с «(?)», сверить и назвать `learn_label`.

## Инструменты ({count}; в профиле lite - {lite})
Опасные (меняют машину, есть только в профиле full): {danger}.
"""


def _profiles() -> str:
    return "\n".join(f"- `{k}` - {v}" for k, v in PROFILES.items())


def build() -> str:
    from .server import server
    tools = sorted(server._tool_manager.list_tools(), key=lambda t: t.name)
    names = {t.name for t in tools}
    text = HEAD.format(version=__version__, profiles=_profiles(), count=len(tools),
                       lite=len([n for n in LITE if n in names]),
                       danger=", ".join(f"`{n}`" for n in CAR_CHANGING if n in names))
    lines = [text]
    for t in tools:
        mark = " **[меняет машину]**" if t.name in CAR_CHANGING else (" [lite]" if t.name in LITE else "")
        lines.append(f"- `{t.name}`{mark} - {short(t.description)}")
    return "\n".join(lines) + "\n"


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    (root / "AGENTS.md").write_text(build(), encoding="utf-8")
    print("AGENTS.md готов")


if __name__ == "__main__":
    main()
