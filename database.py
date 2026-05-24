"""Асинхронный слой работы с SQLite (aiosqlite)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date as date_cls
from datetime import datetime, time
from typing import Any, AsyncIterator

import aiosqlite

_DB_PATH = "bot.db"
_SLOT_STEP_MINUTES = 30
_BOOKING_ACTIVE_STATUSES = ("pending", "confirmed")
REMINDER_FLAG_24H = 1
REMINDER_FLAG_2H = 2
REMINDER_FLAG_REVIEW_REQUEST = 4


async def init_db(database_path: str | None = None) -> None:
    """Создает таблицы базы данных при старте приложения."""
    global _DB_PATH
    if database_path:
        _DB_PATH = database_path

    async with aiosqlite.connect(_DB_PATH) as connection:
        await connection.execute("PRAGMA foreign_keys = ON")

        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS masters (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                name TEXT NOT NULL,
                speciality TEXT,
                bio TEXT,
                is_active INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS services (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                master_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL,
                price REAL NOT NULL,
                FOREIGN KEY (master_id) REFERENCES masters(id) ON DELETE CASCADE
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                master_id INTEGER NOT NULL,
                weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                FOREIGN KEY (master_id) REFERENCES masters(id) ON DELETE CASCADE
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS blocked_slots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                master_id INTEGER NOT NULL,
                date TEXT NOT NULL,
                reason TEXT,
                FOREIGN KEY (master_id) REFERENCES masters(id) ON DELETE CASCADE
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS clients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                username TEXT,
                name TEXT NOT NULL,
                phone TEXT,
                notes TEXT,
                visit_count INTEGER NOT NULL DEFAULT 0,
                is_banned INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id INTEGER NOT NULL,
                master_id INTEGER NOT NULL,
                service_id INTEGER NOT NULL,
                datetime TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'confirmed', 'cancelled', 'completed')),
                reminder_sent INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE CASCADE,
                FOREIGN KEY (master_id) REFERENCES masters(id) ON DELETE CASCADE,
                FOREIGN KEY (service_id) REFERENCES services(id) ON DELETE CASCADE
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS waitlist (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                client_id INTEGER NOT NULL,
                master_id INTEGER NOT NULL,
                service_id INTEGER NOT NULL,
                preferred_date TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (client_id) REFERENCES clients(id) ON DELETE CASCADE,
                FOREIGN KEY (master_id) REFERENCES masters(id) ON DELETE CASCADE,
                FOREIGN KEY (service_id) REFERENCES services(id) ON DELETE CASCADE
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                booking_id INTEGER NOT NULL UNIQUE,
                rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
                text TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (booking_id) REFERENCES bookings(id) ON DELETE CASCADE
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS portfolio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                master_id INTEGER NOT NULL,
                photo_file_id TEXT NOT NULL,
                caption TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (master_id) REFERENCES masters(id) ON DELETE CASCADE
            )
            """
        )
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )

        # Миграции для уже существующей БД.
        async def ensure_column(table: str, column: str, definition: str) -> None:
            cursor = await connection.execute(f"PRAGMA table_info({table})")
            columns = await cursor.fetchall()
            column_names = {item[1] for item in columns}
            if column not in column_names:
                await connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

        await ensure_column("clients", "username", "TEXT")
        await ensure_column("clients", "is_banned", "INTEGER NOT NULL DEFAULT 0")
        await ensure_column("clients", "last_reengagement_sent_at", "TEXT")

        await connection.commit()


@asynccontextmanager
async def get_connection() -> AsyncIterator[aiosqlite.Connection]:
    """Возвращает асинхронное соединение с включенными foreign keys."""
    connection = await aiosqlite.connect(_DB_PATH)
    connection.row_factory = aiosqlite.Row
    await connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
    finally:
        await connection.close()


def _to_time(value: str) -> time:
    """Преобразует строку HH:MM в объект времени."""
    return datetime.strptime(value, "%H:%M").time()


def _to_minutes(value: time) -> int:
    """Преобразует время в минуты от начала суток."""
    return value.hour * 60 + value.minute


def _date_bounds(month: int, year: int) -> tuple[datetime, datetime]:
    """Возвращает границы выбранного месяца [start, end)."""
    start = datetime(year, month, 1)
    if month == 12:
        end = datetime(year + 1, 1, 1)
    else:
        end = datetime(year, month + 1, 1)
    return start, end


def _parse_date(value: str) -> date_cls:
    """Проверяет и парсит дату формата YYYY-MM-DD."""
    return datetime.strptime(value, "%Y-%m-%d").date()


async def _update_by_id(table: str, record_id: int, fields: dict[str, Any]) -> None:
    """Обновляет запись по id только переданными полями."""
    filtered = {key: value for key, value in fields.items() if value is not None}
    if not filtered:
        return

    set_clause = ", ".join(f"{column} = ?" for column in filtered)
    values = list(filtered.values()) + [record_id]
    query = f"UPDATE {table} SET {set_clause} WHERE id = ?"

    async with get_connection() as connection:
        await connection.execute(query, values)
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: masters
# ---------------------------------------------------------------------------
async def create_master(
    telegram_id: int,
    name: str,
    speciality: str | None = None,
    bio: str | None = None,
    is_active: int = 1,
) -> int:
    """Создает мастера и возвращает его id."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO masters (telegram_id, name, speciality, bio, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (telegram_id, name, speciality, bio, is_active),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_master(master_id: int) -> aiosqlite.Row | None:
    """Возвращает мастера по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM masters WHERE id = ?", (master_id,))
        return await cursor.fetchone()


async def get_master_by_telegram_id(telegram_id: int) -> aiosqlite.Row | None:
    """Возвращает мастера по его Telegram ID."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "SELECT * FROM masters WHERE telegram_id = ?",
            (telegram_id,),
        )
        return await cursor.fetchone()


async def get_masters(active_only: bool = False) -> list[aiosqlite.Row]:
    """Возвращает список мастеров."""
    query = "SELECT * FROM masters"
    params: tuple[Any, ...] = ()
    if active_only:
        query += " WHERE is_active = ?"
        params = (1,)
    query += " ORDER BY id DESC"

    async with get_connection() as connection:
        cursor = await connection.execute(query, params)
        return await cursor.fetchall()


async def update_master(
    master_id: int,
    telegram_id: int | None = None,
    name: str | None = None,
    speciality: str | None = None,
    bio: str | None = None,
    is_active: int | None = None,
) -> None:
    """Обновляет мастера по id."""
    await _update_by_id(
        "masters",
        master_id,
        {
            "telegram_id": telegram_id,
            "name": name,
            "speciality": speciality,
            "bio": bio,
            "is_active": is_active,
        },
    )


async def delete_master(master_id: int) -> None:
    """Удаляет мастера по id."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM masters WHERE id = ?", (master_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: services
# ---------------------------------------------------------------------------
async def create_service(master_id: int, name: str, duration_minutes: int, price: float) -> int:
    """Создает услугу мастера."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO services (master_id, name, duration_minutes, price)
            VALUES (?, ?, ?, ?)
            """,
            (master_id, name, duration_minutes, price),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_service(service_id: int) -> aiosqlite.Row | None:
    """Возвращает услугу по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM services WHERE id = ?", (service_id,))
        return await cursor.fetchone()


async def get_services(master_id: int | None = None) -> list[aiosqlite.Row]:
    """Возвращает услуги (все или конкретного мастера)."""
    query = "SELECT * FROM services"
    params: tuple[Any, ...] = ()
    if master_id is not None:
        query += " WHERE master_id = ?"
        params = (master_id,)
    query += " ORDER BY id DESC"

    async with get_connection() as connection:
        cursor = await connection.execute(query, params)
        return await cursor.fetchall()


async def update_service(
    service_id: int,
    master_id: int | None = None,
    name: str | None = None,
    duration_minutes: int | None = None,
    price: float | None = None,
) -> None:
    """Обновляет услугу по id."""
    await _update_by_id(
        "services",
        service_id,
        {
            "master_id": master_id,
            "name": name,
            "duration_minutes": duration_minutes,
            "price": price,
        },
    )


async def delete_service(service_id: int) -> None:
    """Удаляет услугу по id."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM services WHERE id = ?", (service_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: schedules
# ---------------------------------------------------------------------------
async def create_schedule(master_id: int, weekday: int, start_time: str, end_time: str) -> int:
    """Создает интервал расписания мастера."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO schedules (master_id, weekday, start_time, end_time)
            VALUES (?, ?, ?, ?)
            """,
            (master_id, weekday, start_time, end_time),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_schedule(schedule_id: int) -> aiosqlite.Row | None:
    """Возвращает запись расписания по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,))
        return await cursor.fetchone()


async def get_schedules(master_id: int | None = None, weekday: int | None = None) -> list[aiosqlite.Row]:
    """Возвращает расписание с фильтрами по мастеру и дню недели."""
    conditions: list[str] = []
    values: list[Any] = []

    if master_id is not None:
        conditions.append("master_id = ?")
        values.append(master_id)
    if weekday is not None:
        conditions.append("weekday = ?")
        values.append(weekday)

    query = "SELECT * FROM schedules"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY weekday, start_time"

    async with get_connection() as connection:
        cursor = await connection.execute(query, tuple(values))
        return await cursor.fetchall()


async def update_schedule(
    schedule_id: int,
    master_id: int | None = None,
    weekday: int | None = None,
    start_time: str | None = None,
    end_time: str | None = None,
) -> None:
    """Обновляет запись расписания."""
    await _update_by_id(
        "schedules",
        schedule_id,
        {
            "master_id": master_id,
            "weekday": weekday,
            "start_time": start_time,
            "end_time": end_time,
        },
    )


async def delete_schedule(schedule_id: int) -> None:
    """Удаляет запись расписания."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: blocked_slots
# ---------------------------------------------------------------------------
async def create_blocked_slot(master_id: int, date: str, reason: str | None = None) -> int:
    """Создает блокировку дня/слота мастера."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "INSERT INTO blocked_slots (master_id, date, reason) VALUES (?, ?, ?)",
            (master_id, date, reason),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_blocked_slot(blocked_slot_id: int) -> aiosqlite.Row | None:
    """Возвращает блокировку по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM blocked_slots WHERE id = ?", (blocked_slot_id,))
        return await cursor.fetchone()


async def get_blocked_slots(master_id: int | None = None, date: str | None = None) -> list[aiosqlite.Row]:
    """Возвращает блокировки с опциональными фильтрами."""
    conditions: list[str] = []
    values: list[Any] = []

    if master_id is not None:
        conditions.append("master_id = ?")
        values.append(master_id)
    if date is not None:
        conditions.append("date = ?")
        values.append(date)

    query = "SELECT * FROM blocked_slots"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY date DESC, id DESC"

    async with get_connection() as connection:
        cursor = await connection.execute(query, tuple(values))
        return await cursor.fetchall()


async def update_blocked_slot(
    blocked_slot_id: int,
    master_id: int | None = None,
    date: str | None = None,
    reason: str | None = None,
) -> None:
    """Обновляет блокировку."""
    await _update_by_id(
        "blocked_slots",
        blocked_slot_id,
        {"master_id": master_id, "date": date, "reason": reason},
    )


async def delete_blocked_slot(blocked_slot_id: int) -> None:
    """Удаляет блокировку."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM blocked_slots WHERE id = ?", (blocked_slot_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: clients
# ---------------------------------------------------------------------------
async def create_client(
    telegram_id: int,
    name: str,
    username: str | None = None,
    phone: str | None = None,
    notes: str | None = None,
    visit_count: int = 0,
    is_banned: int = 0,
) -> int:
    """Создает клиента."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO clients (telegram_id, username, name, phone, notes, visit_count, is_banned)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (telegram_id, username, name, phone, notes, visit_count, is_banned),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_client(client_id: int) -> aiosqlite.Row | None:
    """Возвращает клиента по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM clients WHERE id = ?", (client_id,))
        return await cursor.fetchone()


async def get_client_by_telegram_id(telegram_id: int) -> aiosqlite.Row | None:
    """Возвращает клиента по Telegram ID."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "SELECT * FROM clients WHERE telegram_id = ?",
            (telegram_id,),
        )
        return await cursor.fetchone()


async def get_clients() -> list[aiosqlite.Row]:
    """Возвращает список клиентов."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM clients ORDER BY id DESC")
        return await cursor.fetchall()


async def update_client(
    client_id: int,
    telegram_id: int | None = None,
    username: str | None = None,
    name: str | None = None,
    phone: str | None = None,
    notes: str | None = None,
    visit_count: int | None = None,
    is_banned: int | None = None,
) -> None:
    """Обновляет клиента."""
    await _update_by_id(
        "clients",
        client_id,
        {
            "telegram_id": telegram_id,
            "username": username,
            "name": name,
            "phone": phone,
            "notes": notes,
            "visit_count": visit_count,
            "is_banned": is_banned,
        },
    )


async def delete_client(client_id: int) -> None:
    """Удаляет клиента."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM clients WHERE id = ?", (client_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: bookings
# ---------------------------------------------------------------------------
async def create_booking(
    client_id: int,
    master_id: int,
    service_id: int,
    datetime_value: str,
    status: str = "pending",
    reminder_sent: int = 0,
) -> int:
    """Создает запись клиента."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO bookings (client_id, master_id, service_id, datetime, status, reminder_sent)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (client_id, master_id, service_id, datetime_value, status, reminder_sent),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_booking(booking_id: int) -> aiosqlite.Row | None:
    """Возвращает запись по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,))
        return await cursor.fetchone()


async def get_bookings(
    master_id: int | None = None,
    client_id: int | None = None,
    status: str | None = None,
) -> list[aiosqlite.Row]:
    """Возвращает записи с опциональными фильтрами."""
    conditions: list[str] = []
    values: list[Any] = []

    if master_id is not None:
        conditions.append("master_id = ?")
        values.append(master_id)
    if client_id is not None:
        conditions.append("client_id = ?")
        values.append(client_id)
    if status is not None:
        conditions.append("status = ?")
        values.append(status)

    query = "SELECT * FROM bookings"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY datetime DESC"

    async with get_connection() as connection:
        cursor = await connection.execute(query, tuple(values))
        return await cursor.fetchall()


async def update_booking(
    booking_id: int,
    client_id: int | None = None,
    master_id: int | None = None,
    service_id: int | None = None,
    datetime_value: str | None = None,
    status: str | None = None,
    reminder_sent: int | None = None,
) -> None:
    """Обновляет запись."""
    await _update_by_id(
        "bookings",
        booking_id,
        {
            "client_id": client_id,
            "master_id": master_id,
            "service_id": service_id,
            "datetime": datetime_value,
            "status": status,
            "reminder_sent": reminder_sent,
        },
    )


async def delete_booking(booking_id: int) -> None:
    """Удаляет запись."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM bookings WHERE id = ?", (booking_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: waitlist
# ---------------------------------------------------------------------------
async def create_waitlist_entry(
    client_id: int,
    master_id: int,
    service_id: int,
    preferred_date: str,
) -> int:
    """Добавляет клиента в лист ожидания."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            INSERT INTO waitlist (client_id, master_id, service_id, preferred_date)
            VALUES (?, ?, ?, ?)
            """,
            (client_id, master_id, service_id, preferred_date),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_waitlist_entry(waitlist_id: int) -> aiosqlite.Row | None:
    """Возвращает запись листа ожидания по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM waitlist WHERE id = ?", (waitlist_id,))
        return await cursor.fetchone()


async def get_waitlist(master_id: int | None = None, client_id: int | None = None) -> list[aiosqlite.Row]:
    """Возвращает лист ожидания с фильтрами."""
    conditions: list[str] = []
    values: list[Any] = []

    if master_id is not None:
        conditions.append("master_id = ?")
        values.append(master_id)
    if client_id is not None:
        conditions.append("client_id = ?")
        values.append(client_id)

    query = "SELECT * FROM waitlist"
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY created_at ASC"

    async with get_connection() as connection:
        cursor = await connection.execute(query, tuple(values))
        return await cursor.fetchall()


async def update_waitlist_entry(
    waitlist_id: int,
    client_id: int | None = None,
    master_id: int | None = None,
    service_id: int | None = None,
    preferred_date: str | None = None,
) -> None:
    """Обновляет запись в листе ожидания."""
    await _update_by_id(
        "waitlist",
        waitlist_id,
        {
            "client_id": client_id,
            "master_id": master_id,
            "service_id": service_id,
            "preferred_date": preferred_date,
        },
    )


async def delete_waitlist_entry(waitlist_id: int) -> None:
    """Удаляет запись из листа ожидания."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM waitlist WHERE id = ?", (waitlist_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: reviews
# ---------------------------------------------------------------------------
async def create_review(booking_id: int, rating: int, text: str | None = None) -> int:
    """Создает отзыв по завершенной записи."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "INSERT INTO reviews (booking_id, rating, text) VALUES (?, ?, ?)",
            (booking_id, rating, text),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_review(review_id: int) -> aiosqlite.Row | None:
    """Возвращает отзыв по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM reviews WHERE id = ?", (review_id,))
        return await cursor.fetchone()


async def get_reviews(master_id: int | None = None) -> list[aiosqlite.Row]:
    """Возвращает отзывы (все или конкретного мастера)."""
    async with get_connection() as connection:
        if master_id is None:
            cursor = await connection.execute("SELECT * FROM reviews ORDER BY created_at DESC")
            return await cursor.fetchall()

        cursor = await connection.execute(
            """
            SELECT r.*
            FROM reviews r
            JOIN bookings b ON b.id = r.booking_id
            WHERE b.master_id = ?
            ORDER BY r.created_at DESC
            """,
            (master_id,),
        )
        return await cursor.fetchall()


async def update_review(review_id: int, rating: int | None = None, text: str | None = None) -> None:
    """Обновляет отзыв."""
    await _update_by_id("reviews", review_id, {"rating": rating, "text": text})


async def delete_review(review_id: int) -> None:
    """Удаляет отзыв."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM reviews WHERE id = ?", (review_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# CRUD: portfolio
# ---------------------------------------------------------------------------
async def create_portfolio_item(master_id: int, photo_file_id: str, caption: str | None = None) -> int:
    """Добавляет элемент в портфолио мастера."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "INSERT INTO portfolio (master_id, photo_file_id, caption) VALUES (?, ?, ?)",
            (master_id, photo_file_id, caption),
        )
        await connection.commit()
        return cursor.lastrowid


async def get_portfolio_item(item_id: int) -> aiosqlite.Row | None:
    """Возвращает элемент портфолио по id."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT * FROM portfolio WHERE id = ?", (item_id,))
        return await cursor.fetchone()


async def get_portfolio(master_id: int | None = None) -> list[aiosqlite.Row]:
    """Возвращает портфолио (все или конкретного мастера)."""
    query = "SELECT * FROM portfolio"
    params: tuple[Any, ...] = ()
    if master_id is not None:
        query += " WHERE master_id = ?"
        params = (master_id,)
    query += " ORDER BY created_at DESC"

    async with get_connection() as connection:
        cursor = await connection.execute(query, params)
        return await cursor.fetchall()


async def update_portfolio_item(
    item_id: int,
    master_id: int | None = None,
    photo_file_id: str | None = None,
    caption: str | None = None,
) -> None:
    """Обновляет элемент портфолио."""
    await _update_by_id(
        "portfolio",
        item_id,
        {"master_id": master_id, "photo_file_id": photo_file_id, "caption": caption},
    )


async def delete_portfolio_item(item_id: int) -> None:
    """Удаляет элемент портфолио."""
    async with get_connection() as connection:
        await connection.execute("DELETE FROM portfolio WHERE id = ?", (item_id,))
        await connection.commit()


# ---------------------------------------------------------------------------
# Бизнес-функции
# ---------------------------------------------------------------------------
async def get_available_slots(master_id: int, date: str) -> list[dict[str, Any]]:
    """Возвращает свободные слоты мастера на дату с учетом длительности услуг.

    Возвращаемый формат: список словарей по каждой услуге и времени старта.
    """
    target_date = _parse_date(date)
    weekday = target_date.weekday()

    # Если день полностью заблокирован, свободных слотов нет.
    blocked = await get_blocked_slots(master_id=master_id, date=date)
    if blocked:
        return []

    schedules = await get_schedules(master_id=master_id, weekday=weekday)
    services = await get_services(master_id=master_id)
    if not schedules or not services:
        return []

    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT b.datetime AS booking_datetime, s.duration_minutes AS duration
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE b.master_id = ?
              AND date(b.datetime) = ?
              AND b.status IN (?, ?)
            """,
            (master_id, date, *_BOOKING_ACTIVE_STATUSES),
        )
        existing_bookings = await cursor.fetchall()

    occupied_intervals: list[tuple[int, int]] = []
    for row in existing_bookings:
        start_dt = datetime.fromisoformat(row["booking_datetime"])
        start_minutes = _to_minutes(start_dt.time())
        end_minutes = start_minutes + int(row["duration"])
        occupied_intervals.append((start_minutes, end_minutes))

    available_slots: list[dict[str, Any]] = []

    for schedule in schedules:
        schedule_start = _to_minutes(_to_time(schedule["start_time"]))
        schedule_end = _to_minutes(_to_time(schedule["end_time"]))

        for service in services:
            duration = int(service["duration_minutes"])
            candidate = schedule_start

            while candidate + duration <= schedule_end:
                candidate_end = candidate + duration
                is_conflict = any(
                    max(candidate, booked_start) < min(candidate_end, booked_end)
                    for booked_start, booked_end in occupied_intervals
                )

                if not is_conflict:
                    start_dt = datetime.combine(target_date, time(candidate // 60, candidate % 60))
                    end_dt = datetime.combine(
                        target_date,
                        time(candidate_end // 60, candidate_end % 60),
                    )
                    available_slots.append(
                        {
                            "master_id": master_id,
                            "service_id": service["id"],
                            "service_name": service["name"],
                            "duration_minutes": duration,
                            "start_datetime": start_dt.isoformat(sep=" "),
                            "end_datetime": end_dt.isoformat(sep=" "),
                        }
                    )
                candidate += _SLOT_STEP_MINUTES

    available_slots.sort(key=lambda item: (item["start_datetime"], item["service_id"]))
    return available_slots


async def get_master_stats(master_id: int, month: int, year: int) -> dict[str, Any]:
    """Возвращает статистику мастера за указанный месяц."""
    start_date, end_date = _date_bounds(month=month, year=year)
    start_iso = start_date.isoformat(sep=" ")
    end_iso = end_date.isoformat(sep=" ")

    async with get_connection() as connection:
        status_cursor = await connection.execute(
            """
            SELECT status, COUNT(*) AS count
            FROM bookings
            WHERE master_id = ?
              AND datetime >= ?
              AND datetime < ?
            GROUP BY status
            """,
            (master_id, start_iso, end_iso),
        )
        status_rows = await status_cursor.fetchall()
        status_map = {row["status"]: int(row["count"]) for row in status_rows}

        total_bookings = sum(status_map.values())
        completed_bookings = status_map.get("completed", 0)
        cancelled_bookings = status_map.get("cancelled", 0)
        pending_bookings = status_map.get("pending", 0)
        confirmed_bookings = status_map.get("confirmed", 0)

        revenue_cursor = await connection.execute(
            """
            SELECT COALESCE(SUM(s.price), 0) AS revenue
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE b.master_id = ?
              AND b.status = 'completed'
              AND b.datetime >= ?
              AND b.datetime < ?
            """,
            (master_id, start_iso, end_iso),
        )
        revenue_row = await revenue_cursor.fetchone()
        revenue = float(revenue_row["revenue"]) if revenue_row else 0.0

        unique_clients_cursor = await connection.execute(
            """
            SELECT COUNT(DISTINCT client_id) AS unique_clients
            FROM bookings
            WHERE master_id = ?
              AND datetime >= ?
              AND datetime < ?
            """,
            (master_id, start_iso, end_iso),
        )
        unique_clients_row = await unique_clients_cursor.fetchone()
        unique_clients = int(unique_clients_row["unique_clients"]) if unique_clients_row else 0

        rating_cursor = await connection.execute(
            """
            SELECT AVG(r.rating) AS avg_rating, COUNT(r.id) AS reviews_count
            FROM reviews r
            JOIN bookings b ON b.id = r.booking_id
            WHERE b.master_id = ?
              AND b.datetime >= ?
              AND b.datetime < ?
            """,
            (master_id, start_iso, end_iso),
        )
        rating_row = await rating_cursor.fetchone()
        avg_rating = float(rating_row["avg_rating"]) if rating_row and rating_row["avg_rating"] is not None else None
        reviews_count = int(rating_row["reviews_count"]) if rating_row else 0

    completion_rate = 0.0
    if total_bookings:
        completion_rate = completed_bookings / total_bookings

    return {
        "master_id": master_id,
        "month": month,
        "year": year,
        "total_bookings": total_bookings,
        "pending_bookings": pending_bookings,
        "confirmed_bookings": confirmed_bookings,
        "cancelled_bookings": cancelled_bookings,
        "completed_bookings": completed_bookings,
        "completion_rate": completion_rate,
        "revenue": revenue,
        "unique_clients": unique_clients,
        "avg_rating": avg_rating,
        "reviews_count": reviews_count,
    }


async def get_master_extended_stats(
    master_id: int,
    start_datetime: str | None = None,
    end_datetime: str | None = None,
) -> dict[str, Any]:
    """Возвращает расширенную статистику мастера за период или за всё время."""
    conditions = ["b.master_id = ?"]
    params: list[Any] = [master_id]

    if start_datetime is not None:
        conditions.append("b.datetime >= ?")
        params.append(start_datetime)
    if end_datetime is not None:
        conditions.append("b.datetime < ?")
        params.append(end_datetime)

    where_clause = " AND ".join(conditions)

    async with get_connection() as connection:
        counts_cursor = await connection.execute(
            f"""
            SELECT
                COUNT(*) AS total_bookings,
                SUM(CASE WHEN b.status = 'completed' THEN 1 ELSE 0 END) AS completed_bookings,
                SUM(CASE WHEN b.status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_bookings
            FROM bookings b
            WHERE {where_clause}
            """,
            tuple(params),
        )
        counts_row = await counts_cursor.fetchone()

        revenue_cursor = await connection.execute(
            f"""
            SELECT COALESCE(SUM(s.price), 0) AS revenue
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE {where_clause}
              AND b.status = 'completed'
            """,
            tuple(params),
        )
        revenue_row = await revenue_cursor.fetchone()

        top_services_cursor = await connection.execute(
            f"""
            SELECT s.name AS service_name, COUNT(*) AS bookings_count
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE {where_clause}
              AND b.status != 'cancelled'
            GROUP BY s.id, s.name
            ORDER BY bookings_count DESC, s.name ASC
            LIMIT 3
            """,
            tuple(params),
        )
        top_services_rows = await top_services_cursor.fetchall()

        if start_datetime is not None:
            new_repeat_cursor = await connection.execute(
                """
                SELECT
                    SUM(
                        CASE WHEN EXISTS (
                            SELECT 1
                            FROM bookings b2
                            WHERE b2.master_id = clients.master_id
                              AND b2.client_id = clients.client_id
                              AND b2.status != 'cancelled'
                              AND b2.datetime < ?
                        )
                        THEN 1 ELSE 0 END
                    ) AS repeat_clients,
                    SUM(
                        CASE WHEN EXISTS (
                            SELECT 1
                            FROM bookings b2
                            WHERE b2.master_id = clients.master_id
                              AND b2.client_id = clients.client_id
                              AND b2.status != 'cancelled'
                              AND b2.datetime < ?
                        )
                        THEN 0 ELSE 1 END
                    ) AS new_clients
                FROM (
                    SELECT DISTINCT b.client_id, b.master_id
                    FROM bookings b
                    WHERE b.master_id = ?
                      AND b.status != 'cancelled'
                      AND b.datetime >= ?
                      AND b.datetime < ?
                ) AS clients
                """,
                (start_datetime, start_datetime, master_id, start_datetime, end_datetime),
            )
            new_repeat_row = await new_repeat_cursor.fetchone()
            new_clients = int(new_repeat_row["new_clients"] or 0)
            repeat_clients = int(new_repeat_row["repeat_clients"] or 0)
        else:
            all_time_clients_cursor = await connection.execute(
                """
                SELECT client_id, COUNT(*) AS visits
                FROM bookings
                WHERE master_id = ?
                  AND status != 'cancelled'
                GROUP BY client_id
                """,
                (master_id,),
            )
            all_time_clients = await all_time_clients_cursor.fetchall()
            new_clients = sum(1 for row in all_time_clients if int(row["visits"]) == 1)
            repeat_clients = sum(1 for row in all_time_clients if int(row["visits"]) > 1)

        rating_cursor = await connection.execute(
            f"""
            SELECT
                AVG(r.rating) AS avg_rating,
                COUNT(r.id) AS reviews_count
            FROM reviews r
            JOIN bookings b ON b.id = r.booking_id
            WHERE {where_clause}
            """,
            tuple(params),
        )
        rating_row = await rating_cursor.fetchone()

        busiest_cursor = await connection.execute(
            f"""
            SELECT CAST(strftime('%w', b.datetime) AS INTEGER) AS weekday_index, COUNT(*) AS day_count
            FROM bookings b
            WHERE {where_clause}
              AND b.status != 'cancelled'
            GROUP BY weekday_index
            ORDER BY day_count DESC, weekday_index ASC
            LIMIT 1
            """,
            tuple(params),
        )
        busiest_row = await busiest_cursor.fetchone()

    top_services = [
        {
            "service_name": row["service_name"],
            "bookings_count": int(row["bookings_count"]),
        }
        for row in top_services_rows
    ]

    return {
        "total_bookings": int(counts_row["total_bookings"] or 0),
        "completed_bookings": int(counts_row["completed_bookings"] or 0),
        "cancelled_bookings": int(counts_row["cancelled_bookings"] or 0),
        "revenue": float(revenue_row["revenue"] or 0),
        "top_services": top_services,
        "new_clients": int(new_clients),
        "repeat_clients": int(repeat_clients),
        "avg_rating": float(rating_row["avg_rating"]) if rating_row["avg_rating"] is not None else None,
        "reviews_count": int(rating_row["reviews_count"] or 0),
        "busiest_weekday_index": int(busiest_row["weekday_index"]) if busiest_row is not None else None,
        "busiest_weekday_count": int(busiest_row["day_count"]) if busiest_row is not None else 0,
    }


async def get_upcoming_appointments(limit: int = 20) -> list[aiosqlite.Row]:
    """Совместимость со старым кодом: ближайшие подтвержденные/ожидающие записи."""
    now_iso = datetime.now().isoformat(sep=" ")

    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT b.*
            FROM bookings b
            WHERE b.status IN (?, ?)
              AND b.datetime >= ?
            ORDER BY b.datetime ASC
            LIMIT ?
            """,
            (_BOOKING_ACTIVE_STATUSES[0], _BOOKING_ACTIVE_STATUSES[1], now_iso, limit),
        )
        return await cursor.fetchall()


async def get_master_bookings_between(
    master_id: int,
    start_datetime: str,
    end_datetime: str,
) -> list[aiosqlite.Row]:
    """Возвращает записи мастера за период с деталями клиента и услуги."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                b.*,
                c.name AS client_name,
                c.username AS client_username,
                c.telegram_id AS client_telegram_id,
                s.name AS service_name,
                s.duration_minutes AS service_duration,
                s.price AS service_price
            FROM bookings b
            JOIN clients c ON c.id = b.client_id
            JOIN services s ON s.id = b.service_id
            WHERE b.master_id = ?
              AND b.datetime >= ?
              AND b.datetime < ?
              AND b.status IN ('pending', 'confirmed', 'completed')
            ORDER BY b.datetime ASC
            """,
            (master_id, start_datetime, end_datetime),
        )
        return await cursor.fetchall()


async def upsert_schedule_for_weekday(
    master_id: int,
    weekday: int,
    start_time: str,
    end_time: str,
) -> int:
    """Создает или обновляет рабочие часы мастера на день недели."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "SELECT id FROM schedules WHERE master_id = ? AND weekday = ? LIMIT 1",
            (master_id, weekday),
        )
        row = await cursor.fetchone()
        if row is None:
            insert_cursor = await connection.execute(
                """
                INSERT INTO schedules (master_id, weekday, start_time, end_time)
                VALUES (?, ?, ?, ?)
                """,
                (master_id, weekday, start_time, end_time),
            )
            await connection.commit()
            return insert_cursor.lastrowid

        schedule_id = int(row["id"])
        await connection.execute(
            """
            UPDATE schedules
            SET start_time = ?, end_time = ?
            WHERE id = ?
            """,
            (start_time, end_time, schedule_id),
        )
        await connection.commit()
        return schedule_id


async def find_clients_by_name_or_username(query: str, limit: int = 20) -> list[aiosqlite.Row]:
    """Ищет клиентов по имени или username (частичное совпадение)."""
    normalized = query.lstrip("@").strip()
    pattern = f"%{normalized}%"
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT *
            FROM clients
            WHERE name LIKE ? OR username LIKE ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (pattern, pattern, limit),
        )
        return await cursor.fetchall()


async def append_client_note(client_id: int, note: str) -> None:
    """Добавляет заметку к существующим заметкам клиента."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "SELECT notes FROM clients WHERE id = ?",
            (client_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return

        now = datetime.now().strftime("%d.%m.%Y %H:%M")
        prefix = f"[{now}] {note.strip()}"
        current = row["notes"] or ""
        updated = f"{current}\n{prefix}".strip() if current else prefix

        await connection.execute(
            "UPDATE clients SET notes = ? WHERE id = ?",
            (updated, client_id),
        )
        await connection.commit()


async def get_client_upcoming_bookings(client_id: int) -> list[aiosqlite.Row]:
    """Возвращает предстоящие записи клиента с данными мастера и услуги."""
    now_iso = datetime.now().isoformat(sep=" ")
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                b.*,
                m.name AS master_name,
                m.telegram_id AS master_telegram_id,
                s.name AS service_name,
                s.duration_minutes AS service_duration,
                s.price AS service_price
            FROM bookings b
            JOIN masters m ON m.id = b.master_id
            JOIN services s ON s.id = b.service_id
            WHERE b.client_id = ?
              AND b.status IN ('pending', 'confirmed')
              AND b.datetime >= ?
            ORDER BY b.datetime ASC
            """,
            (client_id, now_iso),
        )
        return await cursor.fetchall()


async def get_booking_details(booking_id: int) -> aiosqlite.Row | None:
    """Возвращает запись с деталями мастера/услуги/клиента."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                b.*,
                c.name AS client_name,
                c.telegram_id AS client_telegram_id,
                m.name AS master_name,
                m.telegram_id AS master_telegram_id,
                s.name AS service_name,
                s.duration_minutes AS service_duration,
                s.price AS service_price
            FROM bookings b
            JOIN clients c ON c.id = b.client_id
            JOIN masters m ON m.id = b.master_id
            JOIN services s ON s.id = b.service_id
            WHERE b.id = ?
            """,
            (booking_id,),
        )
        return await cursor.fetchone()


async def set_booking_reminder_flag(booking_id: int, flag: int) -> None:
    """Устанавливает битовый флаг в поле reminder_sent у записи."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "SELECT reminder_sent FROM bookings WHERE id = ?",
            (booking_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return
        value = int(row["reminder_sent"] or 0) | flag
        await connection.execute(
            "UPDATE bookings SET reminder_sent = ? WHERE id = ?",
            (value, booking_id),
        )
        await connection.commit()


async def has_booking_reminder_flag(booking_id: int, flag: int) -> bool:
    """Проверяет наличие битового флага у записи."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            "SELECT reminder_sent FROM bookings WHERE id = ?",
            (booking_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return False
        return (int(row["reminder_sent"] or 0) & flag) == flag


async def get_waitlist_for_open_slot(master_id: int, service_id: int, preferred_date: str) -> list[aiosqlite.Row]:
    """Возвращает кандидатов из waitlist для освободившегося окна."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                w.*,
                c.name AS client_name,
                c.telegram_id AS client_telegram_id
            FROM waitlist w
            JOIN clients c ON c.id = w.client_id
            WHERE w.master_id = ?
              AND w.service_id = ?
              AND w.preferred_date = ?
            ORDER BY w.created_at ASC
            """,
            (master_id, service_id, preferred_date),
        )
        return await cursor.fetchall()


async def mark_client_reengagement_sent(client_id: int, sent_at: str) -> None:
    """Сохраняет время последней реактивационной рассылки для клиента."""
    async with get_connection() as connection:
        await connection.execute(
            "UPDATE clients SET last_reengagement_sent_at = ? WHERE id = ?",
            (sent_at, client_id),
        )
        await connection.commit()


async def get_masters_admin_overview(month: int, year: int) -> list[aiosqlite.Row]:
    """Возвращает список мастеров с метриками для админ-панели."""
    start_date = datetime(year, month, 1)
    if month == 12:
        end_date = datetime(year + 1, 1, 1)
    else:
        end_date = datetime(year, month + 1, 1)

    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                m.id,
                m.telegram_id,
                m.name,
                m.speciality,
                m.bio,
                m.is_active,
                COALESCE(month_bookings.bookings_count, 0) AS bookings_count_month,
                rating.avg_rating AS avg_rating
            FROM masters m
            LEFT JOIN (
                SELECT master_id, COUNT(*) AS bookings_count
                FROM bookings
                WHERE datetime >= ? AND datetime < ?
                GROUP BY master_id
            ) AS month_bookings ON month_bookings.master_id = m.id
            LEFT JOIN (
                SELECT b.master_id, AVG(r.rating) AS avg_rating
                FROM reviews r
                JOIN bookings b ON b.id = r.booking_id
                GROUP BY b.master_id
            ) AS rating ON rating.master_id = m.id
            ORDER BY m.id ASC
            """,
            (start_date.isoformat(sep=" "), end_date.isoformat(sep=" ")),
        )
        return await cursor.fetchall()


async def get_master_rankings(limit: int = 10) -> dict[str, list[aiosqlite.Row]]:
    """Возвращает рейтинги мастеров по выручке, оценкам и клиентам."""
    async with get_connection() as connection:
        revenue_cursor = await connection.execute(
            """
            SELECT
                m.id AS master_id,
                m.name AS master_name,
                COALESCE(SUM(s.price), 0) AS revenue
            FROM masters m
            LEFT JOIN bookings b ON b.master_id = m.id AND b.status = 'completed'
            LEFT JOIN services s ON s.id = b.service_id
            GROUP BY m.id, m.name
            ORDER BY revenue DESC, m.name ASC
            LIMIT ?
            """,
            (limit,),
        )
        revenue_rows = await revenue_cursor.fetchall()

        rating_cursor = await connection.execute(
            """
            SELECT
                m.id AS master_id,
                m.name AS master_name,
                AVG(r.rating) AS avg_rating,
                COUNT(r.id) AS reviews_count
            FROM masters m
            LEFT JOIN bookings b ON b.master_id = m.id
            LEFT JOIN reviews r ON r.booking_id = b.id
            GROUP BY m.id, m.name
            HAVING reviews_count > 0
            ORDER BY avg_rating DESC, reviews_count DESC, m.name ASC
            LIMIT ?
            """,
            (limit,),
        )
        rating_rows = await rating_cursor.fetchall()

        clients_cursor = await connection.execute(
            """
            SELECT
                m.id AS master_id,
                m.name AS master_name,
                COUNT(DISTINCT b.client_id) AS clients_count
            FROM masters m
            LEFT JOIN bookings b ON b.master_id = m.id AND b.status != 'cancelled'
            GROUP BY m.id, m.name
            ORDER BY clients_count DESC, m.name ASC
            LIMIT ?
            """,
            (limit,),
        )
        clients_rows = await clients_cursor.fetchall()

    return {
        "by_revenue": revenue_rows,
        "by_rating": rating_rows,
        "by_clients": clients_rows,
    }


async def transfer_bookings_to_master_by_date(
    source_master_id: int,
    target_master_id: int,
    date_value: str,
) -> list[aiosqlite.Row]:
    """Переносит активные записи на дату между мастерами и возвращает данные для уведомлений."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                b.id AS booking_id,
                b.datetime,
                c.telegram_id AS client_telegram_id
            FROM bookings b
            JOIN clients c ON c.id = b.client_id
            WHERE b.master_id = ?
              AND date(b.datetime) = ?
              AND b.status IN ('pending', 'confirmed')
            ORDER BY b.datetime ASC
            """,
            (source_master_id, date_value),
        )
        rows = await cursor.fetchall()

        await connection.execute(
            """
            UPDATE bookings
            SET master_id = ?, reminder_sent = 0
            WHERE master_id = ?
              AND date(datetime) = ?
              AND status IN ('pending', 'confirmed')
            """,
            (target_master_id, source_master_id, date_value),
        )
        await connection.commit()

    return rows


async def get_admin_overall_stats(
    start_datetime: str | None = None,
    end_datetime: str | None = None,
) -> dict[str, Any]:
    """Возвращает общую статистику по системе за период."""
    booking_conditions = ["1=1"]
    booking_params: list[Any] = []

    if start_datetime is not None:
        booking_conditions.append("b.datetime >= ?")
        booking_params.append(start_datetime)
    if end_datetime is not None:
        booking_conditions.append("b.datetime < ?")
        booking_params.append(end_datetime)
    booking_where = " AND ".join(booking_conditions)

    clients_conditions = ["1=1"]
    clients_params: list[Any] = []
    if start_datetime is not None:
        clients_conditions.append("c.created_at >= ?")
        clients_params.append(start_datetime)
    if end_datetime is not None:
        clients_conditions.append("c.created_at < ?")
        clients_params.append(end_datetime)
    clients_where = " AND ".join(clients_conditions)

    rating_conditions = ["1=1"]
    rating_params: list[Any] = []
    if start_datetime is not None:
        rating_conditions.append("r.created_at >= ?")
        rating_params.append(start_datetime)
    if end_datetime is not None:
        rating_conditions.append("r.created_at < ?")
        rating_params.append(end_datetime)
    rating_where = " AND ".join(rating_conditions)

    async with get_connection() as connection:
        summary_cursor = await connection.execute(
            f"""
            SELECT
                COUNT(*) AS total_bookings,
                SUM(CASE WHEN b.status = 'completed' THEN 1 ELSE 0 END) AS completed_bookings,
                SUM(CASE WHEN b.status = 'cancelled' THEN 1 ELSE 0 END) AS cancelled_bookings
            FROM bookings b
            WHERE {booking_where}
            """,
            tuple(booking_params),
        )
        summary_row = await summary_cursor.fetchone()

        revenue_cursor = await connection.execute(
            f"""
            SELECT COALESCE(SUM(s.price), 0) AS revenue
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE {booking_where}
              AND b.status = 'completed'
            """,
            tuple(booking_params),
        )
        revenue_row = await revenue_cursor.fetchone()

        new_clients_cursor = await connection.execute(
            f"""
            SELECT COUNT(*) AS new_clients
            FROM clients c
            WHERE {clients_where}
            """,
            tuple(clients_params),
        )
        new_clients_row = await new_clients_cursor.fetchone()

        rating_cursor = await connection.execute(
            f"""
            SELECT AVG(r.rating) AS avg_rating, COUNT(*) AS reviews_count
            FROM reviews r
            WHERE {rating_where}
            """,
            tuple(rating_params),
        )
        rating_row = await rating_cursor.fetchone()

        top_services_cursor = await connection.execute(
            f"""
            SELECT s.name AS service_name, COUNT(*) AS bookings_count
            FROM bookings b
            JOIN services s ON s.id = b.service_id
            WHERE {booking_where}
              AND b.status != 'cancelled'
            GROUP BY s.id, s.name
            ORDER BY bookings_count DESC, s.name ASC
            LIMIT 3
            """,
            tuple(booking_params),
        )
        top_services_rows = await top_services_cursor.fetchall()

        busiest_cursor = await connection.execute(
            f"""
            SELECT CAST(strftime('%w', b.datetime) AS INTEGER) AS weekday_index, COUNT(*) AS day_count
            FROM bookings b
            WHERE {booking_where}
              AND b.status != 'cancelled'
            GROUP BY weekday_index
            ORDER BY day_count DESC, weekday_index ASC
            LIMIT 1
            """,
            tuple(booking_params),
        )
        busiest_row = await busiest_cursor.fetchone()

    top_services = [
        {"service_name": row["service_name"], "bookings_count": int(row["bookings_count"] or 0)}
        for row in top_services_rows
    ]

    return {
        "total_bookings": int(summary_row["total_bookings"] or 0),
        "completed_bookings": int(summary_row["completed_bookings"] or 0),
        "cancelled_bookings": int(summary_row["cancelled_bookings"] or 0),
        "revenue": float(revenue_row["revenue"] or 0),
        "new_clients": int(new_clients_row["new_clients"] or 0),
        "avg_rating": float(rating_row["avg_rating"]) if rating_row["avg_rating"] is not None else None,
        "reviews_count": int(rating_row["reviews_count"] or 0),
        "top_services": top_services,
        "busiest_weekday_index": int(busiest_row["weekday_index"]) if busiest_row is not None else None,
    }


async def get_bookings_export_rows(
    start_datetime: str | None = None,
    end_datetime: str | None = None,
) -> list[aiosqlite.Row]:
    """Возвращает записи для CSV-выгрузки за период."""
    conditions = ["1=1"]
    params: list[Any] = []
    if start_datetime is not None:
        conditions.append("b.datetime >= ?")
        params.append(start_datetime)
    if end_datetime is not None:
        conditions.append("b.datetime < ?")
        params.append(end_datetime)
    where_clause = " AND ".join(conditions)

    async with get_connection() as connection:
        cursor = await connection.execute(
            f"""
            SELECT
                b.id,
                b.datetime,
                b.status,
                c.name AS client_name,
                c.username AS client_username,
                c.phone AS client_phone,
                m.name AS master_name,
                s.name AS service_name,
                s.duration_minutes AS service_duration,
                s.price AS service_price
            FROM bookings b
            JOIN clients c ON c.id = b.client_id
            JOIN masters m ON m.id = b.master_id
            JOIN services s ON s.id = b.service_id
            WHERE {where_clause}
            ORDER BY b.datetime ASC
            """,
            tuple(params),
        )
        return await cursor.fetchall()


async def get_clients_admin_page(page: int, per_page: int = 10) -> tuple[list[aiosqlite.Row], int]:
    """Возвращает страницу клиентов с агрегатами и общее количество."""
    safe_page = max(page, 1)
    offset = (safe_page - 1) * per_page

    async with get_connection() as connection:
        total_cursor = await connection.execute("SELECT COUNT(*) AS total FROM clients")
        total_row = await total_cursor.fetchone()
        total = int(total_row["total"] or 0)

        cursor = await connection.execute(
            """
            SELECT
                c.id,
                c.name,
                c.username,
                c.phone,
                c.is_banned,
                c.notes,
                SUM(CASE WHEN b.status = 'completed' THEN 1 ELSE 0 END) AS visits_count,
                MAX(CASE WHEN b.status = 'completed' THEN b.datetime END) AS last_visit
            FROM clients c
            LEFT JOIN bookings b ON b.client_id = c.id
            GROUP BY c.id, c.name, c.username, c.phone, c.is_banned, c.notes
            ORDER BY c.id DESC
            LIMIT ? OFFSET ?
            """,
            (per_page, offset),
        )
        rows = await cursor.fetchall()

    return rows, total


async def get_client_admin_card(client_id: int) -> aiosqlite.Row | None:
    """Возвращает карточку клиента с агрегатами для админ-панели."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                c.id,
                c.name,
                c.username,
                c.phone,
                c.notes,
                c.is_banned,
                SUM(CASE WHEN b.status = 'completed' THEN 1 ELSE 0 END) AS visits_count,
                MAX(CASE WHEN b.status = 'completed' THEN b.datetime END) AS last_visit,
                AVG(r.rating) AS avg_given_rating
            FROM clients c
            LEFT JOIN bookings b ON b.client_id = c.id
            LEFT JOIN reviews r ON r.booking_id = b.id
            WHERE c.id = ?
            GROUP BY c.id, c.name, c.username, c.phone, c.notes, c.is_banned
            """,
            (client_id,),
        )
        return await cursor.fetchone()


async def get_all_clients_for_export() -> list[aiosqlite.Row]:
    """Возвращает полный список клиентов с агрегатами для Excel-выгрузки."""
    async with get_connection() as connection:
        cursor = await connection.execute(
            """
            SELECT
                c.id,
                c.name AS full_name,
                c.phone,
                c.username,
                c.visit_count,
                COALESCE(SUM(CASE WHEN b.status = 'completed' THEN s.price ELSE 0 END), 0) AS total_spent,
                MAX(CASE WHEN b.status = 'completed' THEN b.datetime END) AS last_visit,
                AVG(r.rating) AS avg_rating,
                c.is_banned,
                c.created_at
            FROM clients c
            LEFT JOIN bookings b ON b.client_id = c.id
            LEFT JOIN services s ON s.id = b.service_id
            LEFT JOIN reviews r ON r.booking_id = b.id
            GROUP BY c.id, c.name, c.phone, c.username, c.visit_count, c.is_banned, c.created_at
            ORDER BY c.id ASC
            """
        )
        return await cursor.fetchall()


async def get_setting(key: str) -> str | None:
    """Возвращает значение настройки по ключу."""
    async with get_connection() as connection:
        cursor = await connection.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cursor.fetchone()
        if row is None:
            return None
        return row["value"]


async def set_setting(key: str, value: str) -> None:
    """Сохраняет значение настройки по ключу (upsert)."""
    async with get_connection() as connection:
        await connection.execute(
            """
            INSERT INTO settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await connection.commit()


async def get_mailing_recipients(segment: str, master_id: int | None = None) -> list[aiosqlite.Row]:
    """Возвращает получателей рассылки по сегменту."""
    async with get_connection() as connection:
        if segment == "all":
            cursor = await connection.execute(
                """
                SELECT id, telegram_id, name
                FROM clients
                WHERE telegram_id IS NOT NULL
                ORDER BY id ASC
                """
            )
            return await cursor.fetchall()

        if segment == "inactive_30":
            cutoff = (datetime.now() - timedelta(days=30)).isoformat(sep=" ")
            cursor = await connection.execute(
                """
                SELECT c.id, c.telegram_id, c.name
                FROM clients c
                LEFT JOIN bookings b ON b.client_id = c.id AND b.status = 'completed'
                GROUP BY c.id, c.telegram_id, c.name
                HAVING MAX(b.datetime) IS NOT NULL AND MAX(b.datetime) <= ?
                ORDER BY c.id ASC
                """,
                (cutoff,),
            )
            return await cursor.fetchall()

        if segment == "once":
            cursor = await connection.execute(
                """
                SELECT c.id, c.telegram_id, c.name
                FROM clients c
                JOIN bookings b ON b.client_id = c.id AND b.status = 'completed'
                GROUP BY c.id, c.telegram_id, c.name
                HAVING COUNT(*) = 1
                ORDER BY c.id ASC
                """
            )
            return await cursor.fetchall()

        if segment == "master" and master_id is not None:
            cursor = await connection.execute(
                """
                SELECT DISTINCT c.id, c.telegram_id, c.name
                FROM clients c
                JOIN bookings b ON b.client_id = c.id
                WHERE b.master_id = ?
                  AND c.telegram_id IS NOT NULL
                ORDER BY c.id ASC
                """,
                (master_id,),
            )
            return await cursor.fetchall()

    return []
