from typing import Any  # Типизация списков услуг

from aiogram.types import (  # Клавиатуры и кнопки Telegram
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)


def main_reply_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    """Главное меню: у клиента 'Мои услуги' и 'Подключить проект', у админа + 'Админ-панель'."""
    rows = [
        [KeyboardButton(text="👤 Мои услуги"), KeyboardButton(text="➕ Подключить проект")],
    ]
    if is_admin:
        rows.append([KeyboardButton(text="🛠 База услуг и админка")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def lk_inline_keyboard(has_owned_services: bool = False) -> InlineKeyboardMarkup:
    """Кнопки внутри Личного кабинета клиента."""
    rows = [
        [
            InlineKeyboardButton(text="➕ Подключить проект", callback_data="cli:add_srv"),
            InlineKeyboardButton(text="🔄 Обновить статусы", callback_data="lk:refresh"),
        ],
        [
            InlineKeyboardButton(text="🆔 Мой ID / Юз", callback_data="lk:profile"),
        ],
    ]
    rows.insert(1, [InlineKeyboardButton(text="🐞 Лог ошибок", callback_data="lk:errors")])
    if has_owned_services:
        rows.insert(
            1,
            [
                InlineKeyboardButton(text="🤖 Промпт для ИИ", callback_data="cli:ai_prompt_list"),
                InlineKeyboardButton(text="🔑 Мои API-ключи", callback_data="cli:my_keys"),
            ],
        )
        rows.insert(2, [InlineKeyboardButton(text="📦 Скрипты интеграции", callback_data="lk:snippets")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def lk_back_keyboard() -> InlineKeyboardMarkup:
    """Кнопка возврата в Личный кабинет."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬅️ Назад в Мои услуги", callback_data="lk:refresh")]
        ]
    )


def admin_inline_keyboard() -> InlineKeyboardMarkup:
    """Кнопки управления общей базой услуг, привязками и API-ключами."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📦 Общая база услуг", callback_data="adm:catalog"),
                InlineKeyboardButton(text="➕ Создать услугу", callback_data="adm:add_srv"),
            ],
            [
                InlineKeyboardButton(text="🔗 Привязать клиента", callback_data="adm:bind"),
                InlineKeyboardButton(text="🔓 Отвязать клиента", callback_data="adm:unbind"),
            ],
            [
                InlineKeyboardButton(text="🔑 API-ключи услуг", callback_data="adm:keys"),
                InlineKeyboardButton(text="📢 Обновить статус", callback_data="adm:set_status"),
            ],
            [
                InlineKeyboardButton(text="🗑 Удалить услугу", callback_data="adm:del_list"),
                InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
            ],
        ]
    )


def service_type_keyboard(scope: str = "cli") -> InlineKeyboardMarkup:
    """Шаг 1 мастера создания проекта/услуги: выбор категории кнопкой."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🤖 Telegram-бот", callback_data=f"srv_type:{scope}:bot"),
                InlineKeyboardButton(text="🌐 Сайт / Веб", callback_data=f"srv_type:{scope}:site"),
            ],
            [
                InlineKeyboardButton(text="⚙️ API / Бэкенд", callback_data=f"srv_type:{scope}:api"),
                InlineKeyboardButton(text="🖥 Сервер / VPS", callback_data=f"srv_type:{scope}:srv"),
            ],
            [
                InlineKeyboardButton(text="❌ Отмена", callback_data="fsm:cancel"),
            ],
        ]
    )


def service_id_step_keyboard() -> InlineKeyboardMarkup:
    """Шаг 3 мастера создания: автогенерация ID или отмена."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⚡ Сгенерировать ID автоматически", callback_data="srv_id:auto")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="fsm:cancel")],
        ]
    )


def cancel_fsm_keyboard() -> InlineKeyboardMarkup:
    """Универсальная кнопка отмены текущего ввода."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data="fsm:cancel")]
        ]
    )


def client_ai_prompt_keyboard(services: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    """Выбор проекта для получения готового промпта под ИИ-интеграцию."""
    rows = [
        [InlineKeyboardButton(text=f"🤖 {s['name']} ({s['service_id']})", callback_data=f"cli_ai:{s['service_id']}")]
        for s in services
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад в Мои услуги", callback_data="lk:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def client_keys_keyboard(services: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    """Управление ключами и удалением собственных проектов клиента."""
    rows: list[list[InlineKeyboardButton]] = []
    for s in services:
        sid = s["service_id"]
        rows.append(
            [
                InlineKeyboardButton(text=f"🔁 Новый ключ: {sid}", callback_data=f"cli_rot:{sid}"),
                InlineKeyboardButton(text=f"🗑 Удалить: {sid}", callback_data=f"cli_del:{sid}"),
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад в Мои услуги", callback_data="lk:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def service_keys_keyboard(services: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    """Кнопки перевыпуска и ручной настройки API-ключа для каждой услуги (админ)."""
    rows: list[list[InlineKeyboardButton]] = []
    for s in services:
        sid = s["service_id"]
        rows.append(
            [
                InlineKeyboardButton(text=f"🔁 Перевыпустить: {sid}", callback_data=f"key_rot:{sid}"),
                InlineKeyboardButton(text=f"✏️ Задать ключ: {sid}", callback_data=f"key_set:{sid}"),
            ]
        )
    rows.append([InlineKeyboardButton(text="⬅️ Назад в админку", callback_data="adm:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def delete_services_keyboard(services: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    """Список кнопок удаления услуг из общей базы (админ)."""
    rows = [
        [InlineKeyboardButton(text=f"🗑 Удалить {s['service_id']}", callback_data=f"adm_del:{s['service_id']}")]
        for s in services
    ]
    rows.append([InlineKeyboardButton(text="⬅️ Назад в админку", callback_data="adm:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)