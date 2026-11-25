# Базы сигналов / Signal databases

Данные, которые Газик Диагност использует, чтобы читать и понимать параметры конкретных машин.
Код моста - отдельно; эти данные распространяются по своим лицензиям.

## obdb/ - OBDb (On-board diagnostics database)
- Источник: https://github.com/OBDb (по репозиторию на марку/модель), сайт https://obdb.community.
- Лицензия: Creative Commons Attribution-ShareAlike 4.0 (CC BY-SA 4.0), текст - `obdb/LICENSE`.
  Авторы - участники OBDb. Список репозиториев и коммитов - `obdb/SOURCES.tsv`.
- Изменения: из каждого репозитория взяты только `signalsets/v3/*.json`; удалены поля
  `description`, `suggestedMetric`, `dbgfilter`; JSON сжат; файлы одной модели собраны в один
  (`<Марка-Модель>.json`, ключ - имя исходного файла). Производная база - под той же CC BY-SA 4.0.
- Что внутри: запросы диагностики (UDS 22, KWP 21, OBD 01) по блокам и как из ответа достать
  параметр. Только чтение.

## opendbc/ - opendbc
- Источник: https://github.com/commaai/opendbc (папка `opendbc/dbc`), коммит - `opendbc/SOURCE.txt`.
- Лицензия: MIT, текст - `opendbc/LICENSE` (Copyright (c) Comma.ai, Inc.).
- Что внутри: DBC - что лежит в кадрах, которыми блоки обмениваются по шине CAN.

Папка `opendbc/legacy/` - из форка https://github.com/BYDcar/opendbc-byd (MIT, см. `opendbc/legacy/LICENSE`
и `SOURCE.txt`): DBC BYD Tang PHEV 2015 и старые собранные DBC opendbc (hyundai_kia_generic и др.).

Папка `opendbc/bmw_e8x/` - из форка https://github.com/dzid26/opendbc-BMW-E8x-E9x (MIT, см. `LICENSE`,
`SOURCE.txt`): BMW E8x/E9x.

## Обновить
`python setup/update_signals.py` - скачает свежие версии (нужны git и интернет). Новые модели
OBDb - имена репозиториев по строке в `obdb/WANTED.txt`.

---
Data used by Gazik Diagnost to read vehicle-specific parameters. OBDb data: CC BY-SA 4.0, by the OBDb
contributors, modified as described above (only signalsets kept, descriptions removed, minified). opendbc: MIT.
