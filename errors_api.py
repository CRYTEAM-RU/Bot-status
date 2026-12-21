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
            "release": {"type": "string", "example": "1.4.2", "description": "Версия релиза (как release в Sentry)"},
            "environment": {"type": "string", "example": "production"},
            "user": {"type": "object", "example": {"id": "42", "email": "a@b.c"},
                     "description": "Пользователь, у которого упало (считается «затронуто пользователей»)"},
            "tags": {"type": "object", "example": {"browser": "chrome", "region": "eu"},
                     "description": "Свои теги для фильтров и разбивки"},
            "fingerprint": {"type": "array", "items": {"type": "string"},
                            "description": "Свой ключ группировки вместо автоматического"},
        },
    }
    _issues_doc = [
        ("/api/issues", "get", "Список issue: фильтры status/q/level/environment/release/assignee, sort=last_seen|first_seen|count|freq|users", [
            ("service_id", "query"), ("status", "query"), ("q", "query"), ("level", "query"), ("environment", "query"),
            ("release", "query"), ("assignee", "query"), ("sort", "query"), ("period_h", "query"), ("limit", "query"), ("offset", "query")]),
        ("/api/issues/{issue_id}", "get", "Issue: счётчики, пользователи, разбивка по тегам, заметки, последнее событие", [("issue_id", "path")]),
        ("/api/issues/{issue_id}", "post", "Изменить issue: {status: open|resolved|muted, assignee}", [("issue_id", "path")]),
        ("/api/issues/{issue_id}", "delete", "Удалить issue со всеми событиями", [("issue_id", "path")]),
        ("/api/issues/{issue_id}/events", "get", "События (каждое срабатывание) issue", [("issue_id", "path"), ("limit", "query"), ("offset", "query")]),
        ("/api/issues/{issue_id}/timeseries", "get", "График событий issue по уровням", [("issue_id", "path"), ("hours", "query")]),
        ("/api/issues/{issue_id}/notes", "post", "Комментарий к issue: {text, author}", [("issue_id", "path")]),
        ("/api/issues/bulk", "post", "Массово: {ids:[...], status: open|resolved|muted|delete}", []),
        ("/api/timeseries", "get", "График событий услуги (или всех при мастер-ключе)", [("service_id", "query"), ("hours", "query")]),
        ("/api/releases", "get", "Релизы: события, issue, новые issue", [("service_id", "query")]),
        ("/api/facets", "get", "Доступные environment и release для фильтров", [("service_id", "query")]),
        ("/api/services/{service_id}/alert-rules", "get", "Правила оповещений услуги", [("service_id", "path")]),
        ("/api/services/{service_id}/alert-rules", "put", "Правила: {on_new, on_regression, notify_warnings, spike_per_hour, cooldown_sec}", [("service_id", "path")]),
    ]
    for _path, _method, _summary, _params in _issues_doc:
        _op: dict[str, Any] = {
            "tags": ["Issues"], "summary": _summary, "security": [{"ApiKeyAuth": []}],
            "parameters": [{"name": n, "in": w, "required": w == "path", "schema": {"type": "string"}} for n, w in _params],
            "responses": {"200": {"description": "OK"}, "401": {"$ref": "#/components/schemas/ErrorResponse"}},
        }
        if _method in ("post", "put") and "{issue_id}/notes" not in _path or _path.endswith("/notes"):
            _op["requestBody"] = {"content": {"application/json": {"schema": {"type": "object"}}}}
        spec["paths"].setdefault(_path, {})[_method] = _op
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
    if not any(t.get("name") == "Issues" for t in tags):
        tags.append({"name": "Issues", "description": "Sentry-подобный трекер: issues, события, релизы, правила оповещений"})


def register_error_routes(
    app: web.Application,
    api_secret_key: str,
    storage: ErrorStorage,
    bot: Bot,
    admin_ids: frozenset[int],
    openapi_spec: dict[str, Any],
    public_url: str = "",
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

        release = str(payload.get("release") or context.get("release") or "").strip()
        environment = str(payload.get("environment") or context.get("environment") or "").strip()
        raw_user = payload.get("user") or context.get("user") or ""
        if isinstance(raw_user, dict):
            raw_user = raw_user.get("id") or raw_user.get("email") or raw_user.get("username") or ""
        raw_tags = payload.get("tags")
        tags = {str(k)[:40]: str(v)[:100] for k, v in list(raw_tags.items())[:20]} if isinstance(raw_tags, dict) else {}
        raw_fp = payload.get("fingerprint")
        fingerprint = "|".join(map(str, raw_fp)) if isinstance(raw_fp, list) else (str(raw_fp) if raw_fp else None)
        if fingerprint:
            import hashlib
            fingerprint = hashlib.sha1(fingerprint.encode("utf-8", "replace")).hexdigest()[:16]

        rules = await storage.get_rules(service["service_id"])
        notify_flag = payload.get("notify")
        allow_notify = notify_flag if isinstance(notify_flag, bool) else (level != "warning" or bool(rules["notify_warnings"]))

        result = await storage.record_error(
            service_id=service["service_id"],
            message=message[:1000],
            stack=str(payload.get("stack", ""))[:8000],
            level=level,
            context=context,
            runtime=str(payload.get("runtime", ""))[:100],
            cooldown_sec=min(COOLDOWN_FATAL, rules["cooldown_sec"]) if level == "fatal" else rules["cooldown_sec"],
            allow_notify=allow_notify,
            release=release,
            environment=environment,
            user_id=str(raw_user),
            tags=tags,
            fingerprint=fingerprint,
        )
        await storage.purge_old()

        if result["notify"] and ((result["is_new"] and not rules["on_new"]) or (result["reopened"] and not rules["on_regression"])):
            result["notify"] = False
        spike_limit = int(rules["spike_per_hour"])
        if not result["notify"] and allow_notify and spike_limit and result["error"]["status"] == "open":
            recent = await storage.count_recent(result["error"]["id"], 3600)
            if recent == spike_limit:
                result["notify"] = True
                result["spike"] = recent

        delivery: dict[str, Any] = {"recipients_total": 0, "sent_count": 0, "failed": []}
        if result["notify"]:
            delivery = await send_error_alert(bot, storage, service, result, admin_ids, public_url)

        err = result["error"]
        return web.json_response(
            {
                "ok": True,
                "error_id": err["id"],
                "issue_id": err["id"],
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

    # ------------------------------------------------------------------ Sentry-подобное API (issues)

    def _int(value: str | None, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(int(value or default), hi))
        except ValueError:
            return default

    def public_event(e: dict[str, Any]) -> dict[str, Any]:
        out = dict(e)
        for k in ("context", "tags"):
            try:
                out[k] = json.loads(out.get(k) or "{}")
            except ValueError:
                pass
        return out

    async def issue_access(request: web.Request, write: bool = False) -> tuple[dict[str, Any] | None, web.Response | None]:
        role, srv = await authorize(request)
        if role == "none":
            return None, _json_error("unauthorized", "Требуется корректный X-API-Key", 401)
        if write and role != "master":
            return None, _json_error("unauthorized", "Изменение issue доступно только по мастер-ключу", 401)
        try:
            issue = await storage.issue_detail(int(request.match_info["issue_id"]))
        except ValueError:
            issue = None
        if issue is None:
            return None, _json_error("not_found", "Issue не найдена", 404)
        if role == "service" and srv is not None and srv["service_id"] != issue["service_id"]:
            return None, _json_error("forbidden", "Ключ услуги не соответствует issue", 403)
        return issue, None

    async def scoped_service(request: web.Request) -> tuple[str | None, web.Response | None]:
        """service_id для запроса: у ключа услуги — всегда своя, у мастера — из query (может быть пуст)."""
        role, srv = await authorize(request)
        if role == "none":
            return None, _json_error("unauthorized", "Требуется корректный X-API-Key", 401)
        if role == "service" and srv is not None:
            return srv["service_id"], None
        return request.query.get("service_id", "").strip() or None, None

    async def handle_issues(request: web.Request) -> web.Response:
        sid, err = await scoped_service(request)
        if err:
            return err
        q = request.query
        data = await storage.list_issues(
            service_id=sid, status=q.get("status", "open"), query=q.get("q", "").strip()[:100],
            level=q.get("level", ""), environment=q.get("environment", ""), release=q.get("release", ""),
            assignee=q.get("assignee", ""), sort=q.get("sort", "last_seen"),
            period_h=_int(q.get("period_h"), 336, 1, 720), limit=_int(q.get("limit"), 25, 1, 100),
            offset=_int(q.get("offset"), 0, 0, 100000),
        )
        data["items"] = [public_error(i) for i in data["items"]]
        return web.json_response({"ok": True, **data})

    async def handle_issue(request: web.Request) -> web.Response:
        issue, err = await issue_access(request)
        if err:
            return err
        issue = public_error(issue)
        notes = await storage.list_notes(issue["id"])
        events = [public_event(e) for e in await storage.list_events(issue["id"], 1)]
        return web.json_response({"ok": True, "issue": issue, "notes": notes, "latest_event": events[0] if events else None})

    async def handle_issue_events(request: web.Request) -> web.Response:
        issue, err = await issue_access(request)
        if err:
            return err
        evs = await storage.list_events(
            issue["id"], _int(request.query.get("limit"), 20, 1, 100), _int(request.query.get("offset"), 0, 0, 10000))
        return web.json_response({"ok": True, "events": [public_event(e) for e in evs]})

    async def handle_issue_series(request: web.Request) -> web.Response:
        issue, err = await issue_access(request)
        if err:
            return err
        hours = _int(request.query.get("hours"), 24, 1, 720)
        data = await storage.timeseries(error_id=issue["id"], hours=hours, buckets=24 if hours <= 48 else 30)
        return web.json_response({"ok": True, **data})

    async def handle_issue_update(request: web.Request) -> web.Response:
        issue, err = await issue_access(request, write=True)
        if err:
            return err
        try:
            payload = await request.json()
        except Exception:
            return _json_error("invalid_json", "Некорректный JSON", 400)
        if "status" in payload:
            try:
                await storage.set_error_status(issue["id"], str(payload["status"]))
            except ValueError:
                return _json_error("validation_error", "status: open | resolved | muted", 400)
        if "assignee" in payload:
            await storage.set_assignee(issue["id"], str(payload["assignee"] or ""))
        return web.json_response({"ok": True, "issue": public_error(await storage.issue_detail(issue["id"]) or {})})

    async def handle_issue_note(request: web.Request) -> web.Response:
        issue, err = await issue_access(request, write=True)
        if err:
            return err
        try:
            payload = await request.json()
        except Exception:
            return _json_error("invalid_json", "Некорректный JSON", 400)
        text = str(payload.get("text", "")).strip()
        if not text:
            return _json_error("validation_error", "Поле text обязательно", 400)
        note = await storage.add_note(issue["id"], str(payload.get("author", "panel")), text)
        return web.json_response({"ok": True, "note": note}, status=201)

    async def handle_issue_delete(request: web.Request) -> web.Response:
        issue, err = await issue_access(request, write=True)
        if err:
            return err
        await storage.delete_issue(issue["id"])
        return web.json_response({"ok": True})

    async def handle_issues_bulk(request: web.Request) -> web.Response:
        role, _ = await authorize(request)
        if role != "master":
            return _json_error("unauthorized", "Только мастер-ключ", 401)
        try:
            payload = await request.json()
            ids = [int(i) for i in payload.get("ids", [])]
        except Exception:
            return _json_error("validation_error", "Ожидается {ids:[...], status}", 400)
        status = str(payload.get("status", ""))
        if status == "delete":
            n = 0
            for i in ids:
                n += 1 if await storage.delete_issue(i) else 0
        else:
            n = await storage.bulk_status(ids, status)
        return web.json_response({"ok": True, "updated": n})

    async def handle_series(request: web.Request) -> web.Response:
        sid, err = await scoped_service(request)
        if err:
            return err
        hours = _int(request.query.get("hours"), 24, 1, 720)
        data = await storage.timeseries(service_id=sid, hours=hours, buckets=24 if hours <= 48 else 30)
        return web.json_response({"ok": True, **data})

    async def handle_releases(request: web.Request) -> web.Response:
        sid, err = await scoped_service(request)
        if err:
            return err
        return web.json_response({"ok": True, "releases": await storage.releases(sid)})

    async def handle_facets(request: web.Request) -> web.Response:
        sid, err = await scoped_service(request)
        if err:
            return err
        return web.json_response({"ok": True, **await storage.facets(sid)})

    async def handle_rules(request: web.Request) -> web.Response:
        role, srv = await authorize(request)
        if role == "none":
            return _json_error("unauthorized", "Требуется корректный X-API-Key", 401)
        sid = request.match_info["service_id"]
        if role == "service" and srv is not None and srv["service_id"] != sid:
            return _json_error("forbidden", "Ключ услуги не соответствует service_id", 403)
        if await storage.get_service(sid) is None:
            return _json_error("not_found", f"Услуга '{sid}' не найдена", 404)
        if request.method == "PUT":
            if role != "master":
                return _json_error("unauthorized", "Только мастер-ключ", 401)
            try:
                payload = await request.json()
                rules = await storage.set_rules(sid, payload)
            except (ValueError, TypeError):
                return _json_error("validation_error", "Некорректные правила", 400)
            return web.json_response({"ok": True, "rules": rules})
        return web.json_response({"ok": True, "rules": await storage.get_rules(sid)})

    app.router.add_get("/api/issues", handle_issues)
    app.router.add_post("/api/issues/bulk", handle_issues_bulk)
    app.router.add_get("/api/issues/{issue_id}", handle_issue)
    app.router.add_post("/api/issues/{issue_id}", handle_issue_update)
    app.router.add_delete("/api/issues/{issue_id}", handle_issue_delete)
    app.router.add_get("/api/issues/{issue_id}/events", handle_issue_events)
    app.router.add_get("/api/issues/{issue_id}/timeseries", handle_issue_series)
    app.router.add_post("/api/issues/{issue_id}/notes", handle_issue_note)
    app.router.add_get("/api/timeseries", handle_series)
    app.router.add_get("/api/releases", handle_releases)
    app.router.add_get("/api/facets", handle_facets)
    app.router.add_get("/api/services/{service_id}/alert-rules", handle_rules)
    app.router.add_put("/api/services/{service_id}/alert-rules", handle_rules)

    app.router.add_post("/api/errors", handle_report)
    app.router.add_get("/api/errors", handle_list)
    app.router.add_get("/api/snippets", handle_snippets_list)
    app.router.add_get("/api/snippets/{lang}", handle_snippet)
