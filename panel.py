import time  # Окно блокировки
from pathlib import Path  # Путь к panel.html
from typing import Any  # Типизация

from aiohttp import web  # HTTP-сервер

from config import Settings  # Настройки (мастер-ключ)
from db import SQLiteStorage  # Хранилище SQLite

PANEL_HTML = Path(__file__).with_name("panel.html")

FAIL_LIMIT = 15  # неверных ключей с одного IP
FAIL_WINDOW = 300  # за столько секунд, потом блокировка до конца окна
_fails: dict[str, list[float]] = {}


def client_ip(request: web.Request) -> str:
    """IP клиента; за обратным прокси (nginx / Cloudflare) берём из заголовков."""
    return (
        request.headers.get("CF-Connecting-IP")
        or request.headers.get("X-Real-IP")
        or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        or request.remote
        or "?"
    )


@web.middleware
async def bruteforce_guard(request: web.Request, handler: Any) -> web.StreamResponse:
    """Блокирует IP после серии 401 (подбор мастер-ключа на открытом домене)."""
    ip = client_ip(request)
    now = time.monotonic()
    hist = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
    if len(hist) >= FAIL_LIMIT:
        _fails[ip] = hist
        return web.json_response(
            {"ok": False, "error": "too_many_attempts", "detail": "Слишком много неверных ключей, попробуйте позже"},
            status=429,
            headers={"Retry-After": str(FAIL_WINDOW)},
        )
    resp = await handler(request)
    if resp.status == 401:
        hist.append(now)
    _fails[ip] = hist
    if len(_fails) > 5000:
        _fails.clear()
    return resp


def register_panel(app: web.Application, settings: Settings, storage: SQLiteStorage) -> None:
    """Подключает веб-панель (/panel) и служебные эндпоинты панели (только мастер-ключ)."""

    def _is_master(request: web.Request) -> bool:
        return request.headers.get("X-API-Key", "").strip() == settings.api_secret_key

    def _deny() -> web.Response:
        return web.json_response({"ok": False, "error": "unauthorized"}, status=401)

    async def handle_panel(request: web.Request) -> web.Response:
        return web.Response(
            text=PANEL_HTML.read_text(encoding="utf-8"),
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    async def handle_root(request: web.Request) -> web.Response:
        raise web.HTTPFound("/panel")

    async def handle_stats(request: web.Request) -> web.Response:
        if not _is_master(request):
            return _deny()
        stats = await storage.get_stats()
        services = await storage.list_all_services()
        by_status: dict[str, int] = {}
        for s in services:
            by_status[s["status"]] = by_status.get(s["status"], 0) + 1
        open_errors: dict[str, int] = {}
        if hasattr(storage, "count_open"):
            open_errors = await storage.count_open([s["service_id"] for s in services])  # type: ignore[attr-defined]
        return web.json_response(
            {"ok": True, **stats, "by_status": by_status, "open_errors": open_errors}
        )

    async def handle_error_status(request: web.Request) -> web.Response:
        """POST /api/errors/{id}/status  {"status": "open|resolved|muted"}"""
        if not _is_master(request):
            return _deny()
        try:
            payload: dict[str, Any] = await request.json()
            updated = await storage.set_error_status(  # type: ignore[attr-defined]
                int(request.match_info["error_id"]), str(payload.get("status", ""))
            )
        except (ValueError, AttributeError):
            return web.json_response({"ok": False, "error": "validation_error"}, status=400)
        if updated is None:
            return web.json_response({"ok": False, "error": "not_found"}, status=404)
        return web.json_response({"ok": True})

    async def handle_resolve_all(request: web.Request) -> web.Response:
        """POST /api/services/{service_id}/resolve-errors — закрыть все открытые ошибки."""
        if not _is_master(request):
            return _deny()
        if not hasattr(storage, "resolve_all"):
            return web.json_response({"ok": False, "error": "unsupported"}, status=400)
        n = await storage.resolve_all(request.match_info["service_id"])  # type: ignore[attr-defined]
        return web.json_response({"ok": True, "resolved": n})

    app.middlewares.append(bruteforce_guard)
    app.router.add_get("/", handle_root)
    app.router.add_get("/panel", handle_panel)
    app.router.add_get("/api/stats", handle_stats)
    app.router.add_post("/api/errors/{error_id}/status", handle_error_status)
    app.router.add_post("/api/services/{service_id}/resolve-errors", handle_resolve_all)
