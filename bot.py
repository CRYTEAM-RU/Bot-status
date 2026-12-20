import asyncio  # Асинхронный запуск бота и HTTP-сервера
from datetime import datetime, timezone  # Метки времени в UTC ISO-формате
import logging  # Логирование работы бота и API
import os  # Переменные окружения
from pathlib import Path  # Работа с путями
from typing import Any  # Типизация структур данных

from aiohttp import web  # HTTP-сервер для API, OpenAPI схемы и Swagger UI
from aiogram import Bot, Dispatcher, F, Router  # Классы Telegram-бота и фильтры кнопок
from aiogram.filters import Command, CommandObject  # Команды и аргументы команд
from aiogram.fsm.context import FSMContext  # Состояния для пошагового ввода через кнопки
from aiogram.fsm.state import State, StatesGroup  # Описание шагов FSM
from aiogram.fsm.storage.memory import MemoryStorage  # Хранилище состояний FSM в памяти
from aiogram.types import (  # Типы сообщений и клавиатур
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv  # Загрузка .env
import aiosqlite  # Асинхронная работа с SQLite

# Загружаем переменные из .env
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("status_bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_SECRET_KEY = os.getenv("API_SECRET_KEY", "").strip()
API_HOST = os.getenv("API_HOST", "0.0.0.0").strip()
API_PORT = int(os.getenv("API_PORT", "8080"))
DB_PATH = Path(os.getenv("DB_PATH", "services_status.db"))

# Парсим список ID администраторов из .env
ADMIN_IDS: set[int] = {
    int(item.strip())
    for item in os.getenv("ADMIN_IDS", "").split(",")
    if item.strip().isdigit()
}

if not BOT_TOKEN:
    raise RuntimeError("Не задан BOT_TOKEN в .env")
if not API_SECRET_KEY:
    raise RuntimeError("Не задан API_SECRET_KEY в .env")


def is_admin(user_id: int | None) -> bool:
    """Проверяет, входит ли пользователь в список администраторов."""
    return user_id is not None and user_id in ADMIN_IDS


class AdminStates(StatesGroup):
    """Состояния для управления услугами и статусами через кнопки админ-панели."""

    waiting_new_service = State()  # Ожидание ввода: service_id | Название
    waiting_status_update = State()  # Ожидание ввода: service_id | status | сообщение


class SQLiteStorage:
    """Хранилище услуг, подписок и логов статусов на базе SQLite."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._lock = asyncio.Lock()

    async def init_db(self) -> None:
        """Создаёт таблицы в SQLite при первом запуске."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS services (
                        service_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'unknown',
                        message TEXT NOT NULL DEFAULT '',
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                await db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS subscriptions (
                        chat_id INTEGER NOT NULL,
                        service_id TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        PRIMARY KEY (chat_id, service_id)
                    )
                    """
                )
                await db.commit()

    async def upsert_service(
        self,
        service_id: str,
        name: str | None = None,
        status: str | None = None,
        message: str | None = None,
    ) -> dict[str, Any]:
        """Создаёт услугу или обновляет её название, статус и текст оповещения."""
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "SELECT * FROM services WHERE service_id = ?",
                    (service_id,),
                )
                row = await cur.fetchone()

                if row is None:
                    final_name = (name or service_id).strip()
                    final_status = (status or "unknown").strip()
                    final_message = (message if message is not None else "Услуга зарегистрирована").strip()
                    await db.execute(
                        """
                        INSERT INTO services (service_id, name, status, message, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (service_id, final_name, final_status, final_message, now_iso),
                    )
                else:
                    final_name = name.strip() if name else row["name"]
                    final_status = status.strip() if status else row["status"]
                    final_message = message.strip() if message is not None else row["message"]
                    await db.execute(
                        """
                        UPDATE services
                        SET name = ?, status = ?, message = ?, updated_at = ?
                        WHERE service_id = ?
                        """,
                        (final_name, final_status, final_message, now_iso, service_id),
                    )
                await db.commit()

                cur2 = await db.execute(
                    "SELECT * FROM services WHERE service_id = ?",
                    (service_id,),
                )
                updated_row = await cur2.fetchone()
                return dict(updated_row)

    async def get_service(self, service_id: str) -> dict[str, Any] | None:
        """Возвращает запись об услуге или None."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    "SELECT * FROM services WHERE service_id = ?",
                    (service_id,),
                )
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_services(self) -> list[dict[str, Any]]:
        """Возвращает все услуги, отсортированные по service_id."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute("SELECT * FROM services ORDER BY service_id ASC")
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def delete_service(self, service_id: str) -> bool:
        """Удаляет услугу и её подписки."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute("DELETE FROM services WHERE service_id = ?", (service_id,))
                await db.execute("DELETE FROM subscriptions WHERE service_id = ?", (service_id,))
                await db.commit()
                return cur.rowcount > 0

    async def subscribe(self, chat_id: int, service_id: str) -> bool:
        """Подписывает chat_id на услугу. Возвращает True, если подписка новая."""
        now_iso = datetime.now(timezone.utc).isoformat()
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    """
                    INSERT OR IGNORE INTO subscriptions (chat_id, service_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (chat_id, service_id, now_iso),
                )
                await db.commit()
                return cur.rowcount > 0

    async def unsubscribe(self, chat_id: int, service_id: str) -> bool:
        """Отписывает chat_id от услуги. Возвращает True, если подписка существовала."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "DELETE FROM subscriptions WHERE chat_id = ? AND service_id = ?",
                    (chat_id, service_id),
                )
                await db.commit()
                return cur.rowcount > 0

    async def get_user_subscriptions(self, chat_id: int) -> list[dict[str, Any]]:
        """Возвращает услуги, на которые подписан пользователь, с их текущим статусом."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                db.row_factory = aiosqlite.Row
                cur = await db.execute(
                    """
                    SELECT
                        sub.service_id AS service_id,
                        COALESCE(srv.name, sub.service_id) AS name,
                        COALESCE(srv.status, 'unknown') AS status,
                        COALESCE(srv.message, '') AS message,
                        COALESCE(srv.updated_at, sub.created_at) AS updated_at
                    FROM subscriptions AS sub
                    LEFT JOIN services AS srv ON sub.service_id = srv.service_id
                    WHERE sub.chat_id = ?
                    ORDER BY sub.service_id ASC
                    """,
                    (chat_id,),
                )
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def get_subscribers(self, service_id: str) -> list[int]:
        """Возвращает список chat_id подписчиков конкретной услуги."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "SELECT chat_id FROM subscriptions WHERE service_id = ? ORDER BY chat_id ASC",
                    (service_id,),
                )
                rows = await cur.fetchall()
                return [int(r[0]) for r in rows]

    async def get_stats(self) -> dict[str, int]:
        """Возвращает краткую статистику для админ-панели."""
        async with self._lock:
            async with aiosqlite.connect(self.db_path) as db:
                cur_srv = await db.execute("SELECT COUNT(*) FROM services")
                srv_count = (await cur_srv.fetchone())[0]

                cur_sub = await db.execute("SELECT COUNT(*) FROM subscriptions")
                sub_count = (await cur_sub.fetchone())[0]

                cur_usr = await db.execute("SELECT COUNT(DISTINCT chat_id) FROM subscriptions")
                usr_count = (await cur_usr.fetchone())[0]

                return {
                    "services_count": int(srv_count),
                    "subscriptions_count": int(sub_count),
                    "unique_clients_count": int(usr_count),
                }


storage = SQLiteStorage(DB_PATH)
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
router = Router()
dp.include_router(router)


# --- Клавиатуры для управления кнопками ---


def main_reply_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    """Нижнее меню кнопок: ЛК клиента, каталог услуг и админ-панель для админов."""
    rows = [
        [KeyboardButton(text="👤 Личный кабинет"), KeyboardButton(text="📡 Все услуги")],
    ]
    if is_admin(user_id):
        rows.append([KeyboardButton(text="🛠 Админ-панель")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def lk_inline_keyboard() -> InlineKeyboardMarkup:
    """Инлайн-меню Личного кабинета."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Мои подписки", callback_data="lk:subs"),
                InlineKeyboardButton(text="➕ Подписаться", callback_data="lk:catalog"),
            ],
            [
                InlineKeyboardButton(text="➖ Отписаться", callback_data="lk:unsub_list"),
                InlineKeyboardButton(text="🆔 Мой chat_id", callback_data="lk:myid"),
            ],
        ]
    )


def admin_inline_keyboard() -> InlineKeyboardMarkup:
    """Инлайн-меню Админ-панели."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ Добавить услугу", callback_data="adm:add_srv"),
                InlineKeyboardButton(text="📢 Изменить статус / Разослать", callback_data="adm:set_status"),
            ],
            [
                InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
                InlineKeyboardButton(text="🗑 Удалить услугу", callback_data="adm:del_list"),
            ],
        ]
    )


def format_status_text(record: dict[str, Any]) -> str:
    """Форматирует карточку статуса услуги."""
    status = str(record.get("status", "unknown")).upper()
    name = record.get("name", record.get("service_id", "Услуга"))
    service_id = record.get("service_id", "")
    msg = record.get("message") or "Без комментариев"
    updated_at = record.get("updated_at", "")

    lines = [
        f"📡 <b>{name}</b> (<code>{service_id}</code>)",
        f"Статус: <b>{status}</b>",
        f"Детали: {msg}",
    ]
    if updated_at:
        lines.append(f"Обновлено: <code>{updated_at}</code>")
    return "\n".join(lines)


async def send_lk_panel(target: Message | CallbackQuery, chat_id: int) -> None:
    """Рендерит экран Личного кабинета клиента."""
    subs = await storage.get_user_subscriptions(chat_id)
    text = (
        f"👤 <b>Личный кабинет</b>\n"
        f"Ваш <code>chat_id</code>: <code>{chat_id}</code>\n"
        f"Активных подписок: <b>{len(subs)}</b>\n\n"
        "Выберите действие кнопками ниже:"
    )
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=lk_inline_keyboard(), parse_mode="HTML")
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=lk_inline_keyboard(), parse_mode="HTML")


async def send_admin_panel(target: Message | CallbackQuery, user_id: int) -> None:
    """Рендерит экран Админ-панели (только для ADMIN_IDS)."""
    if not is_admin(user_id):
        msg_text = "⛔ Доступ к админ-панели запрещён. Укажите ваш Telegram ID в ADMIN_IDS (.env)."
        if isinstance(target, CallbackQuery):
            await target.answer(msg_text, show_alert=True)
        else:
            await target.answer(msg_text)
        return

    stats = await storage.get_stats()
    text = (
        "🛠 <b>Админ-панель</b>\n"
        f"Услуг в БД: <b>{stats['services_count']}</b> | "
        f"Подписок: <b>{stats['subscriptions_count']}</b> | "
        f"Клиентов: <b>{stats['unique_clients_count']}</b>\n\n"
        "Выберите действие:"
    )
    if isinstance(target, CallbackQuery) and target.message:
        await target.message.edit_text(text, reply_markup=admin_inline_keyboard(), parse_mode="HTML")
        await target.answer()
    elif isinstance(target, Message):
        await target.answer(text, reply_markup=admin_inline_keyboard(), parse_mode="HTML")


async def broadcast_service_status(
    service_id: str,
    status: str,
    message_text: str = "",
    name: str | None = None,
    explicit_chat_ids: list[int] | None = None,
    should_notify: bool = True,
) -> dict[str, Any]:
    """Обновляет статус услуги в SQLite и отправляет уведомления подписчикам."""
    record = await storage.upsert_service(
        service_id=service_id,
        name=name,
        status=status,
        message=message_text,
    )
    recipients = explicit_chat_ids if explicit_chat_ids else await storage.get_subscribers(service_id)
    sent_count = 0
    failed: list[dict[str, Any]] = []

    if should_notify:
        formatted = format_status_text(record)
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


# --- Команды и обработчики кнопок ---


@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext) -> None:
    """Запускает главное меню с кнопками."""
    await state.clear()
    uid = message.from_user.id if message.from_user else message.chat.id
    await message.answer(
        "Привет! Управлять оповещениями можно <b>кнопками меню</b> или командами.\n"
        "Доступны: <b>Личный кабинет</b>, список услуг и <b>Админ-панель</b>.",
        reply_markup=main_reply_keyboard(uid),
        parse_mode="HTML",
    )


@router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    """Показывает chat_id текущего чата."""
    await message.answer(f"Ваш <code>chat_id</code>: <code>{message.chat.id}</code>", parse_mode="HTML")


@router.message(Command("subscribe"))
async def cmd_subscribe(message: Message, command: CommandObject) -> None:
    """Команда подписки на услугу: /subscribe <service_id>."""
    service_id = (command.args or "").strip()
    if not service_id:
        await message.answer("Формат: <code>/subscribe service_id</code>", parse_mode="HTML")
        return
    is_new = await storage.subscribe(message.chat.id, service_id)
    await message.answer(
        f"✅ Подписка на <code>{service_id}</code> оформлена." if is_new else f"ℹ️ Уже подписаны на <code>{service_id}</code>.",
        parse_mode="HTML",
    )


@router.message(Command("unsubscribe"))
async def cmd_unsubscribe(message: Message, command: CommandObject) -> None:
    """Команда отписки от услуги: /unsubscribe <service_id>."""
    service_id = (command.args or "").strip()
    if not service_id:
        await message.answer("Формат: <code>/unsubscribe service_id</code>", parse_mode="HTML")
        return
    removed = await storage.unsubscribe(message.chat.id, service_id)
    await message.answer(
        f"🔕 Отписались от <code>{service_id}</code>." if removed else f"ℹ️ Подписки на <code>{service_id}</code> не было.",
        parse_mode="HTML",
    )


@router.message(F.text == "👤 Личный кабинет")
async def btn_lk(message: Message, state: FSMContext) -> None:
    """Открывает Личный кабинет по кнопке."""
    await state.clear()
    await send_lk_panel(message, message.chat.id)


@router.message(F.text == "📡 Все услуги")
async def btn_all_services(message: Message, state: FSMContext) -> None:
    """Показывает все услуги и кнопки быстрой подписки."""
    await state.clear()
    services = await storage.list_services()
    if not services:
        await message.answer("Услуг в базе пока нет.")
        return

    text = "\n\n".join(format_status_text(s) for s in services)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🔔 Подписаться: {s['service_id']}", callback_data=f"sub:{s['service_id']}")]
            for s in services
        ]
    )
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@router.message(F.text == "🛠 Админ-панель")
async def btn_admin(message: Message, state: FSMContext) -> None:
    """Открывает Админ-панель по кнопке."""
    await state.clear()
    uid = message.from_user.id if message.from_user else message.chat.id
    await send_admin_panel(message, uid)


@router.callback_query(F.data == "lk:subs")
async def cb_lk_subs(callback: CallbackQuery) -> None:
    """Показывает текущие подписки клиента в ЛК."""
    subs = await storage.get_user_subscriptions(callback.message.chat.id) if callback.message else []
    if not subs:
        text = "📋 У вас пока нет активных подписок."
    else:
        text = "📋 <b>Ваши подписки:</b>\n\n" + "\n\n".join(format_status_text(s) for s in subs)
    if callback.message:
        await callback.message.edit_text(text, reply_markup=lk_inline_keyboard(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "lk:catalog")
async def cb_lk_catalog(callback: CallbackQuery) -> None:
    """Показывает список услуг для подписки."""
    services = await storage.list_services()
    if not services:
        await callback.answer("Пока нет доступных услуг", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"➕ {s['name']} ({s['service_id']})", callback_data=f"sub:{s['service_id']}")]
            for s in services
        ]
        + [[InlineKeyboardButton(text="⬅️ Назад в ЛК", callback_data="lk:back")]]
    )
    if callback.message:
        await callback.message.edit_text("Выберите услугу для подписки:", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "lk:unsub_list")
async def cb_lk_unsub_list(callback: CallbackQuery) -> None:
    """Показывает список активных подписок для отписки."""
    subs = await storage.get_user_subscriptions(callback.message.chat.id) if callback.message else []
    if not subs:
        await callback.answer("Нет активных подписок", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"➖ Отписаться от {s['service_id']}", callback_data=f"unsub:{s['service_id']}")]
            for s in subs
        ]
        + [[InlineKeyboardButton(text="⬅️ Назад в ЛК", callback_data="lk:back")]]
    )
    if callback.message:
        await callback.message.edit_text("Выберите подписку для отключения:", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data == "lk:myid")
async def cb_lk_myid(callback: CallbackQuery) -> None:
    """Показывает chat_id в оповещении."""
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    await callback.answer(f"Ваш chat_id: {chat_id}", show_alert=True)


@router.callback_query(F.data == "lk:back")
async def cb_lk_back(callback: CallbackQuery) -> None:
    """Возвращает в главное меню ЛК."""
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    await send_lk_panel(callback, chat_id)


@router.callback_query(F.data.startswith("sub:"))
async def cb_subscribe(callback: CallbackQuery) -> None:
    """Обрабатывает нажатие кнопки подписки."""
    service_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    is_new = await storage.subscribe(chat_id, service_id)
    await callback.answer(
        f"Подписаны на {service_id}" if is_new else f"Уже подписаны на {service_id}",
        show_alert=True,
    )


@router.callback_query(F.data.startswith("unsub:"))
async def cb_unsubscribe(callback: CallbackQuery) -> None:
    """Обрабатывает нажатие кнопки отписки."""
    service_id = callback.data.split(":", 1)[1]
    chat_id = callback.message.chat.id if callback.message else callback.from_user.id
    removed = await storage.unsubscribe(chat_id, service_id)
    await callback.answer(
        f"Отписались от {service_id}" if removed else "Подписка не найдена",
        show_alert=True,
    )
    await send_lk_panel(callback, chat_id)


# --- Действия Админ-панели через кнопки и FSM ---


@router.callback_query(F.data == "adm:stats")
async def cb_admin_stats(callback: CallbackQuery) -> None:
    """Показывает расширенную статистику администратору."""
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет прав администратора", show_alert=True)
        return
    stats = await storage.get_stats()
    text = (
        "📊 <b>Статистика системы</b>\n"
        f"• Услуг: <b>{stats['services_count']}</b>\n"
        f"• Активных подписок: <b>{stats['subscriptions_count']}</b>\n"
        f"• Уникальных клиентов: <b>{stats['unique_clients_count']}</b>"
    )
    if callback.message:
        await callback.message.edit_text(text, reply_markup=admin_inline_keyboard(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "adm:add_srv")
async def cb_admin_add_service(callback: CallbackQuery, state: FSMContext) -> None:
    """Запрашивает ID и название новой услуги."""
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет прав администратора", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_new_service)
    if callback.message:
        await callback.message.answer(
            "Введите <code>service_id</code> и название через символ <code>|</code>:\n"
            "Пример: <code>billing_bot | Биллинг-бот клиента</code>",
            parse_mode="HTML",
        )
    await callback.answer()


@router.message(AdminStates.waiting_new_service)
async def fsm_add_service(message: Message, state: FSMContext) -> None:
    """Сохраняет новую услугу в SQLite."""
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if "|" in raw:
        sid, name = [part.strip() for part in raw.split("|", 1)]
    else:
        sid, name = raw, raw
    if not sid:
        await message.answer("ID услуги не может быть пустым. Повторите ввод.")
        return

    record = await storage.upsert_service(service_id=sid, name=name, status="online", message="Создана через админ-панель")
    await state.clear()
    await message.answer(f"✅ Услуга добавлена:\n\n{format_status_text(record)}", parse_mode="HTML")


@router.callback_query(F.data == "adm:set_status")
async def cb_admin_set_status(callback: CallbackQuery, state: FSMContext) -> None:
    """Запрашивает данные для смены статуса и рассылки клиентам."""
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет прав администратора", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_status_update)
    if callback.message:
        await callback.message.answer(
            "Введите статус в формате:\n"
            "<code>service_id | status | сообщение_для_клиентов</code>\n"
            "Пример: <code>billing_bot | maintenance | Плановые работы 15 минут</code>",
            parse_mode="HTML",
        )
    await callback.answer()


@router.message(AdminStates.waiting_status_update)
async def fsm_update_status(message: Message, state: FSMContext) -> None:
    """Обновляет статус в SQLite и рассылает уведомление подписчикам."""
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    parts = [p.strip() for p in (message.text or "").split("|", 2)]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        await message.answer("Нужно минимум <code>service_id | status</code>. Попробуйте снова.", parse_mode="HTML")
        return

    sid = parts[0]
    status = parts[1]
    msg_text = parts[2] if len(parts) > 2 else ""

    result = await broadcast_service_status(service_id=sid, status=status, message_text=msg_text, should_notify=True)
    await state.clear()
    await message.answer(
        f"📢 Статус обновлён. Отправлено: <b>{result['sent_count']}</b> из <b>{result['recipients_total']}</b>.\n\n"
        f"{format_status_text(result['service'])}",
        parse_mode="HTML",
    )


@router.callback_query(F.data == "adm:del_list")
async def cb_admin_del_list(callback: CallbackQuery) -> None:
    """Показывает список услуг для удаления."""
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет прав администратора", show_alert=True)
        return
    services = await storage.list_services()
    if not services:
        await callback.answer("Список услуг пуст", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🗑 Удалить {s['service_id']}", callback_data=f"adm_del:{s['service_id']}")]
            for s in services
        ]
    )
    if callback.message:
        await callback.message.edit_text("Выберите услугу для удаления:", reply_markup=kb)
    await callback.answer()


@router.callback_query(F.data.startswith("adm_del:"))
async def cb_admin_delete(callback: CallbackQuery) -> None:
    """Удаляет выбранную услугу из SQLite."""
    if not is_admin(callback.from_user.id):
        await callback.answer("Нет прав администратора", show_alert=True)
        return
    sid = callback.data.split(":", 1)[1]
    deleted = await storage.delete_service(sid)
    await callback.answer("Услуга удалена" if deleted else "Не найдена", show_alert=True)
    await send_admin_panel(callback, callback.from_user.id)


# --- HTTP API + OpenAPI 3.0.3 спецификация и Swagger UI ---


OPENAPI_SPEC: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {
        "title": "Service Status & Client Notification API",
        "version": "1.0.0",
        "description": "API для обновления статусов ботов, сайтов и услуг и отправки уведомлений в Telegram.",
    },
    "components": {
        "securitySchemes": {
            "ApiKeyAuth": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
            }
        },
        "schemas": {
            "ServiceRecord": {
                "type": "object",
                "properties": {
                    "service_id": {"type": "string", "example": "site_main"},
                    "name": {"type": "string", "example": "Основной сайт"},
                    "status": {"type": "string", "example": "online"},
                    "message": {"type": "string", "example": "Работает штатно"},
                    "updated_at": {"type": "string", "format": "date-time"},
                },
            },
            "NotifyRequest": {
                "type": "object",
                "required": ["service_id", "status"],
                "properties": {
                    "service_id": {"type": "string", "example": "site_main"},
                    "name": {"type": "string", "example": "Основной сайт"},
                    "status": {"type": "string", "example": "degraded"},
                    "message": {"type": "string", "example": "Высокая задержка на узле EU-1"},
                    "chat_ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "example": [123456789],
                    },
                    "notify": {"type": "boolean", "default": True},
                },
            },
        },
    },
    "paths": {
        "/api/health": {
            "get": {
                "summary": "Проверка доступности API",
                "responses": {"200": {"description": "Сервис работает"}},
            }
        },
        "/api/services": {
            "get": {
                "summary": "Список всех услуг и текущих статусов",
                "security": [{"ApiKeyAuth": []}],
                "responses": {
                    "200": {
                        "description": "Список услуг",
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "ok": {"type": "boolean"},
                                        "services": {
                                            "type": "array",
                                            "items": {"$ref": "#/components/schemas/ServiceRecord"},
                                        },
                                    },
                                }
                            }
                        },
                    }
                },
            }
        },
        "/api/notify": {
            "post": {
                "summary": "Обновить статус услуги и разослать уведомление подписчикам",
                "security": [{"ApiKeyAuth": []}],
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/NotifyRequest"}
                        }
                    },
                },
                "responses": {
                    "200": {"description": "Статус сохранён, рассылка выполнена"},
                    "400": {"description": "Ошибка в теле запроса"},
                    "401": {"description": "Неверный X-API-Key"},
                },
            }
        },
    },
}

SWAGGER_HTML = """<!DOCTYPE html>
<html lang="ru">
<head>
  <meta charset="UTF-8" />
  <title>OpenAPI Docs — Service Status API</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5/swagger-ui.css" />
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
  <script>
    window.ui = SwaggerUIBundle({
      url: "/openapi.json",
      dom_id: "#swagger-ui"
    });
  </script>
</body>
</html>
"""


@web.middleware
async def api_auth_middleware(request: web.Request, handler: Any) -> web.StreamResponse:
    """Проверяет X-API-Key на защищённых маршрутах /api/services и /api/notify."""
    if request.path in ("/api/services", "/api/notify"):
        if request.headers.get("X-API-Key", "") != API_SECRET_KEY:
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
    return await handler(request)


async def handle_openapi_json(request: web.Request) -> web.Response:
    """Отдаёт спецификацию OpenAPI 3.0.3 в формате JSON."""
    return web.json_response(OPENAPI_SPEC)


async def handle_swagger_ui(request: web.Request) -> web.Response:
    """Отдаёт готовый Swagger UI для просмотра и тестирования API в браузере."""
    return web.Response(text=SWAGGER_HTML, content_type="text/html")


async def handle_health(request: web.Request) -> web.Response:
    """Healthcheck-эндпоинт."""
    return web.json_response({"ok": True, "storage": "sqlite"})


async def handle_list_services(request: web.Request) -> web.Response:
    """GET /api/services — возвращает все услуги из SQLite."""
    services = await storage.list_services()
    return web.json_response({"ok": True, "services": services})


async def handle_notify(request: web.Request) -> web.Response:
    """POST /api/notify — обновляет статус услуги в SQLite и шлёт уведомления."""
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

    service_id = str(payload.get("service_id", "")).strip()
    status = str(payload.get("status", "")).strip()
    message_text = str(payload.get("message", "")).strip()
    name = payload.get("name")
    should_notify = bool(payload.get("notify", True))

    if not service_id or not status:
        return web.json_response({"ok": False, "error": "service_id and status are required"}, status=400)

    raw_chat_ids = payload.get("chat_ids")
    explicit_ids = [int(cid) for cid in raw_chat_ids] if isinstance(raw_chat_ids, list) and raw_chat_ids else None

    result = await broadcast_service_status(
        service_id=service_id,
        status=status,
        message_text=message_text,
        name=str(name).strip() if name else None,
        explicit_chat_ids=explicit_ids,
        should_notify=should_notify,
    )
    return web.json_response({"ok": True, **result})


async def start_api_server() -> web.AppRunner:
    """Поднимает HTTP-сервер с API, /openapi.json и /docs."""
    app = web.Application(middlewares=[api_auth_middleware])
    app.router.add_get("/openapi.json", handle_openapi_json)
    app.router.add_get("/docs", handle_swagger_ui)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/services", handle_list_services)
    app.router.add_post("/api/notify", handle_notify)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host=API_HOST, port=API_PORT)
    await site.start()
    logger.info("HTTP API и OpenAPI доступны на http://%s:%s/docs", API_HOST, API_PORT)
    return runner


async def main() -> None:
    """Инициализирует SQLite, запускает API и long polling Telegram-бота."""
    await storage.init_db()
    runner = await start_api_server()
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())