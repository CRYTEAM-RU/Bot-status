import html  # Экранирование текста ошибок для Telegram HTML
import json  # Показ контекста ошибки
import logging  # Лог проблем с доставкой
from datetime import datetime  # Форматирование времени
from typing import Any  # Типизация

from aiogram import Bot, F, Router  # Компоненты aiogram v3
from aiogram.exceptions import TelegramBadRequest  # Ошибка «сообщение не изменилось»
from aiogram.types import (  # Типы сообщений и клавиатур
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)

from errors_db import ErrorStorage  # Хранилище с логом ошибок
from snippets import LANG_ORDER, SNIPPETS, render_snippet  # Готовые скрипты интеграции

logger = logging.getLogger("status_bot.errors")

LANG_LABELS: dict[str, str] = {
    "py": "🐍 Python",
    "js": "🟨 Node.js",
    "web": "🌐 Сайт (JS)",
    "php": "🐘 PHP / WordPress",
    "go": "🐹 Go",
    "java": "☕ Java / Minecraft",
    "cs": "🔷 C# / .NET",
    "rb": "💎 Ruby",
    "lua": "🌙 Lua / FiveM",
    "sh": "🐚 Bash / cron",
    "ps": "🪟 PowerShell",
}
LEVEL_ICONS = {"warning": "⚠️", "error": "🚨", "fatal": "💀"}
STATUS_LABELS = {"open": "🔴 открыта", "resolved": "✅ решена", "muted": "🔕 заглушена"}


def esc(value: Any) -> str:
    return html.escape(str(value), quote=False)


def _fmt_dt(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(iso).strftime("%d.%m %H:%M UTC")
    except ValueError:
        return iso


def _stack_excerpt(stack: str, max_lines: int, max_chars: int) -> str:
    """Python-трейсбек читается с конца, остальные (Java, JS, Go) — с начала."""
    lines = [ln.rstrip() for ln in stack.splitlines() if ln.strip()]
    if not lines:
        return ""
    if lines[0].startswith("Traceback"):
        return "\n".join(lines[-max_lines:])[-max_chars:]
    return "\n".join(lines[:max_lines])[:max_chars]


def _panel_link(public_url: str, error_id: int) -> str | None:
    """Ссылка на issue в веб-панели (Telegram не принимает localhost)."""
    if public_url.startswith(("http://", "https://")) and "localhost" not in public_url and "127.0.0.1" not in public_url:
        return f"{public_url}/panel#issue/{error_id}"
    return None


def alert_keyboard(error_id: int, public_url: str = "") -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text="✅ Решено", callback_data=f"err_res:{error_id}"),
            InlineKeyboardButton(text="🔕 Заглушить", callback_data=f"err_mute:{error_id}"),
        ],
        [
            InlineKeyboardButton(text="🙋 Взять себе", callback_data=f"err_take:{error_id}"),
            InlineKeyboardButton(text="📄 Подробнее", callback_data=f"err_view:{error_id}"),
        ],
    ]
    link = _panel_link(public_url, error_id)
    if link:
        rows.append([InlineKeyboardButton(text="🖥 Открыть в панели", url=link)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _issue_meta(err: dict[str, Any], users: int | None = None) -> str:
    """Строка «как в Sentry»: culprit, релиз, окружение, пользователи, регрессии."""
    bits = []
    if err.get("culprit"):
        bits.append(f"📍 <code>{esc(err['culprit'])}</code>")
    tail = []
    if err.get("release_last"):
        first = err.get("release_first")
        tail.append(f"релиз <code>{esc(err['release_last'])}</code>"
                    + (f" (впервые в <code>{esc(first)}</code>)" if first and first != err["release_last"] else ""))
    if err.get("environment"):
        tail.append(f"env <code>{esc(err['environment'])}</code>")
    if users:
        tail.append(f"👤 затронуто: <b>{users}</b>")
    if err.get("regressions"):
        tail.append(f"♻️ регрессий: {err['regressions']}")
    if err.get("assignee"):
        tail.append(f"назначена: <b>{esc(err['assignee'])}</b>")
    if tail:
        bits.append(" · ".join(tail))
    return "\n".join(bits)


def format_error_alert(service: dict[str, Any], result: dict[str, Any]) -> str:
    """Текст оповещения о новой / вернувшейся / повторяющейся ошибке."""
    err = result["error"]
    icon = LEVEL_ICONS.get(err["level"], "🚨")
    if result["is_new"]:
        tag = "🆕 Новая ошибка"
    elif result["reopened"]:
        tag = "♻️ Ошибка вернулась после «решено»"
    elif result.get("spike"):
        tag = f"📈 Всплеск: {result['spike']} событий за последний час"
    else:
        tag = f"🔁 Повторяется: ещё {result['suppressed'] + 1} раз с прошлого оповещения"

    lines = [
        f"{icon} <b>{esc(err['level'].upper())}</b> · {esc(service.get('name', err['service_id']))} "
        f"(<code>{esc(err['service_id'])}</code>)",
        tag,
        f"<pre>{esc(err['message'][:500])}</pre>",
    ]
    excerpt = _stack_excerpt(err["stack"], 8, 1200)
    if excerpt:
        lines.append(f"<pre>{esc(excerpt)}</pre>")
    meta = [f"Всего: <b>{err['count']}</b>", f"Первая: {_fmt_dt(err['first_seen'])}"]
    if err["runtime"]:
        meta.append(f"Среда: <code>{esc(err['runtime'])}</code>")
    lines.append(" · ".join(meta))
    extra = _issue_meta(err)
    if extra:
        lines.append(extra)
    return "\n".join(lines)


async def send_error_alert(
    bot: Bot,
    storage: ErrorStorage,
    service: dict[str, Any],
    result: dict[str, Any],
    admin_ids: frozenset[int],
    public_url: str = "",
) -> dict[str, Any]:
    """Шлёт оповещение клиентам услуги (если их нет — владельцу, затем админам)."""
    sid = service["service_id"]
    recipients = await storage.get_service_clients(sid)
    if not recipients and service.get("owner_chat_id"):
        recipients = [int(service["owner_chat_id"])]
    if not recipients:
        recipients = list(admin_ids)
    recipients = list(dict.fromkeys(recipients))

    text = format_error_alert(service, result)
    kb = alert_keyboard(result["error"]["id"], public_url)
    sent = 0
    failed: list[dict[str, Any]] = []
    for chat_id in recipients:
        try:
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=kb, parse_mode="HTML")
            sent += 1
        except Exception as exc:
            logger.warning("Не удалось отправить ошибку chat_id=%s: %s", chat_id, exc)
            failed.append({"chat_id": chat_id, "error": str(exc)})
    return {"recipients_total": len(recipients), "sent_count": sent, "failed": failed}


def create_errors_router(
    storage: ErrorStorage,
    admin_ids: frozenset[int],
    public_api_url: str,
) -> Router:
    """Экраны «Ошибки» и «Скрипты интеграции» в личном кабинете."""
    router = Router()
    base_url = public_api_url.rstrip("/")

    def is_admin(user_id: int) -> bool:
        return user_id in admin_ids

    def chat_of(cb: CallbackQuery) -> int:
        return cb.message.chat.id if cb.message else cb.from_user.id

    async def accessible(cb: CallbackQuery) -> list[dict[str, Any]]:
        if is_admin(cb.from_user.id):
            return await storage.list_all_services()
        return await storage.get_client_services(chat_of(cb))

    async def service_if_allowed(cb: CallbackQuery, sid: str, owner_only: bool = False) -> dict[str, Any] | None:
        rec = await storage.get_service(sid)
        if rec is None:
            return None
        if is_admin(cb.from_user.id) or rec.get("owner_chat_id") == chat_of(cb):
            return rec
        if not owner_only and chat_of(cb) in await storage.get_service_clients(sid):
            return rec
        return None

    async def show(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup, toast: str | None = None) -> None:
        if cb.message:
            try:
                await cb.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            except TelegramBadRequest as exc:
                if "not modified" not in str(exc):
                    raise
        await cb.answer(toast)

    # --- Ошибки ---

    @router.callback_query(F.data == "lk:errors")
    async def cb_errors_home(callback: CallbackQuery) -> None:
        services = await accessible(callback)
        if not services:
            await callback.answer("У вас пока нет проектов", show_alert=True)
            return
        counts = await storage.count_open([s["service_id"] for s in services])
        rows = [
            [
                InlineKeyboardButton(
                    text=f"{'🔴' if counts.get(s['service_id']) else '🟢'} {s['name']} · {counts.get(s['service_id'], 0)}",
                    callback_data=f"err_srv:{s['service_id']}",
                )
            ]
            for s in services
        ]
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="lk:refresh")])
        await show(
            callback,
            "🐞 <b>Лог ошибок</b>\nВыберите проект (число — открытые ошибки):",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def render_service_errors(
        callback: CallbackQuery, rec: dict[str, Any], closed: bool = False, toast: str | None = None
    ) -> None:
        sid = rec["service_id"]
        items = await storage.list_errors(sid, status="closed" if closed else "open", limit=10)
        title = "📜 Закрытые ошибки" if closed else "🐞 Открытые ошибки"
        text = f"{title} · <b>{esc(rec['name'])}</b> (<code>{esc(sid)}</code>)\n"
        text += "" if items else "\nПусто 🎉" if not closed else "\nПусто."
        rows = [
            [
                InlineKeyboardButton(
                    text=f"#{e['id']} {e['level'].upper()} ×{e['count']} {e['message'][:28]}",
                    callback_data=f"err_view:{e['id']}",
                )
            ]
            for e in items
        ]
        if not closed and items:
            rows.append([InlineKeyboardButton(text="✅ Закрыть все", callback_data=f"err_clear:{sid}")])
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔴 Открытые" if closed else "📜 Закрытые",
                    callback_data=f"err_srv:{sid}" if closed else f"err_hist:{sid}",
                ),
                InlineKeyboardButton(text="⬅️ Назад", callback_data="lk:errors"),
            ]
        )
        await show(callback, text, InlineKeyboardMarkup(inline_keyboard=rows), toast)

    @router.callback_query(F.data.startswith("err_srv:"))
    async def cb_err_service(callback: CallbackQuery) -> None:
        rec = await service_if_allowed(callback, callback.data.split(":", 1)[1])
        if rec is None:
            await callback.answer("Нет доступа", show_alert=True)
            return
        await render_service_errors(callback, rec)

    @router.callback_query(F.data.startswith("err_hist:"))
    async def cb_err_history(callback: CallbackQuery) -> None:
        rec = await service_if_allowed(callback, callback.data.split(":", 1)[1])
        if rec is None:
            await callback.answer("Нет доступа", show_alert=True)
            return
        await render_service_errors(callback, rec, closed=True)

    @router.callback_query(F.data.startswith("err_clear:"))
    async def cb_err_clear(callback: CallbackQuery) -> None:
        rec = await service_if_allowed(callback, callback.data.split(":", 1)[1])
        if rec is None:
            await callback.answer("Нет доступа", show_alert=True)
            return
        n = await storage.resolve_all(rec["service_id"])
        await render_service_errors(callback, rec, toast=f"Закрыто ошибок: {n}")

    async def render_error(callback: CallbackQuery, err: dict[str, Any], toast: str | None = None) -> None:
        try:
            ctx = json.dumps(json.loads(err["context"] or "{}"), ensure_ascii=False, indent=1)
        except ValueError:
            ctx = err["context"]
        parts = [
            f"{LEVEL_ICONS.get(err['level'], '🚨')} <b>#{err['id']} · {esc(err['level'].upper())}</b> · "
            f"<code>{esc(err['service_id'])}</code> · {STATUS_LABELS.get(err['status'], err['status'])}",
            f"<pre>{esc(err['message'][:800])}</pre>",
        ]
        excerpt = _stack_excerpt(err["stack"], 14, 1800)
        if excerpt:
            parts.append(f"<pre>{esc(excerpt)}</pre>")
        if ctx and ctx != "{}":
            parts.append(f"Контекст:\n<pre>{esc(ctx[:500])}</pre>")
        detail = await storage.issue_detail(err["id"])
        meta = _issue_meta(err, (detail or {}).get("users"))
        if meta:
            parts.insert(2, meta)
        parts.append(
            f"Повторов: <b>{err['count']}</b> · первая {_fmt_dt(err['first_seen'])} · "
            f"последняя {_fmt_dt(err['last_seen'])}"
            + (f"\nСреда: <code>{esc(err['runtime'])}</code>" if err["runtime"] else "")
        )
        status_row = (
            [InlineKeyboardButton(text="♻️ Открыть снова", callback_data=f"err_open:{err['id']}")]
            if err["status"] != "open"
            else [
                InlineKeyboardButton(text="✅ Решено", callback_data=f"err_res:{err['id']}"),
                InlineKeyboardButton(text="🔕 Заглушить", callback_data=f"err_mute:{err['id']}"),
            ]
        )
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                status_row,
                [
                    InlineKeyboardButton(text="🙋 Взять себе", callback_data=f"err_take:{err['id']}"),
                    InlineKeyboardButton(text="🕓 События", callback_data=f"err_evs:{err['id']}"),
                ],
                [InlineKeyboardButton(text="📎 Стек файлом", callback_data=f"err_file:{err['id']}")],
                [InlineKeyboardButton(text="⬅️ К списку", callback_data=f"err_srv:{err['service_id']}")],
            ]
        )
        await show(callback, "\n".join(parts), kb, toast)

    async def load_error(callback: CallbackQuery) -> dict[str, Any] | None:
        try:
            err = await storage.get_error(int(callback.data.split(":", 1)[1]))
        except ValueError:
            err = None
        if err is None or await service_if_allowed(callback, err["service_id"]) is None:
            await callback.answer("Ошибка не найдена или нет доступа", show_alert=True)
            return None
        return err

    @router.callback_query(F.data.startswith("err_view:"))
    async def cb_err_view(callback: CallbackQuery) -> None:
        err = await load_error(callback)
        if err:
            await render_error(callback, err)

    async def change_status(callback: CallbackQuery, status: str, toast: str) -> None:
        err = await load_error(callback)
        if err is None:
            return
        updated = await storage.set_error_status(err["id"], status)
        if updated:
            await render_error(callback, updated, toast)
        else:
            await callback.answer("Ошибка не найдена", show_alert=True)

    @router.callback_query(F.data.startswith("err_res:"))
    async def cb_err_resolve(callback: CallbackQuery) -> None:
        await change_status(callback, "resolved", "Отмечено как решённое")

    @router.callback_query(F.data.startswith("err_mute:"))
    async def cb_err_mute(callback: CallbackQuery) -> None:
        await change_status(callback, "muted", "Оповещения по этой ошибке отключены")

    @router.callback_query(F.data.startswith("err_open:"))
    async def cb_err_reopen(callback: CallbackQuery) -> None:
        await change_status(callback, "open", "Ошибка снова открыта")

    @router.callback_query(F.data.startswith("err_take:"))
    async def cb_err_take(callback: CallbackQuery) -> None:
        err = await load_error(callback)
        if not err:
            return
        user = callback.from_user
        name = f"@{user.username}" if user.username else (user.full_name or str(user.id))
        updated = await storage.set_assignee(err["id"], name)
        await storage.add_note(err["id"], name, "взял(а) issue в работу")
        await render_error(callback, updated or err, f"Назначено: {name}")

    @router.callback_query(F.data.startswith("err_evs:"))
    async def cb_err_events(callback: CallbackQuery) -> None:
        err = await load_error(callback)
        if not err:
            return
        evs = await storage.list_events(err["id"], 8)
        lines = [f"🕓 <b>События issue #{err['id']}</b> (последние {len(evs)})"]
        for ev in evs:
            extra = " · ".join(x for x in (ev["release"], ev["environment"], ev["user_id"] and f"👤{ev['user_id']}") if x)
            lines.append(f"• {_fmt_dt(ev['ts'])}" + (f" · {esc(extra)}" if extra else ""))
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=f"err_view:{err['id']}")]])
        await show(callback, "\n".join(lines), kb)

    @router.callback_query(F.data.startswith("err_file:"))
    async def cb_err_file(callback: CallbackQuery) -> None:
        err = await load_error(callback)
        if err is None or not callback.message:
            return
        body = (
            f"[{err['level'].upper()}] {err['message']}\n"
            f"service: {err['service_id']} | runtime: {err['runtime']} | count: {err['count']}\n"
            f"first: {err['first_seen']} | last: {err['last_seen']}\n"
            f"context: {err['context']}\n\n{err['stack'] or '(стек не передан)'}\n"
        )
        await callback.message.answer_document(
            BufferedInputFile(body.encode("utf-8"), filename=f"error_{err['id']}.txt")
        )
        await callback.answer()

    # --- Скрипты интеграции ---

    @router.callback_query(F.data == "lk:snippets")
    async def cb_snippets_home(callback: CallbackQuery) -> None:
        services = await accessible(callback)
        if not is_admin(callback.from_user.id):
            services = [s for s in services if s.get("owner_chat_id") == chat_of(callback)]
        if not services:
            await callback.answer("Сначала создайте свой проект", show_alert=True)
            return
        rows = [
            [InlineKeyboardButton(text=f"📦 {s['name']} ({s['service_id']})", callback_data=f"snip_srv:{s['service_id']}")]
            for s in services
        ]
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="lk:refresh")])
        await show(
            callback,
            "📦 <b>Скрипты интеграции</b>\nВыберите проект — скрипт придёт файлом с уже вставленным API-ключом:",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("snip_srv:"))
    async def cb_snippets_langs(callback: CallbackQuery) -> None:
        sid = callback.data.split(":", 1)[1]
        rec = await service_if_allowed(callback, sid, owner_only=True)
        if rec is None:
            await callback.answer("Нет доступа к ключу этого проекта", show_alert=True)
            return
        buttons = [
            InlineKeyboardButton(text=LANG_LABELS.get(lang, lang), callback_data=f"snip:{sid}:{lang}")
            for lang in LANG_ORDER
        ]
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="lk:snippets")])
        await show(
            callback,
            f"📦 <b>{esc(rec['name'])}</b>\nВыберите язык / платформу.\n"
            "Скрипты ловят необработанные исключения и отправляют их в бота, а также умеют слать статусы.",
            InlineKeyboardMarkup(inline_keyboard=rows),
        )

    @router.callback_query(F.data.startswith("snip:"))
    async def cb_snippet_send(callback: CallbackQuery) -> None:
        _, sid, lang = callback.data.split(":", 2)
        rec = await service_if_allowed(callback, sid, owner_only=True)
        if rec is None or lang not in SNIPPETS or not callback.message:
            await callback.answer("Нет доступа или язык не найден", show_alert=True)
            return
        code = render_snippet(lang, rec["api_key"], base_url)
        caption = (
            f"📦 <b>{esc(SNIPPETS[lang]['title'])}</b>\n"
            f"Проект: <code>{esc(sid)}</code> · API-ключ уже вставлен, не публикуйте файл."
        )
        if lang == "web":
            caption += "\n⚠️ На сайте ключ виден посетителям. При спаме перевыпустите ключ (🔑 Мои API-ключи)."
        await callback.message.answer_document(
            BufferedInputFile(code.encode("utf-8"), filename=SNIPPETS[lang]["file"]),
            caption=caption,
            parse_mode="HTML",
        )
        await callback.answer("Файл отправлен")

    return router
