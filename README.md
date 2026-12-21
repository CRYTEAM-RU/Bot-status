# Bot-status
Статус бот CRYTEAM

## 🐞 Логгер ошибок и готовые скрипты

Бот принимает ошибки из любого проекта, группирует одинаковые (счётчик вместо спама), оповещает клиентов услуги в Telegram и даёт кнопки **Решено / Заглушить / Подробнее / Стек файлом**.

- `POST /api/errors` — отправить ошибку (`X-API-Key`; поля `message`, `stack`, `level` = warning|error|fatal, `context`, `runtime`). Повторное оповещение об одной ошибке — раз в 5 мин (fatal — раз в минуту), лимит 60 запросов/мин на услугу, `warning` в Telegram не шлётся (только в лог).
- `GET /api/errors?status=open|resolved|muted|all` — список ошибок.
- `GET /api/snippets` и `GET /api/snippets/{lang}` — готовый скрипт с вставленным ключом (с заголовком `X-API-Key`).
- В боте: **Личный кабинет → 📦 Скрипты интеграции** — файл приходит с уже подставленным API-ключом и адресом API.

Языки: Python, Node.js, браузерный JS (сайты), PHP/WordPress, Go, Java (Minecraft-плагины), C#, Ruby, Lua (FiveM), Bash/cron, PowerShell.
Скрипты сами ловят необработанные исключения (`uncaughtException`, `excepthook`, `set_exception_handler`, `window.onerror` и т.д.).
Ошибки хранятся 30 дней после последнего повтора, не более 1000 групп на услугу.
