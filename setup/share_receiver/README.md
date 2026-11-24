# Приёмник общей базы опыта

Куда Газик Диагност у всех, кто согласился делиться, отправляет обезличенный опыт
(bridge/share.py). Бесплатно на Cloudflare (Workers + R2), ~10 минут:

1. Аккаунт на cloudflare.com, установить Node.js, затем `npm i -g wrangler` и `wrangler login`.
2. В этой папке: `wrangler r2 bucket create gazik-share`
3. `wrangler secret put READ_TOKEN` - придумать длинный пароль (для скачивания пакетов).
4. `wrangler deploy` - покажет адрес вида `https://gazik-share.<имя>.workers.dev`.
5. Этот адрес - в `setup/share.json` ("url") и выпустить версию: у всех новых установок пакеты
   пойдут туда.

Собрать присланное в общую базу (выученные параметры, выводы по маркам, статистика, что блоки
поддерживают): `python setup/merge_shared.py --url <адрес> --token <READ_TOKEN>`
(или `python setup/merge_shared.py <папка с пакетами>`). Присланные процедуры не становятся
рабочими сами: они кладутся в brands/<марка>/learned/shared/ на проверку.
