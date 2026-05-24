"""Точка входа Telegram-бота для записи клиентов."""

import asyncio
import logging

from aiogram import Bot, Dispatcher

from config import load_config
from database import init_db
from handlers.admin import register_admin_handlers
from handlers.client import router as client_router
from handlers.master import router as master_router
from utils.scheduler import setup_scheduler, shutdown_scheduler


async def main() -> None:
    """Инициализирует зависимости и запускает polling."""
    logging.basicConfig(level=logging.INFO)

    config = load_config()
    bot = Bot(token=config.bot_token)
    dispatcher = Dispatcher()

    dispatcher.include_router(client_router)
    dispatcher.include_router(master_router)
    register_admin_handlers(dispatcher)

    await init_db(config.database_path)
    setup_scheduler(bot=bot, config=config)

    try:
        await dispatcher.start_polling(bot)
    finally:
        shutdown_scheduler()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
