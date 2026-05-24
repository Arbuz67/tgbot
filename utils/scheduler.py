"""Настройка регулярных задач APScheduler."""

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from aiogram import Bot

from config import Config
from utils.reminders import register_reminder_jobs

_scheduler: AsyncIOScheduler | None = None


def setup_scheduler(bot: Bot, config: Config) -> None:
    """Создает и запускает планировщик регулярных задач."""
    global _scheduler
    if _scheduler and _scheduler.running:
        return

    _scheduler = AsyncIOScheduler(timezone=config.timezone)
    register_reminder_jobs(
        scheduler=_scheduler,
        bot=bot,
        reminder_interval_minutes=config.reminder_interval_minutes,
        appointment_address=config.appointment_address,
    )
    _scheduler.start()


def shutdown_scheduler() -> None:
    """Останавливает планировщик при завершении приложения."""
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None
