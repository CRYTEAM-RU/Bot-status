# StatusPulse Bot & API

[English](#english) | [Русский](#русский)

---

## English

Lightweight, self-hosted Telegram notification service and REST API for tracking the operational status of client bots, websites, servers, and backend pipelines.

Built on **aiogram 3**, **aiohttp**, and **aiosqlite**. Runs as a single async process combining an interactive Telegram interface (client personal cabinet + admin panel) with an OpenAPI-documented HTTP endpoint for external monitoring tools, CI/CD hooks, or cron scripts.

### Features

- **Isolated Client Cabinets:** Clients only see and receive alerts for services explicitly assigned to their Telegram account.
- **Admin Control Panel:** Create services via a 3-step inline wizard, bind/unbind clients by numeric `chat_id` or `@username`, broadcast status updates, and rotate per-service API keys directly inside Telegram.
- **Dual-Tier API Authentication:**
  - `API_SECRET_KEY` (Master Key): Full administrative access to all services, key rotation, and client bindings.
  - `svc_...` (Per-Service Key): Scoped write/read access restricted to a single service so external monitors cannot touch unrelated infrastructure.
- **Built-in OpenAPI 3.0.3 & Swagger UI:** Interactive API playground available out of the box at `/docs` and `/openapi.json`.
- **Zero-Config SQLite Storage:** Automatic schema initialization and safe column migrations on startup.

### Project Layout

```text
.
├── main.py           # Entrypoint: DB init, HTTP server startup, Telegram polling
├── config.py         # Environment loader, settings dataclass, OpenAPI 3.0.3 spec
├── db.py             # Async SQLite layer, auto-migrations, key generation
├── keyboards.py      # Reply and inline keyboard builders
├── bot_handlers.py   # Client cabinet, admin panel, FSM wizards, broadcast logic
├── api_server.py     # aiohttp REST endpoints & Swagger UI host
├── requirements.txt  # Python dependencies
├── .env              # Local runtime configuration (not tracked in git)
└── .gitignore        # Git ignore rules
```

### Quick Start

1. **Clone & install dependencies**

   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. **Configure environment**

   Create a `.env` file in the project root:

   ```env
   BOT_TOKEN=123456789:AAYourTelegramBotToken
   API_SECRET_KEY=replace-with-strong-random-secret
   ADMIN_IDS=111111111,222222222
   API_HOST=0.0.0.0
   API_PORT=8080
   DB_PATH=services_status.db
   ```

3. **Run**

   ```bash
   python main.py
   ```

   Once running, open `http://localhost:8080/docs` in your browser to inspect and test the REST API.

### API Usage Examples

#### Push status update using a per-service key (`svc_...`)

```bash
curl -X POST http://localhost:8080/api/notify \
  -H "Content-Type: application/json" \
  -H "X-API-Key: svc_your_generated_service_key" \
  -d '{
    "status": "degraded",
    "message": "Upstream latency spike (~1.8s), investigating"
  }'
```

#### Create a new service via Master Key

```bash
curl -X POST http://localhost:8080/api/services \
  -H "Content-Type: application/json" \
  -H "X-API-Key: replace-with-strong-random-secret" \
  -d '{
    "service_id": "checkout_api",
    "name": "Checkout Backend",
    "status": "online"
  }'
```

#### Bind a client to a service

```bash
curl -X POST http://localhost:8080/api/clients/bind \
  -H "Content-Type: application/json" \
  -H "X-API-Key: replace-with-strong-random-secret" \
  -d '{
    "service_id": "checkout_api",
    "client": "@client_username"
  }'
```

### API Endpoints Overview

| Method | Endpoint | Auth Scope | Description |
| :--- | :--- | :--- | :--- |
| `GET` | `/docs` | Public | Interactive Swagger UI |
| `GET` | `/openapi.json` | Public | OpenAPI 3.0.3 schema |
| `GET` | `/api/health` | Public | Healthcheck & storage status |
| `GET` | `/api/services` | Master / Service | List services (`?include_keys=true` for master key) |
| `POST` | `/api/services` | Master | Create a service with auto-generated `svc_...` key |
| `GET` | `/api/services/{service_id}` | Master / Service | Get service state & bound `chat_id` list |
| `DELETE` | `/api/services/{service_id}` | Master | Delete service and client bindings |
| `POST` | `/api/services/{service_id}/rotate-key` | Master | Revoke old key and issue a new `svc_...` token |
| `POST` | `/api/notify` | Master / Service | Update status in SQLite and notify bound clients |
| `POST` | `/api/clients/bind` | Master | Assign service to client by `chat_id` or `@username` |
| `POST` | `/api/clients/unbind` | Master | Remove client access to a service |

---

## Русский

Сервис мониторинга и Telegram-оповещений клиентов о статусе их проектов (ботов, сайтов, серверов, API) с гибким REST API.

Написан на **aiogram 3**, **aiohttp** и **aiosqlite**. Работает в одном асинхронном процессе: объединяет кнопочный интерфейс в Telegram (личный кабинет клиента и панель администратора) и HTTP API со встроенной документацией OpenAPI/Swagger для интеграции с системами мониторинга, CI/CD или скриптами проверок.

### Основные возможности

- **Персональный кабинет клиента:** каждый пользователь видит статусы и получает уведомления только по тем услугам, которые привязаны к его аккаунту.
- **Админ-панель в Telegram:** пошаговое создание услуг через кнопки, привязка и отвязка клиентов по `chat_id` или `@username`, ручная рассылка статусов и управление ключами доступа.
- **Двухуровневая авторизация API:**
  - `API_SECRET_KEY` (мастер-ключ): полный доступ ко всем методам API, созданию услуг, перевыпуску ключей и привязке клиентов.
  - `svc_...` (ключ конкретной услуги): ограниченный доступ только к своей услуге — безопасно отдавать внешним сервисам и скриптам.
- **OpenAPI 3.0.3 и Swagger UI из коробки:** спецификация доступна по `/openapi.json`, интерактивная песочница — по `/docs`.
- **SQLite без ручной настройки:** база данных и индексы создаются автоматически при первом запуске, поддерживается миграция колонок.

### Структура проекта

```text
.
├── main.py           # Точка входа: инициализация БД, запуск API и polling бота
├── config.py         # Загрузка .env, настройки и OpenAPI 3.0.3 спецификация
├── db.py             # Асинхронный слой SQLite, миграции и генерация ключей
├── keyboards.py      # Reply- и Inline-клавиатуры для ЛК и админ-панели
├── bot_handlers.py   # Логика ЛК, админки, FSM-сценариев и рассылок
├── api_server.py     # REST API на aiohttp и страница Swagger UI
├── requirements.txt  # Зависимости Python
├── .env              # Локальные переменные окружения (не попадает в git)
└── .gitignore        # Правила игнорирования служебных файлов
```

### Быстрый старт

1. **Установка зависимостей**

   ```bash
   python -m venv .venv
   source .venv/bin/activate  # Для Windows: .venv\Scripts\activate
   pip install -r requirements.txt
   ```

2. **Настройка окружения**

   Создайте файл `.env` в корне проекта:

   ```env
   BOT_TOKEN=123456789:AAYourTelegramBotToken
   API_SECRET_KEY=replace-with-strong-random-secret
   ADMIN_IDS=111111111,222222222
   API_HOST=0.0.0.0
   API_PORT=8080
   DB_PATH=services_status.db
   ```

3. **Запуск**

   ```bash
   python main.py
   ```

   После старта интерактивная документация API будет доступна по адресу `http://localhost:8080/docs`.

### Примеры интеграции по API

#### Отправка статуса от имени конкретного сервиса (`svc_...`)

```bash
curl -X POST http://localhost:8080/api/notify \
  -H "Content-Type: application/json" \
  -H "X-API-Key: svc_your_generated_service_key" \
  -d '{
    "status": "degraded",
    "message": "Увеличилось время ответа API (~1.8 сек), разбираемся"
  }'
```

#### Создание услуги через мастер-ключ

```bash
curl -X POST http://localhost:8080/api/services \
  -H "Content-Type: application/json" \
  -H "X-API-Key: replace-with-strong-random-secret" \
  -d '{
    "service_id": "checkout_api",
    "name": "Бэкенд оформления заказов",
    "status": "online"
  }'
```

#### Привязка клиента к услуге по `@username` или `chat_id`

```bash
curl -X POST http://localhost:8080/api/clients/bind \
  -H "Content-Type: application/json" \
  -H "X-API-Key: replace-with-strong-random-secret" \
  -d '{
    "service_id": "checkout_api",
    "client": "@client_username"
  }'
```

### Таблица маршрутов API

| Метод | Путь | Доступ | Описание |
| :--- | :--- | :--- | :--- |
| `GET` | `/docs` | Открытый | Интерактивный Swagger UI |
| `GET` | `/openapi.json` | Открытый | Спецификация OpenAPI 3.0.3 |
| `GET` | `/api/health` | Открытый | Проверка работоспособности API и SQLite |
| `GET` | `/api/services` | Мастер / Услуга | Список услуг (`?include_keys=true` отдаёт ключи для мастер-ключа) |
| `POST` | `/api/services` | Мастер | Создание услуги с автогенерацией ключа `svc_...` |
| `GET` | `/api/services/{service_id}` | Мастер / Услуга | Статус услуги и список привязанных `chat_id` |
| `DELETE` | `/api/services/{service_id}` | Мастер | Удаление услуги и привязок клиентов |
| `POST` | `/api/services/{service_id}/rotate-key` | Мастер | Перевыпуск API-ключа услуги |
| `POST` | `/api/notify` | Мастер / Услуга | Обновление статуса в БД и рассылка привязанным клиентам |
| `POST` | `/api/clients/bind` | Мастер | Привязка клиента по `chat_id` или `@username` |
| `POST` | `/api/clients/unbind` | Мастер | Отвязка клиента от услуги |