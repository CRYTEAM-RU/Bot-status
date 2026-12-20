import logging  # Логирование ошибок отправки сообщений
import re  # Валидация slug для service_id
import secrets  # Короткий суффикс при автогенерации service_id
from typing import Any  # Типизация записей и результатов

from aiogram import Bot, F, Router  # Компоненты aiogram v3
from aiogram.filters import Command  # Фильтр команды /start
from aiogram.fsm.context import FSMContext  # Управление состояниями FSM
from aiogram.fsm.state import State, StatesGroup  # Шаги диалогов
from aiogram.types import CallbackQuery, Message  # События сообщений и коллбэков

from config import DEFAULT_PUBLIC_API_URL  # Адрес API по умолчанию
from db import SQLiteStorage  # Хранилище SQLite
from keyboards import (  # Клавиатуры интерфейса
    admin_inline_keyboard,
    cancel_fsm_keyboard,
    client_ai_prompt_keyboard,
    client_keys_keyboard,
    delete_services_keyboard,
    lk_back_keyboard,
    lk_inline_keyboard,
    main_reply_keyboard,
    service_id_step_keyboard,
    service_keys_keyboard,
    service_type_keyboard,
)

logger = logging.getLogger("status_bot.handlers")

TYPE_LABELS: dict[str, str] = {
    "bot": "Telegram-бот",
    "site": "Сайт / Веб",
    "api": "API / Бэкенд",
    "srv": "Сервер / VPS",
}


class ServiceWizardStates(StatesGroup):
    """Единый пошаговый мастер создания услуги (для клиента и админа) + FSM админки."""

    waiting_service_name = State()  # Шаг 2: ввод названия услуги
    waiting_service_id = State()    # Шаг 3: ввод slug или кнопка автогенерации
    waiting_bind_client = State()   # service_id | @username или chat_id
    waiting_unbind_client = State() # service_id | @username или chat_id
    waiting_custom_key = State()    # новый api_key для выбранной услуги
    waiting_status_update = State() # service_id | status | сообщение


def format_client_service(record: dict[str, Any], viewer_chat_id: int | None = None) -> str:
    """Формирует карточку услуги для клиента (показывает API-ключ только владельцу проекта)."""
    status = str(record.get("status", "unknown")).upper()
    name = record.get("name", record.get("service_id", "Услуга"))
    sid = record.get("service_id", "")
    msg = record.get("message") or "Без комментариев"
    updated_at = record.get("updated_at", "")
    is_owner = viewer_chat_id is not None and record.get("owner_chat_id") == viewer_chat_id

    lines = [
        f"📡 <b>{name}</b> (<code>{sid}</code>)",
        f"Статус: <b>{status}</b>",
        f"Детали: {msg}",
        f"Обновлено: <code>{updated_at}</code>",
    ]
    if is_owner and record.get("api_key"):
        lines.append(f"🔑 Ваш API-ключ: <code>{record['api_key']}</code>")
    return "\n".join(lines)


def format_admin_service(record: dict[str, Any]) -> str:
    """Формирует карточку услуги для админа с её сгенерированным API-ключом."""
    status = str(record.get("status", "unknown")).upper()
    name = record.get("name", record.get("service_id", "Услуга"))
    sid = record.get("service_id", "")
    api_key = record.get("api_key", "")
    owner = record.get("owner_chat_id")
    owner_str = f"<code>{owner}</code>" if owner else "админ"
    msg = record.get("message") or "Без комментариев"
    return (
        f"📦 <b>{name}</b> (<code>{sid}</code>) | Владелец: {owner_str}\n"
        f"Статус: <b>{status}</b> | Детали: {msg}\n"
        f"API-ключ: <code>{api_key}</code>"
    )


def build_ai_integration_prompt(record: dict[str, Any], api_base_url: str) -> str:
    """Генерирует готовый промпт для вставки в любой ИИ (Cursor, ChatGPT, Claude)."""
    sid = record["service_id"]
    name = record["name"]
    api_key = record["api_key"]
    base = (api_base_url or DEFAULT_PUBLIC_API_URL).rstrip("/")
    return (
        "🤖 <b>Скопируйте этот промпт и отправьте вашей ИИ (Cursor / Claude / ChatGPT):</b>\n\n"
        f"<code>Интегрируй отправку статусов сервиса «{name}» (service_id: {sid}) в мой проект.\n"
        f"Документация API для ИИ: {base}/llms.txt (OpenAPI: {base}/openapi.json).\n"
        f"Эндпоинт: POST {base}/api/notify\n"
        f"Заголовок авторизации: X-API-Key: {api_key}\n"
        f"Формат JSON: {{\"status\": \"online\", \"message\": \"Сервис запущен\"}} "
        f"(допустимые статусы: online, degraded, maintenance, offline).\n"
        "Добавь асинхронную/неблокирующую отправку статуса при старте приложения, "
        "при критических ошибках (status='offline' или 'degraded') и вынеси API_URL и SERVICE_API_KEY в .env.</code>"
    )


async def broadcast_service_status(
    bot: Bot,
    storage: SQLiteStorage,
    service_id: str,
    status: str,
    message_text: str = "",
    name: str | None = None,
    explicit_chat_ids: list[int] | None = None,
    should_notify: bool = True,
) -> dict[str, Any]:
    """Обновляет статус услуги и рассылает уведомление привязанным клиентам."""
    record = await storage.upsert_service_from_api(
        service_id=service_id,
        status=status,
        message=message_text,
        name=name,
    )
    recipients = explicit_chat_ids if explicit_chat_ids else await storage.get_service_clients(service_id)
    sent_count = 0
    failed: list[dict[str, Any]] = []

    if should_notify:
        formatted = format_client_service(record, viewer_chat_id=None)
        for chat_id in recipients:
            try:
                await bot.send_message(chat_id=chat_id, text=formatted, parse_mode="HTML")
                sent_count += 1
            except Exception as exc:
                logger.warning("Ошибка отправки chat_id=%s: %s", chat_id, exc)
                failed.append({"chat_id": chat_id, "error": str(exc)})

    return {
        "service": record,
        "recipients_total": len(recipients),
        "sent_count": sent_count,
        "failed": failed,
    }


def create_bot_router(
    storage: SQLiteStorage,
    admin_ids: frozenset[int],
    public_api_url: str = DEFAULT_PUBLIC_API_URL,
) -> Router:
    """Регистрирует обработчики команд, кнопок и FSM."""
    router = Router()

    def is_admin(user_id: int | None) -> bool:
        return user_id is not None and user_id in admin_ids

    async def render_client_lk(target: Message | CallbackQuery, chat_id: int) -> None:
        services = await storage.get_client_services(chat_id)
        owned = [s for s in services if s.get("owner_chat_id") == chat_id]

        if not services:
            body = (
                "У вас пока нет подключённых проектов.\n"
                "Нажмите <b>«➕ Подключить проект»</b>, чтобы за 3 шага создать сервис, "
                "получить API-ключ и готовый промпт для ИИ-интеграции."
            )
        else:
            body = "\n\n".join(format_client_service(s, viewer_chat_id=chat_id) for s in services)

        text = f"👤 <b>Личный кабинет — Мои услуги</b>\n\n{body}"
        kb = lk_inline_keyboard(has_owned_services=bool(owned))
        if isinstance(target, CallbackQuery) and target.message:
            await target.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
            await target.answer()
        elif isinstance(target, Message):
            await target.answer(text, reply_markup=kb, parse_mode="HTML")

    async def render_admin(target: Message | CallbackQuery, user_id: int) -> None:
        if not is_admin(user_id):
            deny = "⛔ Доступ запрещён. Укажите ваш Telegram ID в ADMIN_IDS (.env)."
            if isinstance(target, CallbackQuery):
                await target.answer(deny, show_alert=True)
            else:
                await target.answer(deny)
            return

        stats = await storage.get_stats()
        text = (
            "🛠 <b>Админ-панель (общая база услуг)</b>\n"
            f"Услуг: <b>{stats['services_count']}</b> | "
            f"Привязок: <b>{stats['links_count']}</b> | "
            f"Клиентов с услугами: <b>{stats['clients_count']}</b>\n\n"
            "Выберите действие:"
        )
        if isinstance(target, CallbackQuery) and target.message:
            await target.message.edit_text(text, reply_markup=admin_inline_keyboard(), parse_mode="HTML")
            await target.answer()
        elif isinstance(target, Message):
            await target.answer(text, reply_markup=admin_inline_keyboard(), parse_mode="HTML")

    async def start_service_wizard(target: Message | CallbackQuery, state: FSMContext, scope: str) -> None:
        """Запускает 3-шаговый мастер создания услуги для клиента (cli) или админа (adm)."""
        await state.clear()
        await state.update_data(wizard_scope=scope)
        text = (
            "➕ <b>Мастер подключения услуги (шаг 1 из 3)</b>\n\n"
            "Выберите тип вашего сервиса для контроля в Telegram:"
        )
        if isinstance(target, CallbackQuery) and target.message:
            await target.message.edit_text(text, reply_markup=service_type_keyboard(scope), parse_mode="HTML")
            await target.answer()
        elif isinstance(target, Message):
            await target.answer(text, reply_markup=service_type_keyboard(scope), parse_mode="HTML")

    @router.message(Command("start"))
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        uid = message.from_user.id if message.from_user else message.chat.id
        username = message.from_user.username if message.from_user else None
        await storage.register_user(chat_id=message.chat.id, username=username)
        await message.answer(
            "Привет! Вы можете подключить свои проекты для мониторинга в Telegram "
            "или следить за услугами, привязанными администратором.",
            reply_markup=main_reply_keyboard(is_admin(uid)),
            parse_mode="HTML",
        )

    @router.message(F.text == "👤 Мои услуги")
    async def btn_my_services(message: Message, state: FSMContext) -> None:
        await state.clear()
        username = message.from_user.username if message.from_user else None
        await storage.register_user(chat_id=message.chat.id, username=username)
        await render_client_lk(message, message.chat.id)

    @router.message(F.text == "➕ Подключить проект")
    async def btn_connect_project(message: Message, state: FSMContext) -> None:
        username = message.from_user.username if message.from_user else None
        await storage.register_user(chat_id=message.chat.id, username=username)
        await start_service_wizard(message, state, scope="cli")

    @router.message(F.text == "🛠 База услуг и админка")
    async def btn_admin(message: Message, state: FSMContext) -> None:
        await state.clear()
        uid = message.from_user.id if message.from_user else message.chat.id
        await render_admin(message, uid)

    @router.callback_query(F.data == "fsm:cancel")
    async def cb_fsm_cancel(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        if callback.message:
            await callback.message.edit_text("❌ Действие отменено.")
        await callback.answer()

    @router.callback_query(F.data == "lk:refresh")
    async def cb_lk_refresh(callback: CallbackQuery) -> None:
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        await render_client_lk(callback, chat_id)

    @router.callback_query(F.data == "lk:profile")
    async def cb_lk_profile(callback: CallbackQuery) -> None:
        """Отправляет клиенту сообщение с его chat_id и @username (для удобного копирования)."""
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        raw_username = callback.from_user.username
        await storage.register_user(chat_id=chat_id, username=raw_username)

        username_line = f"@{raw_username}" if raw_username else "не установлен в Telegram"
        text = (
            "🆔 <b>Ваши данные для привязки услуг:</b>\n\n"
            f"• <b>Telegram ID:</b> <code>{chat_id}</code>\n"
            f"• <b>Username:</b> <code>{username_line}</code>\n\n"
            "Нажмите на значение выше, чтобы скопировать и отправить администратору."
        )
        if callback.message:
            await callback.message.edit_text(text, reply_markup=lk_back_keyboard(), parse_mode="HTML")
        await callback.answer()

    # --- Управление личными проектами клиента (Промпт для ИИ, ключи, удаление) ---

    @router.callback_query(F.data == "cli:add_srv")
    async def cb_cli_add_srv(callback: CallbackQuery, state: FSMContext) -> None:
        await start_service_wizard(callback, state, scope="cli")

    @router.callback_query(F.data == "cli:ai_prompt_list")
    async def cb_cli_ai_list(callback: CallbackQuery) -> None:
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        services = await storage.get_client_services(chat_id)
        owned = [s for s in services if s.get("owner_chat_id") == chat_id]
        if not owned:
            await callback.answer("Сначала создайте свой проект", show_alert=True)
            return
        if callback.message:
            await callback.message.edit_text(
                "🤖 Выберите проект, чтобы получить готовый промпт для ИИ-интеграции:",
                reply_markup=client_ai_prompt_keyboard(owned),
            )
        await callback.answer()

    @router.callback_query(F.data.startswith("cli_ai:"))
    async def cb_cli_ai_show(callback: CallbackQuery) -> None:
        sid = callback.data.split(":", 1)[1]
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        rec = await storage.get_service(sid)
        if not rec or rec.get("owner_chat_id") != chat_id:
            await callback.answer("Проект не найден или нет доступа", show_alert=True)
            return
        if callback.message:
            await callback.message.edit_text(
                build_ai_integration_prompt(rec, public_api_url),
                reply_markup=lk_back_keyboard(),
                parse_mode="HTML",
            )
        await callback.answer()

    @router.callback_query(F.data == "cli:my_keys")
    async def cb_cli_my_keys(callback: CallbackQuery) -> None:
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        services = await storage.get_client_services(chat_id)
        owned = [s for s in services if s.get("owner_chat_id") == chat_id]
        if not owned:
            await callback.answer("У вас нет собственных проектов", show_alert=True)
            return
        text = "🔑 <b>Управление вашими проектами и API-ключами:</b>\n\n" + "\n\n".join(
            format_client_service(s, viewer_chat_id=chat_id) for s in owned
        )
        if callback.message:
            await callback.message.edit_text(text, reply_markup=client_keys_keyboard(owned), parse_mode="HTML")
        await callback.answer()

    @router.callback_query(F.data.startswith("cli_rot:"))
    async def cb_cli_rotate_key(callback: CallbackQuery) -> None:
        sid = callback.data.split(":", 1)[1]
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        rec = await storage.get_service(sid)
        if not rec or rec.get("owner_chat_id") != chat_id:
            await callback.answer("Нет доступа к этому проекту", show_alert=True)
            return
        updated = await storage.rotate_service_api_key(sid)
        await callback.answer("Новый API-ключ сгенерирован", show_alert=True)
        if callback.message and updated:
            await callback.message.edit_text(
                f"🔁 Ключ для <code>{sid}</code> обновлён:\n<code>{updated['api_key']}</code>",
                reply_markup=lk_back_keyboard(),
                parse_mode="HTML",
            )

    @router.callback_query(F.data.startswith("cli_del:"))
    async def cb_cli_delete_service(callback: CallbackQuery) -> None:
        sid = callback.data.split(":", 1)[1]
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id
        rec = await storage.get_service(sid)
        if not rec or rec.get("owner_chat_id") != chat_id:
            await callback.answer("Нет доступа к этому проекту", show_alert=True)
            return
        await storage.delete_service(sid)
        await callback.answer("Проект удалён", show_alert=True)
        await render_client_lk(callback, chat_id)

    # --- Единый 3-шаговый мастер создания услуги (клиент + админ) ---

    @router.callback_query(F.data == "adm:add_srv")
    async def cb_adm_add_srv(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        await start_service_wizard(callback, state, scope="adm")

    @router.callback_query(F.data.startswith("srv_type:"))
    async def cb_srv_choose_type(callback: CallbackQuery, state: FSMContext) -> None:
        _, scope, srv_prefix = callback.data.split(":", 2)
        if scope == "adm" and not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return

        label = TYPE_LABELS.get(srv_prefix, "Сервис")
        await state.set_state(ServiceWizardStates.waiting_service_name)
        await state.update_data(wizard_scope=scope, srv_prefix=srv_prefix, srv_type_label=label)
        if callback.message:
            await callback.message.edit_text(
                f"➕ <b>Подключение услуги (шаг 2 из 3)</b>\n"
                f"Тип: <b>{label}</b>\n\n"
                "Отправьте понятное <b>название проекта</b>\n"
                "(например: <code>Бот поддержки клиентов</code> или <code>Основной сайт</code>):",
                reply_markup=cancel_fsm_keyboard(),
                parse_mode="HTML",
            )
        await callback.answer()

    @router.message(ServiceWizardStates.waiting_service_name)
    async def fsm_srv_name(message: Message, state: FSMContext) -> None:
        name = (message.text or "").strip()
        if not name:
            await message.answer("Название не может быть пустым. Введите название проекта:")
            return

        data = await state.get_data()
        prefix = data.get("srv_prefix", "svc")
        await state.update_data(srv_name=name)
        await state.set_state(ServiceWizardStates.waiting_service_id)
        await message.answer(
            f"➕ <b>Подключение услуги (шаг 3 из 3)</b>\n"
            f"Название: <b>{name}</b>\n\n"
            f"Нажмите кнопку ниже для автогенерации ID (вида <code>{prefix}_xxxxxx</code>) "
            "или отправьте свой латинский <code>service_id</code>.\n"
            "<i>API-ключ для интеграции сгенерируется автоматически.</i>",
            reply_markup=service_id_step_keyboard(),
            parse_mode="HTML",
        )

    @router.callback_query(ServiceWizardStates.waiting_service_id, F.data == "srv_id:auto")
    async def cb_srv_id_auto(callback: CallbackQuery, state: FSMContext) -> None:
        data = await state.get_data()
        scope = data.get("wizard_scope", "cli")
        prefix = data.get("srv_prefix", "svc")
        name = data.get("srv_name", "Услуга")
        auto_id = f"{prefix}_{secrets.token_hex(3)}"
        chat_id = callback.message.chat.id if callback.message else callback.from_user.id

        is_client = scope == "cli"
        rec = await storage.create_service(
            service_id=auto_id,
            name=name,
            owner_chat_id=chat_id if is_client else None,
            auto_bind_owner=is_client,
        )
        await state.clear()

        if callback.message:
            if is_client:
                await callback.message.edit_text(
                    f"✅ <b>Проект подключён!</b>\n\n"
                    f"{format_client_service(rec, viewer_chat_id=chat_id)}\n\n"
                    f"{build_ai_integration_prompt(rec, public_api_url)}",
                    reply_markup=lk_back_keyboard(),
                    parse_mode="HTML",
                )
            else:
                await callback.message.edit_text(
                    f"✅ <b>Услуга создана в общей базе!</b>\n\n{format_admin_service(rec)}",
                    reply_markup=admin_inline_keyboard(),
                    parse_mode="HTML",
                )
        await callback.answer("Готово!")

    @router.message(ServiceWizardStates.waiting_service_id)
    async def fsm_srv_custom_id(message: Message, state: FSMContext) -> None:
        custom_id = (message.text or "").strip().lower()
        if not re.fullmatch(r"[a-z0-9_-]{2,48}", custom_id):
            await message.answer(
                "Допустимы только латинские буквы, цифры, <code>_</code> и <code>-</code> (2–48 символов), "
                "либо нажмите кнопку автогенерации.",
                reply_markup=service_id_step_keyboard(),
                parse_mode="HTML",
            )
            return

        data = await state.get_data()
        scope = data.get("wizard_scope", "cli")
        name = data.get("srv_name", custom_id)
        is_client = scope == "cli"

        try:
            rec = await storage.create_service(
                service_id=custom_id,
                name=name,
                owner_chat_id=message.chat.id if is_client else None,
                auto_bind_owner=is_client,
            )
        except Exception:
            await message.answer(
                f"Услуга с ID <code>{custom_id}</code> уже занята. Введите другой ID или нажмите автогенерацию.",
                reply_markup=service_id_step_keyboard(),
                parse_mode="HTML",
            )
            return

        await state.clear()
        if is_client:
            await message.answer(
                f"✅ <b>Проект подключён!</b>\n\n"
                f"{format_client_service(rec, viewer_chat_id=message.chat.id)}\n\n"
                f"{build_ai_integration_prompt(rec, public_api_url)}",
                reply_markup=lk_back_keyboard(),
                parse_mode="HTML",
            )
        else:
            await message.answer(
                f"✅ <b>Услуга создана в общей базе!</b>\n\n{format_admin_service(rec)}",
                reply_markup=admin_inline_keyboard(),
                parse_mode="HTML",
            )

    # --- Раздел админ-панели ---

    @router.callback_query(F.data == "adm:back")
    async def cb_adm_back(callback: CallbackQuery) -> None:
        await render_admin(callback, callback.from_user.id)

    @router.callback_query(F.data == "adm:stats")
    async def cb_adm_stats(callback: CallbackQuery) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        stats = await storage.get_stats()
        text = (
            "📊 <b>Статистика</b>\n"
            f"• Услуг в общей базе: <b>{stats['services_count']}</b>\n"
            f"• Активных привязок: <b>{stats['links_count']}</b>\n"
            f"• Клиентов с услугами: <b>{stats['clients_count']}</b>"
        )
        if callback.message:
            await callback.message.edit_text(text, reply_markup=admin_inline_keyboard(), parse_mode="HTML")
        await callback.answer()

    @router.callback_query(F.data == "adm:catalog")
    async def cb_adm_catalog(callback: CallbackQuery) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        services = await storage.list_all_services()
        if not services:
            await callback.answer("Общая база услуг пуста", show_alert=True)
            return
        text = "📦 <b>Общая база услуг:</b>\n\n" + "\n\n".join(format_admin_service(s) for s in services)
        if callback.message:
            await callback.message.edit_text(text, reply_markup=admin_inline_keyboard(), parse_mode="HTML")
        await callback.answer()

    @router.callback_query(F.data == "adm:bind")
    async def cb_adm_bind(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        await state.set_state(ServiceWizardStates.waiting_bind_client)
        if callback.message:
            await callback.message.answer(
                "Введите <code>service_id | @username или chat_id</code>\n"
                "Пример: <code>bot_a1b2c3 | @ivan_client</code> или <code>bot_a1b2c3 | 123456789</code>",
                reply_markup=cancel_fsm_keyboard(),
                parse_mode="HTML",
            )
        await callback.answer()

    @router.message(ServiceWizardStates.waiting_bind_client)
    async def fsm_bind_client(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id if message.from_user else None):
            await state.clear()
            return
        parts = [p.strip() for p in (message.text or "").split("|", 1)]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            await message.answer("Формат: <code>service_id | @username или chat_id</code>", parse_mode="HTML")
            return
        sid, ident = parts[0], parts[1]
        if await storage.get_service(sid) is None:
            await message.answer(f"Услуга <code>{sid}</code> не найдена в общей базе.", parse_mode="HTML")
            return
        target_chat_id = await storage.resolve_chat_id(ident)
        if target_chat_id is None:
            await message.answer(
                "Пользователь с таким <code>@username</code> ещё не запускал бота. Передайте числовой <code>chat_id</code>.",
                parse_mode="HTML",
            )
            return
        added = await storage.assign_service_to_client(service_id=sid, chat_id=target_chat_id)
        await state.clear()
        await message.answer(
            f"🔗 Услуга <code>{sid}</code> привязана к клиенту <code>{target_chat_id}</code>."
            if added
            else f"ℹ️ Услуга <code>{sid}</code> уже была привязана к <code>{target_chat_id}</code>.",
            parse_mode="HTML",
        )

    @router.callback_query(F.data == "adm:unbind")
    async def cb_adm_unbind(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        await state.set_state(ServiceWizardStates.waiting_unbind_client)
        if callback.message:
            await callback.message.answer(
                "Введите <code>service_id | @username или chat_id</code> для отвязки.",
                reply_markup=cancel_fsm_keyboard(),
                parse_mode="HTML",
            )
        await callback.answer()

    @router.message(ServiceWizardStates.waiting_unbind_client)
    async def fsm_unbind_client(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id if message.from_user else None):
            await state.clear()
            return
        parts = [p.strip() for p in (message.text or "").split("|", 1)]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            await message.answer("Формат: <code>service_id | @username или chat_id</code>", parse_mode="HTML")
            return
        sid, ident = parts[0], parts[1]
        target_chat_id = await storage.resolve_chat_id(ident)
        if target_chat_id is None:
            await message.answer("Пользователь не найден.")
            return
        removed = await storage.unassign_service_from_client(service_id=sid, chat_id=target_chat_id)
        await state.clear()
        await message.answer(
            f"🔓 Привязка <code>{sid}</code> -> <code>{target_chat_id}</code> снята."
            if removed
            else "ℹ️ Такой привязки не существовало.",
            parse_mode="HTML",
        )

    @router.callback_query(F.data == "adm:keys")
    async def cb_adm_keys(callback: CallbackQuery) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        services = await storage.list_all_services()
        if not services:
            await callback.answer("Нет услуг", show_alert=True)
            return
        text = "🔑 <b>API-ключи услуг:</b>\n\n" + "\n\n".join(format_admin_service(s) for s in services)
        if callback.message:
            await callback.message.edit_text(text, reply_markup=service_keys_keyboard(services), parse_mode="HTML")
        await callback.answer()

    @router.callback_query(F.data.startswith("key_rot:"))
    async def cb_rotate_key(callback: CallbackQuery) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        sid = callback.data.split(":", 1)[1]
        updated = await storage.rotate_service_api_key(sid)
        services = await storage.list_all_services()
        if callback.message:
            text = (
                f"🔁 Новый ключ для <code>{sid}</code>:\n<code>{updated['api_key']}</code>\n\n"
                if updated
                else "Услуга не найдена.\n\n"
            ) + "\n\n".join(format_admin_service(s) for s in services)
            await callback.message.edit_text(text, reply_markup=service_keys_keyboard(services), parse_mode="HTML")
        await callback.answer("Ключ перевыпущен", show_alert=True)

    @router.callback_query(F.data.startswith("key_set:"))
    async def cb_set_custom_key(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        sid = callback.data.split(":", 1)[1]
        await state.set_state(ServiceWizardStates.waiting_custom_key)
        await state.update_data(target_service_id=sid)
        if callback.message:
            await callback.message.answer(
                f"Введите новый API-ключ для услуги <code>{sid}</code>:",
                reply_markup=cancel_fsm_keyboard(),
                parse_mode="HTML",
            )
        await callback.answer()

    @router.message(ServiceWizardStates.waiting_custom_key)
    async def fsm_custom_key(message: Message, state: FSMContext) -> None:
        if not is_admin(message.from_user.id if message.from_user else None):
            await state.clear()
            return
        data = await state.get_data()
        sid = str(data.get("target_service_id", ""))
        new_key = (message.text or "").strip()
        if not new_key:
            await message.answer("Ключ не может быть пустым.")
            return
        try:
            updated = await storage.set_custom_service_api_key(sid, new_key)
        except Exception as exc:
            await message.answer(f"Не удалось сохранить ключ: <code>{exc}</code>", parse_mode="HTML")
            return
        await state.clear()
        if updated:
            await message.answer(f"✅ Ключ сохранён:\n\n{format_admin_service(updated)}", parse_mode="HTML")

    @router.callback_query(F.data == "adm:set_status")
    async def cb_adm_set_status(callback: CallbackQuery, state: FSMContext) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        await state.set_state(ServiceWizardStates.waiting_status_update)
        if callback.message:
            await callback.message.answer(
                "Введите <code>service_id | status | сообщение</code>\n"
                "Пример: <code>site_a1b2c3 | online | Все системы работают</code>",
                reply_markup=cancel_fsm_keyboard(),
                parse_mode="HTML",
            )
        await callback.answer()

    @router.message(ServiceWizardStates.waiting_status_update)
    async def fsm_set_status(message: Message, state: FSMContext, bot: Bot) -> None:
        if not is_admin(message.from_user.id if message.from_user else None):
            await state.clear()
            return
        parts = [p.strip() for p in (message.text or "").split("|", 2)]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            await message.answer("Формат: <code>service_id | status | сообщение</code>", parse_mode="HTML")
            return
        try:
            res = await broadcast_service_status(
                bot=bot,
                storage=storage,
                service_id=parts[0],
                status=parts[1],
                message_text=parts[2] if len(parts) > 2 else "",
                should_notify=True,
            )
        except KeyError:
            await message.answer(f"Услуга <code>{parts[0]}</code> не найдена.", parse_mode="HTML")
            return
        await state.clear()
        await message.answer(
            f"📢 Отправлено привязанным клиентам: <b>{res['sent_count']}</b> из <b>{res['recipients_total']}</b>.\n\n"
            f"{format_client_service(res['service'])}",
            parse_mode="HTML",
        )

    @router.callback_query(F.data == "adm:del_list")
    async def cb_adm_del_list(callback: CallbackQuery) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        services = await storage.list_all_services()
        if not services:
            await callback.answer("База пуста", show_alert=True)
            return
        if callback.message:
            await callback.message.edit_text("Выберите услугу для удаления:", reply_markup=delete_services_keyboard(services))
        await callback.answer()

    @router.callback_query(F.data.startswith("adm_del:"))
    async def cb_adm_delete(callback: CallbackQuery) -> None:
        if not is_admin(callback.from_user.id):
            await callback.answer("Нет прав", show_alert=True)
            return
        sid = callback.data.split(":", 1)[1]
        deleted = await storage.delete_service(sid)
        await callback.answer("Удалено" if deleted else "Не найдено", show_alert=True)
        await render_admin(callback, callback.from_user.id)

    return router