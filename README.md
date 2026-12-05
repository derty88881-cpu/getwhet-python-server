# GetWhet — Python + SQLite сервер (для bot-hosting.net, VPS и Termux)

Самодостаточный сервер на чистом Python 3 (`server.py` + точка входа `main.py` для `bot-hosting.net`), без установки тяжёлых библиотек.
При первом запуске сервер сам создаст базу SQLite `data/getwhet.db` и папку `uploads/` для фото и видео.

## Запуск на bot-hosting.net (4 шага)

1. Загрузите `server.py`, `main.py`, `requirements.txt` и `.env` (созданный из `.env.example`) в корень контейнера во вкладке **Файлы**.
2. В `.env` заполните `SMTP_*`, `ADMIN_EMAIL` и `PUBLIC_BASE_URL` (ваш адрес `https://....apps.bot-hosting.cloud`). Порт **`SERVER_PORT`** хостинга подхватывается автоматически — менять порт вручную не нужно.
3. Во вкладке **Консоль** нажмите **Start / Restart**. В логе появится строка:
   `[GetWhet Python API] Listening on http://0.0.0.0:<SERVER_PORT> (mail=...)`
4. Откройте в браузере `https://ваш-домен.apps.bot-hosting.cloud/health` — должен вернуться ответ `{"success": true, "data": {"status": "ok", ...}}`.

## Подключение мобильного приложения (AppMint / Android / iOS)

Внутри архива `getwhet-ios18-update.zip` откройте `server-config.js` и укажите ваш HTTPS-адрес:
```js
window.GETWHET_API_ORIGIN = "https://ваш-домен.apps.bot-hosting.cloud";
```
После этого импортируйте ZIP в AppMint / AndroidIDE.

## Отправка почты через SprintHost (если bot-hosting блокирует порты 587/465)
1. В папке `download-site/` лежат файлы `mail-relay.php` и `mail-relay.config.example.php`.
2. Загрузите `download-site/` (включая `mail-relay.php`) на ваш **SprintHost**. Скопируйте `mail-relay.config.example.php` в `mail-relay.config.php`, впишите туда ваши SMTP-данные Gmail и придумайте длинный секретный ключ (`secret`).
3. Ссылок на `mail-relay.php` на сайте нет, а при открытии в браузере он всегда возвращает `404`.
4. В `.env` на **bot-hosting.net** (или Termux) добавьте 2 строки и нажмите **Restart**:
   ```env
   MAIL_RELAY_URL=https://ваш-сайт-на-спринтхосте.ru/mail-relay.php
   MAIL_RELAY_SECRET=ТОТ_ЖЕ_СЕКРЕТНЫЙ_КЛЮЧ
   ```
   В консоли появится `mail=sprinthost_https`, и 6-значные коды будут уходить через ваш SprintHost по HTTPS 443!
