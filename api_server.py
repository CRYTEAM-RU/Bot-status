import logging  # Логирование запросов и ошибок HTTP API
from typing import Any  # Типизация структур данных

from aiohttp import web  # Асинхронный HTTP-сервер
from aiogram import Bot  # Экземпляр Telegram-бота для рассылки уведомлений

from bot_handlers import broadcast_service_status  # Обновление статуса и рассылка клиентам
from config import OPENAPI_SPEC, Settings  # Конфигурация и схема OpenAPI
from db import SQLiteStorage  # Хранилище SQLite
from errors_api import register_error_routes  # Логгер ошибок и готовые скрипты
from errors_db import ErrorStorage  # Хранилище с логом ошибок
from panel import register_panel  # Веб-панель управления

logger = logging.getLogger("status_bot.api")

SWAGGER_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>API Documentation — Service Status Bot</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css" />
  <style>
    body { margin: 0; background: #fafafa; }
    .topbar { display: none; }
  </style>
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    window.ui = SwaggerUIBundle({
      url: "/openapi.json",
      dom_id: "#swagger-ui",
      deepLinking: true,
      persistAuthorization: true,
      tryItOutEnabled: true
    });
  </script>
</body>
</html>
"""

LLMS_TXT_TEMPLATE = """# Service Status & Telegram Notification API — AI Integration Spec

> Machine-readable integration guide for LLMs and code assistants (Cursor, Claude, ChatGPT, Windsurf).

## Base URL
{base_url}

## Authentication
Pass the service API key (`svc_...`) in the `X-API-Key` HTTP header (or as `api_key` in the JSON body).

## Primary Endpoint: Push Status Update
- **Method & Path**: `POST {base_url}/api/notify`
- **Headers**:
  - `Content-Type: application/json`
  - `X-API-Key: <SERVICE_API_KEY>`
- **Request JSON**:
  {{
    "status": "online",
    "message": "Service started and healthy",
    "notify": true
  }}
- **Recommended `status` values**: `online`, `degraded`, `maintenance`, `offline`
- **Response (`200 OK`)**:
  {{
    "ok": true,
    "service": {{"service_id": "site_a1b2c3", "status": "online", "message": "..."}},
    "recipients_total": 1,
    "sent_count": 1,
    "failed": []
  }}

## Ready-to-Use Code Snippets

### Python (non-blocking / fire-and-forget)
    import os
    import aiohttp

    STATUS_API_URL = os.getenv("STATUS_API_URL", "{base_url}/api/notify")
    SERVICE_API_KEY = os.getenv("SERVICE_API_KEY", "")

    async def report_status(status: str, message: str = "") -> None:
        if not SERVICE_API_KEY:
            return
        try:
            async with aiohttp.ClientSession() as session:
                await session.post(
                    STATUS_API_URL,
                    headers={{"X-API-Key": SERVICE_API_KEY}},
                    json={{"status": status, "message": message}},
                    timeout=aiohttp.ClientTimeout(total=5),
                )
        except Exception:
            pass

### Node.js / TypeScript (native fetch)
    export async function reportStatus(
      status: "online" | "degraded" | "maintenance" | "offline",
      message = ""
    ) {{
      const key = process.env.SERVICE_API_KEY;
      if (!key) return;
      await fetch(process.env.STATUS_API_URL || "{base_url}/api/notify", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json", "X-API-Key": key }},
        body: JSON.stringify({{ status, message }}),
      }}).catch(() => {{}});
    }}

## Discovery Endpoints
- `GET {base_url}/openapi.json` — Full OpenAPI 3.0.3 schema
- `GET {base_url}/api/integration-guide` — Personalized JSON integration guide for a specific `X-API-Key`
- `GET {base_url}/api/health` — Health check
"""


def _strip_secret_key(record: dict[str, Any]) -> dict[str, Any]:
    """Удаляет секретный api_key из публичного представления услуги."""
    return {k: v for k, v in record.items() if k != "api_key"}


def _json_error(error: str, detail: str, status: int) -> web.Response:
    """Формирует единый формат ошибки JSON."""
    return web.json_response({"ok": False, "error": error, "detail": detail}, status=status)


async def start_api_server(settings: Settings, storage: SQLiteStorage, bot: Bot) -> web.AppRunner:
    """Запускает HTTP API с OpenAPI-схемой, Swagger UI, /llms.txt и эндпоинтами управления."""

    def _extract_key(request: web.Request, payload: dict[str, Any] | None = None) -> str:
        header_key = request.headers.get("X-API-Key", "").strip()
        if header_key:
            return header_key
        if payload and payload.get("api_key"):
            return str(payload["api_key"]).strip()
        return ""

    async def _authorize(
        request: web.Request,
        payload: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        key = _extract_key(request, payload)
        if not key:
            return "none", None
        if key == settings.api_secret_key:
            return "master", None
        srv = await storage.get_service_by_api_key(key)
        if srv is not None:
            return "service", srv
        return "none", None

    def _resolve_base_url(request: web.Request) -> str:
        proto = request.headers.get("X-Forwarded-Proto", request.scheme)
        host = request.headers.get("X-Forwarded-Host", request.host)
        return f"{proto}://{host}"

    async def handle_openapi(request: web.Request) -> web.Response:
        return web.json_response(OPENAPI_SPEC)

    async def handle_docs(request: web.Request) -> web.Response:
        return web.Response(text=SWAGGER_HTML, content_type="text/html")

    async def handle_llms_txt(request: web.Request) -> web.Response:
        """Машиночитаемая документация для нейросетей и ИИ-агентов."""
        body = LLMS_TXT_TEMPLATE.format(base_url=_resolve_base_url(request))
        return web.Response(text=body, content_type="text/plain; charset=utf-8")

    async def handle_integration_guide(request: web.Request) -> web.Response:
        """Возвращает персонализированную инструкцию и готовый curl/JSON под переданный X-API-Key."""
        role, srv_by_key = await _authorize(request)
        if role == "none":
            return _json_error("unauthorized", "Передайте X-API-Key услуги или мастер-ключ", 401)

        base_url = _resolve_base_url(request)
        service_info = _strip_secret_key(srv_by_key) if srv_by_key else None
        return web.json_response(
            {
                "ok": True,
                "notify_url": f"{base_url}/api/notify",
                "llms_txt_url": f"{base_url}/llms.txt",
                "openapi_url": f"{base_url}/openapi.json",
                "service": service_info,
                "example_headers": {
                    "Content-Type": "application/json",
                    "X-API-Key": "<YOUR_SERVICE_API_KEY>",
                },
                "example_body": {"status": "online", "message": "Service is healthy"},
            }
        )

    async def handle_health(request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "storage": "sqlite"})

    async def handle_list_services(request: web.Request) -> web.Response:
        role, srv_by_key = await _authorize(request)
        if role == "none":
            return _json_error("unauthorized", "Требуется корректный X-API-Key", 401)

        if role == "service" and srv_by_key is not None:
            return web.json_response({"ok": True, "services": [_strip_secret_key(srv_by_key)]})

        include_keys = request.query.get("include_keys", "").lower() in ("1", "true", "yes")
        services = await storage.list_all_services()
        items = services if include_keys else [_strip_secret_key(s) for s in services]
        return web.json_response({"ok": True, "services": items})

    async def handle_create_service(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return _json_error("invalid_json", "Некорректный JSON в теле запроса", 400)

        role, _ = await _authorize(request, payload)
        if role != "master":
            return _json_error(
                "unauthorized",
                "Создание услуг доступно только по мастер-ключу API_SECRET_KEY",
                401,
            )

        service_id = str(payload.get("service_id", "")).strip().lower()
        name = str(payload.get("name", "")).strip()
        status = str(payload.get("status", "online")).strip() or "online"
        message_text = str(payload.get("message", "Услуга подключена")).strip()

        if not service_id or not name:
            return _json_error("validation_error", "Поля service_id и name обязательны", 400)

        try:
            created = await storage.create_service(
                service_id=service_id,
                name=name,
                status=status,
                message=message_text,
            )
        except Exception as exc:
            return _json_error("conflict", f"Не удалось создать услугу: {exc}", 409)

        return web.json_response({"ok": True, "service": created}, status=201)

    async def handle_get_service(request: web.Request) -> web.Response:
        role, srv_by_key = await _authorize(request)
        if role == "none":
            return _json_error("unauthorized", "Требуется корректный X-API-Key", 401)

        service_id = request.match_info["service_id"].strip()
        if role == "service" and srv_by_key is not None and srv_by_key["service_id"] != service_id:
            return _json_error("forbidden", "Ключ услуги не соответствует запрошенному service_id", 403)

        record = await storage.get_service(service_id)
        if record is None:
            return _json_error("not_found", f"Услуга '{service_id}' не найдена", 404)

        clients = await storage.get_service_clients(service_id)
        service_payload = record if role == "master" else _strip_secret_key(record)
        return web.json_response({"ok": True, "service": service_payload, "bound_chat_ids": clients})

    async def handle_delete_service(request: web.Request) -> web.Response:
        role, _ = await _authorize(request)
        if role != "master":
            return _json_error(
                "unauthorized",
                "Удаление услуг доступно только по мастер-ключу API_SECRET_KEY",
                401,
            )

        service_id = request.match_info["service_id"].strip()
        deleted = await storage.delete_service(service_id)
        if not deleted:
            return _json_error("not_found", f"Услуга '{service_id}' не найдена", 404)

        return web.json_response({"ok": True, "deleted_service_id": service_id})

    async def handle_rotate_key(request: web.Request) -> web.Response:
        role, _ = await _authorize(request)
        if role != "master":
            return _json_error(
                "unauthorized",
                "Перевыпуск ключа доступен только по мастер-ключу API_SECRET_KEY",
                401,
            )

        service_id = request.match_info["service_id"].strip()
        updated = await storage.rotate_service_api_key(service_id)
        if updated is None:
            return _json_error("not_found", f"Услуга '{service_id}' не найдена", 404)

        return web.json_response({"ok": True, "service": updated})

    async def handle_notify(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return _json_error("invalid_json", "Некорректный JSON в теле запроса", 400)

        role, srv_by_key = await _authorize(request, payload)
        if role == "none":
            return _json_error("unauthorized", "Неверный или отсутствующий API-ключ", 401)

        status = str(payload.get("status", "")).strip()
        if not status:
            return _json_error("validation_error", "Поле status обязательно", 400)

        if role == "service" and srv_by_key is not None:
            requested_sid = str(payload.get("service_id", "")).strip()
            if requested_sid and requested_sid != srv_by_key["service_id"]:
                return _json_error("forbidden", "Ключ услуги не совпадает с указанным service_id", 403)
            service_id = srv_by_key["service_id"]
        else:
            service_id = str(payload.get("service_id", "")).strip()
            if not service_id:
                return _json_error(
                    "validation_error",
                    "Поле service_id обязательно при запросе мастер-ключом",
                    400,
                )

        raw_chat_ids = payload.get("chat_ids")
        explicit_ids = [int(cid) for cid in raw_chat_ids] if isinstance(raw_chat_ids, list) and raw_chat_ids else None

        try:
            result = await broadcast_service_status(
                bot=bot,
                storage=storage,
                service_id=service_id,
                status=status,
                message_text=str(payload.get("message", "")).strip(),
                name=str(payload["name"]).strip() if payload.get("name") else None,
                explicit_chat_ids=explicit_ids,
                should_notify=bool(payload.get("notify", True)),
            )
        except KeyError:
            return _json_error("not_found", f"Услуга '{service_id}' не найдена", 404)

        return web.json_response(
            {
                "ok": True,
                "service": _strip_secret_key(result["service"]),
                "recipients_total": result["recipients_total"],
                "sent_count": result["sent_count"],
                "failed": result["failed"],
            }
        )

    async def handle_bind_client(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return _json_error("invalid_json", "Некорректный JSON в теле запроса", 400)

        role, _ = await _authorize(request, payload)
        if role != "master":
            return _json_error(
                "unauthorized",
                "Привязка клиентов доступна только по мастер-ключу API_SECRET_KEY",
                401,
            )

        service_id = str(payload.get("service_id", "")).strip()
        client_ident = str(payload.get("client", "")).strip()
        if not service_id or not client_ident:
            return _json_error("validation_error", "Поля service_id и client обязательны", 400)

        if await storage.get_service(service_id) is None:
            return _json_error("not_found", f"Услуга '{service_id}' не найдена", 404)

        target_chat_id = await storage.resolve_chat_id(client_ident)
        if target_chat_id is None:
            return _json_error(
                "client_not_found",
                "Не удалось определить chat_id: клиент с таким @username ещё не запускал бота",
                404,
            )

        added = await storage.assign_service_to_client(service_id=service_id, chat_id=target_chat_id)
        return web.json_response(
            {"ok": True, "service_id": service_id, "chat_id": target_chat_id, "created": added}
        )

    async def handle_unbind_client(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return _json_error("invalid_json", "Некорректный JSON в теле запроса", 400)

        role, _ = await _authorize(request, payload)
        if role != "master":
            return _json_error(
                "unauthorized",
                "Отвязка клиентов доступна только по мастер-ключу API_SECRET_KEY",
                401,
            )

        service_id = str(payload.get("service_id", "")).strip()
        client_ident = str(payload.get("client", "")).strip()
        if not service_id or not client_ident:
            return _json_error("validation_error", "Поля service_id и client обязательны", 400)

        target_chat_id = await storage.resolve_chat_id(client_ident)
        if target_chat_id is None:
            return _json_error("client_not_found", "Клиент не найден", 404)

        removed = await storage.unassign_service_from_client(service_id=service_id, chat_id=target_chat_id)
        return web.json_response(
            {"ok": True, "service_id": service_id, "chat_id": target_chat_id, "removed": removed}
        )

    app = web.Application()
    app.router.add_get("/llms.txt", handle_llms_txt)
    app.router.add_get("/openapi.json", handle_openapi)
    app.router.add_get("/docs", handle_docs)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/integration-guide", handle_integration_guide)
    app.router.add_get("/api/services", handle_list_services)
    app.router.add_post("/api/services", handle_create_service)
    app.router.add_get("/api/services/{service_id}", handle_get_service)
    app.router.add_delete("/api/services/{service_id}", handle_delete_service)
    app.router.add_post("/api/services/{service_id}/rotate-key", handle_rotate_key)
    app.router.add_post("/api/notify", handle_notify)
    app.router.add_post("/api/clients/bind", handle_bind_client)
    app.router.add_post("/api/clients/unbind", handle_unbind_client)

    if isinstance(storage, ErrorStorage):
        register_error_routes(
            app, settings.api_secret_key, storage, bot, settings.admin_ids, OPENAPI_SPEC, settings.public_api_url
        )

    register_panel(app, settings, storage)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=settings.api_host, port=settings.api_port)
    await site.start()
    logger.info("HTTP API, /docs и /llms.txt запущены на http://%s:%s", settings.api_host, settings.api_port)
    return runner