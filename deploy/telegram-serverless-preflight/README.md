# Проверка доступа к Telegram Serverless

Проверка перед переносом сверяет имя бота с привязкой CLI, право обрабатывать
личные сообщения каналу и чтение SQLite в Telegram Serverless. Она использует
только методы чтения Bot API и запрос `SELECT 1`.

Из этого каталога с доступом к Serverless выбранного бота:

```sh
npx --yes --package @tgcloud/cli@0.3.0 tgcloud login
npx --yes --package @tgcloud/cli@0.3.0 tgcloud run endpoints/preflight \
  '{ bot: "relocant_media_belgrade_bot", channel: "@eduvbelgrad" }' \
  --ctx '{ operator: "relocant-preflight" }'
npx --yes --package @tgcloud/cli@0.3.0 tgcloud webhook
```

Для тестового бота укажите его имя и канал. Служебный токен берут в BotFather
из Serverless → CLI Access. Для CI используйте `TGCLOUD_TOKEN`.

Этот каталог предназначен для `tgcloud run`. Он не содержит обработчиков
событий и не предназначен для публикации через `push` или `webhook sync`.
Перед переключением рабочего бота проверяются оба входа, открытые черновики,
старые кнопки редакции, непрерывность очереди и повторная доставка одного
события. Завершённый импорт подтверждается каноническим снимком редакции.

Локальные тесты запускаются через `npm test`.

[Документация Telegram Serverless](https://core.telegram.org/bots/serverless/)
