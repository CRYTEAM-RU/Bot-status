import asyncio  # Главный асинхронный цикл
import logging  # Базовый логгер приложения

from aiogram import Bot, Dispatcher  # Ядро aiogram v3
from aiogram.fsm.storage.memory import MemoryStorage  # Хранилище FSM в оперативной памяти

from api_server import start_api_server  # Запуск HTTP API + OpenAPI
from bot_handlers import create_bot_router  # Регистрация обработчиков бота
from config import load_settings  # Загрузка конфигурации
from errors_bot import create_errors_router  # Экраны ошибок и скриптов
from errors_db import ErrorStorage  # SQLite + лог ошибок

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


async def main() -> None:
    """Инициализирует БД, API и запускает long polling бота."""
    settings = load_settings()
    storage = ErrorStorage(settings.db_path)
    await storage.init_db()

    bot = Bot(token=settings.bot_token)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(
        create_bot_router(
            storage=storage,
            admin_ids=settings.admin_ids,
            public_api_url=settings.public_api_url,
        )
    )

    dp.include_router(
        create_errors_router(
            storage=storage,
            admin_ids=settings.admin_ids,
            public_api_url=settings.public_api_url,
        )
    )

    runner = await start_api_server(settings=settings, storage=storage, bot=bot)
    try:
        await dp.start_polling(bot)
    finally:
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())