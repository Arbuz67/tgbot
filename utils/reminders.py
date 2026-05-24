"""Периодические напоминания и коммуникации с клиентами."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from database import (
    REMINDER_FLAG_24H,
    REMINDER_FLAG_2H,
    REMINDER_FLAG_REVIEW_REQUEST,
    get_connection,
    mark_client_reengagement_sent,
    set_booking_reminder_flag,
)

logger = logging.getLogger(__name__)


def register_reminder_jobs(
    scheduler: AsyncIOScheduler,
    bot: Bot,
    reminder_interval_minutes: int,
    appointment_address: str,
) -> None:
    """Регистрирует все задачи напоминаний в APScheduler."""
    scheduler.add_job(
        process_booking_reminders,
        trigger=IntervalTrigger(minutes=reminder_interval_minutes),
        kwargs={"bot": bot, "appointment_address": appointment_address},
        id="booking_reminders",
        replace_existing=True,
    )
    scheduler.add_job(
        request_reviews_for_recent_visits,
        trigger=CronTrigger(hour=10, minute=0),
        kwargs={"bot": bot},
        id="review_requests_daily",
        replace_existing=True,
    )
    scheduler.add_job(
        send_weekly_reengagement,
        trigger=CronTrigger(day_of_week="sun", hour=11, minute=0),
        kwargs={"bot": bot},
        id="weekly_reengagement",
        replace_existing=True,
    )


async def process_booking_reminders(bot: Bot, appointment_address: str) -> None:
    """Задача 1: каждые N минут отправляет напоминания за 24ч и за 2ч."""
    now = datetime.now()
    upper_bound = now + timedelta(hours=25)

    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                b.id,
                b.datetime,
                b.reminder_sent,
                c.telegram_id AS client_telegram_id,
                m.name AS master_name
            FROM bookings b
            JOIN clients c ON c.id = b.client_id
            JOIN masters m ON m.id = b.master_id
            WHERE b.status IN ('pending', 'confirmed')
              AND b.datetime >= ?
              AND b.datetime <= ?
            ORDER BY b.datetime ASC
            """,
            (now.isoformat(sep=" "), upper_bound.isoformat(sep=" ")),
        )
        rows = await cursor.fetchall()

    for row in rows:
        client_telegram_id = row["client_telegram_id"]
        if not client_telegram_id:
            continue

        booking_dt = datetime.fromisoformat(row["datetime"])
        delta = booking_dt - now
        reminder_flags = int(row["reminder_sent"] or 0)

        # Окно за 24 часа (с запасом под периодичность запуска).
        in_24h_window = timedelta(hours=23, minutes=30) <= delta <= timedelta(hours=24, minutes=30)
        if in_24h_window and not (reminder_flags & REMINDER_FLAG_24H):
            try:
                await bot.send_message(
                    chat_id=client_telegram_id,
                    text=(
                        f"Напоминаем: завтра в {booking_dt.strftime('%H:%M')} у мастера {row['master_name']}.\n"
                        f"Адрес: {appointment_address}"
                    ),
                )
                await set_booking_reminder_flag(int(row["id"]), REMINDER_FLAG_24H)
            except Exception as error:  # noqa: BLE001
                logger.warning("Не удалось отправить 24ч-напоминание для booking_id=%s: %s", row["id"], error)

        # Окно за 2 часа.
        in_2h_window = timedelta(hours=1, minutes=30) <= delta <= timedelta(hours=2, minutes=30)
        if in_2h_window and not (reminder_flags & REMINDER_FLAG_2H):
            try:
                await bot.send_message(
                    chat_id=client_telegram_id,
                    text=f"Через 2 часа ваша запись к {row['master_name']}.",
                )
                await set_booking_reminder_flag(int(row["id"]), REMINDER_FLAG_2H)
            except Exception as error:  # noqa: BLE001
                logger.warning("Не удалось отправить 2ч-напоминание для booking_id=%s: %s", row["id"], error)


async def request_reviews_for_recent_visits(bot: Bot) -> None:
    """Задача 2: ежедневно в 10:00 просит оценить визит, завершенный 1 час назад."""
    now = datetime.now()
    one_hour_ago = now - timedelta(hours=1)
    two_hours_ago = now - timedelta(hours=2)

    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                b.id,
                b.reminder_sent,
                c.telegram_id AS client_telegram_id
            FROM bookings b
            JOIN clients c ON c.id = b.client_id
            WHERE b.status = 'completed'
              AND b.datetime >= ?
              AND b.datetime < ?
            """,
            (two_hours_ago.isoformat(sep=" "), one_hour_ago.isoformat(sep=" ")),
        )
        rows = await cursor.fetchall()

    for row in rows:
        client_telegram_id = row["client_telegram_id"]
        reminder_flags = int(row["reminder_sent"] or 0)
        if not client_telegram_id or (reminder_flags & REMINDER_FLAG_REVIEW_REQUEST):
            continue

        booking_id = int(row["id"])
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="1", callback_data=f"review:rate:{booking_id}:1"),
                    InlineKeyboardButton(text="2", callback_data=f"review:rate:{booking_id}:2"),
                    InlineKeyboardButton(text="3", callback_data=f"review:rate:{booking_id}:3"),
                    InlineKeyboardButton(text="4", callback_data=f"review:rate:{booking_id}:4"),
                    InlineKeyboardButton(text="5", callback_data=f"review:rate:{booking_id}:5"),
                ]
            ]
        )
        try:
            await bot.send_message(
                chat_id=client_telegram_id,
                text="Как прошёл визит? Оцените от 1 до 5",
                reply_markup=keyboard,
            )
            await set_booking_reminder_flag(booking_id, REMINDER_FLAG_REVIEW_REQUEST)
        except Exception as error:  # noqa: BLE001
            logger.warning("Не удалось отправить запрос отзыва для booking_id=%s: %s", row["id"], error)


async def send_weekly_reengagement(bot: Bot) -> None:
    """Задача 3: по воскресеньям пишет клиентам без визитов 30+ дней."""
    now = datetime.now()
    cutoff = now - timedelta(days=30)
    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)

    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                c.id,
                c.telegram_id,
                c.last_reengagement_sent_at,
                MAX(CASE WHEN b.status = 'completed' THEN b.datetime END) AS last_visit
            FROM clients c
            LEFT JOIN bookings b ON b.client_id = c.id
            WHERE c.telegram_id IS NOT NULL
            GROUP BY c.id, c.telegram_id, c.last_reengagement_sent_at
            HAVING last_visit IS NOT NULL AND last_visit <= ?
            """,
            (cutoff.isoformat(sep=" "),),
        )
        rows = await cursor.fetchall()

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Записаться", callback_data="reactivate:start")]]
    )

    for row in rows:
        client_telegram_id = row["telegram_id"]
        if not client_telegram_id:
            continue

        last_sent = row["last_reengagement_sent_at"]
        if last_sent:
            try:
                last_sent_dt = datetime.fromisoformat(last_sent)
                if last_sent_dt >= week_start:
                    continue
            except ValueError:
                pass

        try:
            await bot.send_message(
                chat_id=client_telegram_id,
                text="Давно не видели вас! Записаться к мастеру?",
                reply_markup=keyboard,
            )
            await mark_client_reengagement_sent(
                client_id=int(row["id"]),
                sent_at=now.isoformat(sep=" "),
            )
        except Exception as error:  # noqa: BLE001
            logger.warning("Не удалось отправить реактивацию клиенту id=%s: %s", row["id"], error)
