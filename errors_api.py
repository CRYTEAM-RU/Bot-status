import json  # Сериализация контекста
import logging  # Логирование
import math  # Округление Retry-After
import secrets  # Безопасное сравнение мастер-ключа
import time  # Окно лимита запросов
from collections import defaultdict, deque  # Лимит запросов на услугу
from typing import Any  # Типизация

from aiohttp import web  # Асинхронный HTTP-сервер
from aiogram import Bot  # Рассылка оповещений

from errors_bot import send_error_alert  # Отправка алертов в Telegram
from errors_db import ErrorStorage, normalize_level  # Хранилище ошибок
from snippets import LANG_ORDER, SNIPPETS, render_snippet  # Готовые скрипты

logger = logging.getLogger("status_bot.errors_api")

RATE_LIMIT = 60  # Ошибок в минуту на одну услугу
RATE_WINDOW = 60.0
COOLDOWN_ERROR = 300  # Повторное оповещение об одной и той же ошибке, сек
COOLDOWN_FATAL = 60
CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type, X-API-Key",
    "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
    "Access-Control-Max-Age": "86400",
}


def _json_error(error: str, detail: str, status: int, headers: dict[str, str] | None = None) -> web.Response:
    return web.json_response({"ok": False, "error": error, "detail": detail}, status=status, headers=headers)


@web.middleware
async def cors_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    """CORS для /api/errors: JS-скрипт на сайте шлёт ошибки прямо из браузера."""
    if not request.path.startswith("/api/errors"):
        return await handler(request)
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=CORS_HEADERS)
    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        exc.headers.update(CORS_HEADERS)
        raise
    resp.headers.update(CORS_HEADERS)
    return resp


def extend_openapi(spec: dict[str, Any]) -> None:
    """Добавляет эндпоинты ошибок и скриптов в OpenAPI (идемпотентно)."""
    spec["components"]["schemas"]["ErrorReport"] = {
        "type": "object",
        "required": ["message"],
        "properties": {
            "service_id": {"type": "string", "description": "Только при мастер-ключе"},
            "message": {"type": "string", "example": "ZeroDivisionError: division by zero"},
            "stack": {"type": "string", "description": "Стек вызовов (до 8000 символов)"},
            "level": {"type": "string", "enum": ["warning", "error", "fatal"], "default": "error"},
            "context": {"type": "object", "description": "Любые доп. данные (url, user_id, версия)"},
            "runtime": {"type": "string", "example": "python 3.12"},
            "notify": {
                "type": "boolean",
                "description": "Принудительно слать/не слать в Telegram. По умолчанию: warning не шлётся",
            },
            "api_key": {"type": "string", "description": "Альтернатива заголовку X-API-Key (для sendBeacon)"},
        },
    }
    spec["paths"]["/api/errors"] = {
        "post": {
            "tags": ["Errors"],
            "summary": "Отправить ошибку (логгер): группируется, оповещает клиентов в Telegram",
            "description": (
                "Одинаковые ошибки склеиваются в одну запись со счётчиком. Повторное оповещение об одной "
                "ошибке — не чаще раза в 5 минут (fatal — раз в минуту). Лимит: 60 запросов/мин на услугу."
            ),
            "security": [{"ApiKeyAuth": []}],
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorReport"}}},
            },
            "responses": {
                "200": {"description": "Ошибка записана"},
                "400": {"$ref": "#/components/schemas/ErrorResponse"},
                "401": {"$ref": "#/components/schemas/ErrorResponse"},
                "429": {"$ref": "#/components/schemas/ErrorResponse"},
            },
        },
        "get": {
            "tags": ["Errors"],
            "summary": "Список ошибок услуги",
            "security": [{"ApiKeyAuth": []}],
            "parameters": [
                {"name": "service_id", "in": "query", "schema": {"type": "string"},
                 "description": "Обязателен для мастер-ключа"},
                {"name": "status", "in": "query",
                 "schema": {"type": "string", "enum": ["open", "resolved", "muted", "closed", "all"], "default": "open"}},
                {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 20, "maximum": 100}},
            ],
            "responses": {"200": {"description": "Список ошибок"}, "401": {"$ref": "#/components/schemas/ErrorResponse"}},
        },
    }
    spec["paths"]["/api/snippets"] = {
        "get": {
            "tags": ["Errors"],
            "summary": "Список языков с готовыми скриптами логгера",
            "responses": {"200": {"description": "Список языков"}},
        }
    }
    spec["paths"]["/api/snippets/{lang}"] = {
        "get": {
            "tags": ["Errors"],
            "summary": "Готовый скрипт логгера ошибок и статусов для языка",
            "description": "Передайте X-API-Key услуги — ключ будет подставлен в код. Без ключа вернётся шаблон.",
            "parameters": [{"name": "lang", "in": "path", "required": True,
                            "schema": {"type": "string", "enum": LANG_ORDER}}],
            "responses": {"200": {"description": "Исходный код (text/plain)"}, "404": {"description": "Язык не найден"}},
        }
    }
    tags = spec.setdefault("tags", [])
    if not any(t.get("name") == "Errors" for t in tags):
        tags.append({"name": "Errors", "description": "Сбор ошибок и готовые скрипты интеграции"})


def register_error_routes(
    app: web.Application,
    api_secret_key: str,
    storage: ErrorStorage,
    bot: Bot,
    admin_ids: frozenset[int],
    openapi_spec: dict[str, Any],
) -> None:
    """Подключает /api/errors и /api/snippets к существующему aiohttp-приложению."""
    extend_openapi(openapi_spec)
    app.middlewares.append(cors_middleware)
    hits: dict[str, deque[float]] = defaultdict(deque)

    def retry_after(service_id: str) -> float:
        now = time.monotonic()
        dq = hits[service_id]
        while dq and now - dq[0] > RATE_WINDOW:
            dq.popleft()
        if len(dq) >= RATE_LIMIT:
            return RATE_WINDOW - (now - dq[0])
        dq.append(now)
        return 0.0

    async def authorize(request: web.Request, payload: dict[str, Any] | None = None) -> tuple[str, dict[str, Any] | None]:
        key = request.headers.get("X-API-Key", "").strip()
        if not key and payload and payload.get("api_key"):
            key = str(payload["api_key"]).strip()
        if not key:
            return "none", None
        if secrets.compare_digest(key.encode(), api_secret_key.encode()):
            return "master", None
        srv = await storage.get_service_by_api_key(key)
        return ("service", srv) if srv is not None else ("none", None)

    def public_error(e: dict[str, Any]) -> dict[str, Any]:
        out = dict(e)
        try:
            out["context"] = json.loads(out.get("context") or "{}")
        except ValueError:
            pass
        out.pop("unnotified", None)
        return out

    async def handle_report(request: web.Request) -> web.Response:
        try:
            payload = await request.json()
        except Exception:
            return _json_error("invalid_json", "Некорректный JSON в теле запроса", 400)
        if not isinstance(payload, dict):
            return _json_error("validation_error", "Тело запроса должно быть JSON-объектом", 400)

        role, srv = await authorize(request, payload)
        if role == "none":
            return _json_error("unauthorized", "Неверный или отсутствующий API-ключ", 401)

        if role == "service" and srv is not None:
            requested = str(payload.get("service_id", "")).strip()
            if requested and requested != srv["service_id"]:
                return _json_error("forbidden", "Ключ услуги не совпадает с указанным service_id", 403)
            service = srv
        else:
            sid = str(payload.get("service_id", "")).strip()
            if not sid:
                return _json_error("validation_error", "Поле service_id обязательно при мастер-ключе", 400)
            service = await storage.get_service(sid)
            if service is None:
                return _json_error("not_found", f"Услуга '{sid}' не найдена", 404)

        message = str(payload.get("message", "")).strip()
        if not message:
            return _json_error("validation_error", "Поле message обязательно", 400)

        wait = retry_after(service["service_id"])
        if wait > 0:
            return _json_error(
                "rate_limited", f"Не более {RATE_LIMIT} ошибок в минуту на услугу", 429,
                headers={"Retry-After": str(math.ceil(wait))},
            )

        level = normalize_level(payload.get("level"))
        raw_ctx = payload.get("context")
        context: dict[str, Any] = raw_ctx if isinstance(raw_ctx, dict) else ({"value": str(raw_ctx)} if raw_ctx else {})
        dumped = json.dumps(context, ensure_ascii=False, default=str)
        if len(dumped) > 4000:
            context = {"_truncated": dumped[:4000]}

        notify_flag = payload.get("notify")
        allow_notify = notify_flag if isinstance(notify_flag, bool) else level != "warning"

        result = await storage.record_error(
            service_id=service["service_id"],
            message=message[:1000],
            stack=str(payload.get("stack", ""))[:8000],
            level=level,
            context=context,
            runtime=str(payload.get("runtime", ""))[:100],
            cooldown_sec=COOLDOWN_FATAL if level == "fatal" else COOLDOWN_ERROR,
            allow_notify=allow_notify,
        )
        await storage.purge_old()

        delivery: dict[str, Any] = {"recipients_total": 0, "sent_count": 0, "failed": []}
        if result["notify"]:
            delivery = await send_error_alert(bot, storage, service, result, admin_ids)

        err = result["error"]
        return web.json_response(
            {
                "ok": True,
                "error_id": err["id"],
                "fingerprint": err["fingerprint"],
                "count": err["count"],
                "status": err["status"],
                "is_new": result["is_new"],
                "notified": result["notify"] and delivery["sent_count"] > 0,
                "recipients_total": delivery["recipients_total"],
                "sent_count": delivery["sent_count"],
            }
        )

    async def handle_list(request: web.Request) -> web.Response:
        role, srv = await authorize(request)
        if role == "none":
            return _json_error("unauthorized", "Требуется корректный X-API-Key", 401)
        if role == "service" and srv is not None:
            sid = srv["service_id"]
        else:
            sid = request.query.get("service_id", "").strip()
            if not sid:
                return _json_error("validation_error", "Укажите ?service_id= при мастер-ключе", 400)
        status = request.query.get("status", "open")
        try:
            limit = int(request.query.get("limit", "20"))
        except ValueError:
            limit = 20
        items = await storage.list_errors(sid, status=status, limit=limit)
        return web.json_response({"ok": True, "service_id": sid, "errors": [public_error(e) for e in items]})

    async def handle_snippets_list(request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "languages": [
                    {"id": lang, "title": SNIPPETS[lang]["title"], "file": SNIPPETS[lang]["file"]}
                    for lang in LANG_ORDER
                ],
            }
        )

    async def handle_snippet(request: web.Request) -> web.Response:
        lang = request.match_info["lang"].strip().lower()
        if lang not in SNIPPETS:
            return _json_error("not_found", f"Язык '{lang}' не найден. Доступны: {', '.join(LANG_ORDER)}", 404)
        role, srv = await authorize(request)
        key = srv["api_key"] if role == "service" and srv else "YOUR_SERVICE_API_KEY"
        proto = request.headers.get("X-Forwarded-Proto", request.scheme)
        host = request.headers.get("X-Forwarded-Host", request.host)
        code = render_snippet(lang, key, f"{proto}://{host}")
        return web.Response(text=code, content_type="text/plain", charset="utf-8")

    app.router.add_post("/api/errors", handle_report)
    app.router.add_get("/api/errors", handle_list)
    app.router.add_get("/api/snippets", handle_snippets_list)
    app.router.add_get("/api/snippets/{lang}", handle_snippet)
