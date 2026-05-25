"""Панель мастера: расписание, услуги, блокировки, часы работы, портфолио."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from database import (
    append_client_note,
    create_blocked_slot,
    create_portfolio_item,
    create_service,
    delete_service,
    find_clients_by_name_or_username,
    get_master_bookings_between,
    get_master_by_telegram_id,
    get_master_extended_stats,
    get_services,
    update_service,
    upsert_schedule_for_weekday,
)
from keyboards.master_kb import master_main_keyboard
from utils.message_manager import edit_or_answer_callback, safe_delete

router = Router(name="master")

_WEEKDAY_LABELS = {
    0: "Понедельник",
    1: "Вторник",
    2: "Среда",
    3: "Четверг",
    4: "Пятница",
    5: "Суббота",
    6: "Воскресенье",
}


class MasterStates(StatesGroup):
    """FSM-состояния панели мастера."""

    block_date_select = State()
    block_date_custom_reason = State()
    service_add_name = State()
    service_add_duration = State()
    service_add_price = State()
    service_edit_values = State()
    workday_time_range = State()
    portfolio_photo = State()
    portfolio_photo_upload = State()
    portfolio_caption = State()
    note_client_query = State()
    note_text = State()


async def _send_fsm_prompt(message: Message, state: FSMContext, text: str, reply_markup=None) -> None:
    """Удаляет предыдущие сообщения FSM и отправляет следующий шаг."""
    data = await state.get_data()
    last_id = data.get("last_bot_message_id")
    if last_id:
        try:
            await message.bot.delete_message(message.chat.id, int(last_id))
        except Exception:
            pass
    await safe_delete(message)
    sent = await message.answer(text, reply_markup=reply_markup)
    await state.update_data(last_bot_message_id=sent.message_id)


async def _master_from_message(message: Message) -> Any | None:
    """Проверяет доступ и возвращает профиль мастера."""
    master = await get_master_by_telegram_id(message.from_user.id)
    if master is None or int(master["is_active"]) != 1:
        await message.answer("Доступ к панели мастера закрыт.")
        return None
    return master


async def _master_from_callback(callback: CallbackQuery) -> Any | None:
    """Проверяет доступ по callback."""
    master = await get_master_by_telegram_id(callback.from_user.id)
    if master is None or int(master["is_active"]) != 1:
        await callback.answer("Нет доступа", show_alert=True)
        return None
    return master


def _build_block_dates_kb(days: int = 14) -> InlineKeyboardMarkup:
    """Кнопки выбора даты блокировки."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    today = datetime.now().date()
    weekday_short = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]

    for offset in range(days):
        current = today + timedelta(days=offset)
        label = f"{current.strftime('%d.%m')} ({weekday_short[current.weekday()]})"
        row.append(
            InlineKeyboardButton(
                text=label,
                callback_data=f"master:blockdate:{current.isoformat()}",
            )
        )
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="Отмена", callback_data="master:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_block_reason_kb() -> InlineKeyboardMarkup:
    """Кнопки причин блокировки даты."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Выходной", callback_data="master:blockreason:Выходной"),
                InlineKeyboardButton(text="Отпуск", callback_data="master:blockreason:Отпуск"),
            ],
            [InlineKeyboardButton(text="Другая причина", callback_data="master:blockreason:other")],
            [InlineKeyboardButton(text="Отмена", callback_data="master:cancel")],
        ]
    )


def _build_services_manage_kb() -> InlineKeyboardMarkup:
    """Главное меню управления услугами."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Добавить услугу", callback_data="master:service:add")],
            [InlineKeyboardButton(text="Редактировать услугу", callback_data="master:service:edit")],
            [InlineKeyboardButton(text="Удалить услугу", callback_data="master:service:delete")],
            [InlineKeyboardButton(text="Отмена", callback_data="master:cancel")],
        ]
    )


def _build_services_select_kb(services: list[Any], action: str) -> InlineKeyboardMarkup:
    """Кнопки выбора услуги для редактирования/удаления."""
    rows = []
    for service in services:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{service['name']} · {service['duration_minutes']} мин · {service['price']} ₽",
                    callback_data=f"master:service:{action}:{service['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="Отмена", callback_data="master:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_weekday_kb() -> InlineKeyboardMarkup:
    """Кнопки выбора дня недели для рабочих часов."""
    rows = [
        [
            InlineKeyboardButton(text="Пн", callback_data="master:workday:0"),
            InlineKeyboardButton(text="Вт", callback_data="master:workday:1"),
            InlineKeyboardButton(text="Ср", callback_data="master:workday:2"),
            InlineKeyboardButton(text="Чт", callback_data="master:workday:3"),
        ],
        [
            InlineKeyboardButton(text="Пт", callback_data="master:workday:4"),
            InlineKeyboardButton(text="Сб", callback_data="master:workday:5"),
            InlineKeyboardButton(text="Вс", callback_data="master:workday:6"),
        ],
        [InlineKeyboardButton(text="Отмена", callback_data="master:cancel")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_clients_select_kb(clients: list[Any]) -> InlineKeyboardMarkup:
    """Кнопки выбора клиента для заметки."""
    rows = []
    for client in clients:
        uname = f" @{client['username']}" if client["username"] else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{client['name']}{uname}",
                    callback_data=f"master:noteclient:{client['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="Отмена", callback_data="master:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_portfolio_actions_kb() -> InlineKeyboardMarkup:
    """Кнопки раздела портфолио мастера."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="➕ Добавить фото", callback_data="master:portfolio:add")],
            [InlineKeyboardButton(text="Отмена", callback_data="master:cancel")],
        ]
    )


def _build_portfolio_caption_kb() -> InlineKeyboardMarkup:
    """Кнопки для шага ввода подписи к фото."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Пропустить подпись", callback_data="master:portfolio:skip_caption")],
            [InlineKeyboardButton(text="Отмена", callback_data="master:cancel")],
        ]
    )


def _parse_time_range(value: str) -> tuple[str, str] | None:
    """Парсит интервал рабочего времени HH:MM-HH:MM."""
    cleaned = value.strip()
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)", cleaned)
    if not match:
        return None
    start_time = f"{match.group(1)}:{match.group(2)}"
    end_time = f"{match.group(3)}:{match.group(4)}"
    if start_time >= end_time:
        return None
    return start_time, end_time


def _format_schedule_rows(rows: list[Any], title: str) -> str:
    """Форматирует список записей мастера."""
    if not rows:
        return f"{title}\nЗаписей нет."

    lines = [title]
    for item in rows:
        dt_value = datetime.fromisoformat(item["datetime"]).strftime("%d.%m %H:%M")
        status = item["status"]
        client_name = item["client_name"]
        service_name = item["service_name"]
        lines.append(f"• {dt_value} — {client_name}, {service_name} ({status})")
    return "\n".join(lines)


def _build_stats_period_kb() -> InlineKeyboardMarkup:
    """Кнопки выбора периода статистики."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Этот месяц", callback_data="master:stats:current"),
                InlineKeyboardButton(text="Прошлый месяц", callback_data="master:stats:previous"),
            ],
            [InlineKeyboardButton(text="Всё время", callback_data="master:stats:all")],
        ]
    )


def _month_bounds(base_date: datetime) -> tuple[datetime, datetime]:
    """Возвращает границы месяца [start, end)."""
    start = base_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def _period_params(period: str) -> tuple[str, str | None, str | None]:
    """Готовит подпись периода и границы для запросов."""
    now = datetime.now()
    if period == "previous":
        current_start, _ = _month_bounds(now)
        previous_base = current_start - timedelta(days=1)
        prev_start, prev_end = _month_bounds(previous_base)
        return (
            f"{prev_start.strftime('%m.%Y')}",
            prev_start.isoformat(sep=" "),
            prev_end.isoformat(sep=" "),
        )
    if period == "all":
        return ("всё время", None, None)

    cur_start, cur_end = _month_bounds(now)
    return (
        f"{cur_start.strftime('%m.%Y')}",
        cur_start.isoformat(sep=" "),
        cur_end.isoformat(sep=" "),
    )


def _weekday_name_from_sqlite_index(index: int | None) -> str:
    """Преобразует индекс дня SQLite (%w) в русское название."""
    if index is None:
        return "—"
    mapping = {
        0: "Воскресенье",
        1: "Понедельник",
        2: "Вторник",
        3: "Среда",
        4: "Четверг",
        5: "Пятница",
        6: "Суббота",
    }
    return mapping.get(index, "—")


def _format_master_stats_text(period_label: str, stats: dict[str, Any]) -> str:
    """Форматирует красивое сообщение статистики мастера."""
    top_services = stats["top_services"]
    if top_services:
        top_lines = []
        for idx, item in enumerate(top_services, start=1):
            top_lines.append(f"{idx}. {item['service_name']} — {item['bookings_count']}")
        top_text = "\n".join(top_lines)
    else:
        top_text = "Нет данных"

    avg_rating = "—" if stats["avg_rating"] is None else f"{stats['avg_rating']:.2f}"
    busiest_day = _weekday_name_from_sqlite_index(stats["busiest_weekday_index"])
    busiest_count = stats["busiest_weekday_count"]

    return (
        "📊 Статистика мастера\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🗓 Период: {period_label}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📌 Записи: всего {stats['total_bookings']} | выполнено {stats['completed_bookings']} | отменено {stats['cancelled_bookings']}\n"
        f"💰 Выручка: {stats['revenue']:.2f} ₽\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🔥 Топ-3 услуги:\n{top_text}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"👥 Клиенты: новых {stats['new_clients']} | повторных {stats['repeat_clients']}\n"
        f"⭐ Средняя оценка: {avg_rating} ({stats['reviews_count']} отзывов)\n"
        f"📅 Самый загруженный день: {busiest_day} ({busiest_count} записей)"
    )


@router.message(CommandStart(magic=F.args == "master"))
@router.message(Command("master"))
@router.message(Command("мастер"))
async def master_start(message: Message, state: FSMContext) -> None:
    """Команда входа в панель мастера."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await message.answer(
        f"Панель мастера открыта: {master['name']}\nВыберите раздел:",
        reply_markup=master_main_keyboard(),
    )


@router.message(F.text == "Расписание сегодня")
async def schedule_today(message: Message) -> None:
    """Показывает расписание мастера на текущий день."""
    master = await _master_from_message(message)
    if master is None:
        return

    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    rows = await get_master_bookings_between(master["id"], start.isoformat(sep=" "), end.isoformat(sep=" "))
    await message.answer(_format_schedule_rows(rows, "Расписание на сегодня:"))


@router.message(F.text == "Расписание на неделю")
async def schedule_week(message: Message) -> None:
    """Показывает расписание мастера на 7 дней вперед."""
    master = await _master_from_message(message)
    if master is None:
        return

    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=7)
    rows = await get_master_bookings_between(master["id"], start.isoformat(sep=" "), end.isoformat(sep=" "))
    await message.answer(_format_schedule_rows(rows, "Расписание на 7 дней:"))


@router.message(F.text == "Заблокировать дату")
async def block_date_start(message: Message, state: FSMContext) -> None:
    """Запускает сценарий блокировки даты."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.set_state(MasterStates.block_date_select)
    await message.answer("Выберите дату для блокировки:", reply_markup=_build_block_dates_kb())


@router.callback_query(F.data.startswith("master:blockdate:"))
async def block_date_choose(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор даты блокировки."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return

    date_value = callback.data.split(":")[2]
    await state.update_data(master_id=master["id"], blocked_date=date_value)
    await edit_or_answer_callback(
        callback,
        f"Выбрана дата: {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')}\nУкажите причину:",
        reply_markup=_build_block_reason_kb(),
    )


@router.callback_query(F.data.startswith("master:blockreason:"))
async def block_date_reason(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор причины блокировки."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return

    reason = callback.data.replace("master:blockreason:", "", 1)
    data = await state.get_data()
    date_value = data.get("blocked_date")
    if not date_value:
        await callback.answer("Сессия устарела", show_alert=True)
        await state.clear()
        return

    if reason == "other":
        await state.set_state(MasterStates.block_date_custom_reason)
        await edit_or_answer_callback(callback, "Введите причину блокировки (например: отпуск, больничный):")
        return

    await create_blocked_slot(master_id=master["id"], date=date_value, reason=reason)
    await state.clear()
    await edit_or_answer_callback(
        callback,
        f"Дата {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')} заблокирована ({reason})."
    )


@router.message(MasterStates.block_date_custom_reason)
async def block_date_custom_reason(message: Message, state: FSMContext) -> None:
    """Сохраняет произвольную причину блокировки."""
    master = await _master_from_message(message)
    if master is None:
        return
    data = await state.get_data()
    date_value = data.get("blocked_date")
    if not date_value:
        await message.answer("Сессия устарела. Запустите заново.")
        await state.clear()
        return
    reason = message.text.strip() if message.text else "Занято"
    await create_blocked_slot(master_id=master["id"], date=date_value, reason=reason)
    await state.clear()
    await message.answer(
        f"Дата {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')} заблокирована ({reason})."
    )


@router.message(F.text == "Управление услугами")
async def services_manage_start(message: Message) -> None:
    """Открывает раздел управления услугами."""
    master = await _master_from_message(message)
    if master is None:
        return
    await message.answer("Управление услугами:", reply_markup=_build_services_manage_kb())


@router.callback_query(F.data == "master:service:add")
async def service_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт добавления услуги."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await state.set_state(MasterStates.service_add_name)
    await edit_or_answer_callback(callback, "Введите название услуги:")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(MasterStates.service_add_name)
async def service_add_name(message: Message, state: FSMContext) -> None:
    """Шаг ввода названия новой услуги."""
    master = await _master_from_message(message)
    if master is None:
        return
    name = (message.text or "").strip()
    if not name:
        await _send_fsm_prompt(message, state, "Название не может быть пустым. Введите снова:")
        return
    await state.update_data(service_name=name, master_id=master["id"])
    await state.set_state(MasterStates.service_add_duration)
    await _send_fsm_prompt(message, state, "Введите длительность в минутах (например, 60):")


@router.message(MasterStates.service_add_duration)
async def service_add_duration(message: Message, state: FSMContext) -> None:
    """Шаг ввода длительности новой услуги."""
    text = (message.text or "").strip()
    if not text.isdigit() or int(text) <= 0:
        await _send_fsm_prompt(message, state, "Введите корректную длительность (целое число минут):")
        return
    await state.update_data(service_duration=int(text))
    await state.set_state(MasterStates.service_add_price)
    await _send_fsm_prompt(message, state, "Введите цену услуги (например, 1500):")


@router.message(MasterStates.service_add_price)
async def service_add_price(message: Message, state: FSMContext) -> None:
    """Шаг ввода цены и сохранение услуги."""
    data = await state.get_data()
    text = (message.text or "").replace(",", ".").strip()
    try:
        price = float(text)
    except ValueError:
        await _send_fsm_prompt(message, state, "Введите корректную цену (число):")
        return
    if price <= 0:
        await _send_fsm_prompt(message, state, "Цена должна быть больше 0:")
        return

    await create_service(
        master_id=int(data["master_id"]),
        name=data["service_name"],
        duration_minutes=int(data["service_duration"]),
        price=price,
    )
    await state.clear()
    await message.answer("Услуга добавлена.")


@router.callback_query(F.data == "master:service:edit")
async def service_edit_start(callback: CallbackQuery) -> None:
    """Показывает список услуг для редактирования."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    services = await get_services(master_id=master["id"])
    if not services:
        await callback.answer("Услуг пока нет", show_alert=True)
        return
    await edit_or_answer_callback(
        callback,
        "Выберите услугу для редактирования:",
        reply_markup=_build_services_select_kb(services, action="edit"),
    )


@router.callback_query(F.data.startswith("master:service:edit:"))
async def service_edit_choose(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор услуги и ввод новых данных."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    service_id = int(callback.data.split(":")[3])
    await state.clear()
    await state.update_data(master_id=master["id"], service_id=service_id)
    await state.set_state(MasterStates.service_edit_values)
    await edit_or_answer_callback(callback, "Введите новые данные в формате: Название;Длительность;Цена")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(MasterStates.service_edit_values)
async def service_edit_values(message: Message, state: FSMContext) -> None:
    """Редактирует услугу по формату одной строкой."""
    data = await state.get_data()
    raw = (message.text or "").strip()
    parts = [item.strip() for item in raw.split(";")]
    if len(parts) != 3:
        await _send_fsm_prompt(message, state, "Нужен формат: Название;Длительность;Цена")
        return
    name, duration_raw, price_raw = parts
    if not duration_raw.isdigit() or int(duration_raw) <= 0:
        await _send_fsm_prompt(message, state, "Длительность должна быть положительным числом.")
        return
    try:
        price = float(price_raw.replace(",", "."))
    except ValueError:
        await _send_fsm_prompt(message, state, "Цена должна быть числом.")
        return
    if price <= 0:
        await _send_fsm_prompt(message, state, "Цена должна быть больше 0.")
        return

    await update_service(
        service_id=int(data["service_id"]),
        name=name,
        duration_minutes=int(duration_raw),
        price=price,
    )
    await state.clear()
    await message.answer("Услуга обновлена.")


@router.callback_query(F.data == "master:service:delete")
async def service_delete_start(callback: CallbackQuery) -> None:
    """Показывает список услуг для удаления."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    services = await get_services(master_id=master["id"])
    if not services:
        await callback.answer("Услуг пока нет", show_alert=True)
        return
    await edit_or_answer_callback(
        callback,
        "Выберите услугу для удаления:",
        reply_markup=_build_services_select_kb(services, action="delete"),
    )


@router.callback_query(F.data.startswith("master:service:delete:"))
async def service_delete_confirm(callback: CallbackQuery) -> None:
    """Удаляет выбранную услугу."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    service_id = int(callback.data.split(":")[3])
    services = await get_services(master_id=master["id"])
    if not any(int(service["id"]) == service_id for service in services):
        await callback.answer("Услуга не найдена", show_alert=True)
        return

    await delete_service(service_id)
    await edit_or_answer_callback(callback, "Услуга успешно удалена.")


@router.message(F.text == "Настроить рабочие часы")
async def working_hours_start(message: Message, state: FSMContext) -> None:
    """Запускает настройку рабочего времени."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await message.answer("Выберите день недели:", reply_markup=_build_weekday_kb())


@router.callback_query(F.data.startswith("master:workday:"))
async def working_hours_day(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор дня недели для настройки часов."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    weekday = int(callback.data.split(":")[2])
    await state.update_data(master_id=master["id"], weekday=weekday)
    await state.set_state(MasterStates.workday_time_range)
    await edit_or_answer_callback(
        callback,
        f"Введите рабочие часы для {_WEEKDAY_LABELS[weekday]} в формате HH:MM-HH:MM.\n"
        "Пример: 10:00-19:00"
    )
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(MasterStates.workday_time_range)
async def working_hours_save(message: Message, state: FSMContext) -> None:
    """Сохраняет рабочие часы выбранного дня."""
    parsed = _parse_time_range(message.text or "")
    if parsed is None:
        await _send_fsm_prompt(message, state, "Неверный формат. Используйте HH:MM-HH:MM, например 10:00-19:00")
        return
    start_time, end_time = parsed
    data = await state.get_data()
    master_id = int(data["master_id"])
    weekday = int(data["weekday"])
    await upsert_schedule_for_weekday(master_id=master_id, weekday=weekday, start_time=start_time, end_time=end_time)
    await state.clear()
    await message.answer(
        f"Рабочие часы на {_WEEKDAY_LABELS[weekday]} сохранены: {start_time}-{end_time}."
    )


@router.message(F.text == "Портфолио")
async def portfolio_start(message: Message, state: FSMContext) -> None:
    """Запускает добавление работы в портфолио."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await state.set_state(MasterStates.portfolio_photo)
    await message.answer("Отправьте фото работы с подписью (подпись необязательна).")


@router.message(MasterStates.portfolio_photo, F.photo)
async def portfolio_save(message: Message, state: FSMContext) -> None:
    """Сохраняет отправленное фото в портфолио мастера."""
    data = await state.get_data()
    master_id = int(data["master_id"])
    file_id = message.photo[-1].file_id
    caption = message.caption
    await create_portfolio_item(master_id=master_id, photo_file_id=file_id, caption=caption)
    await state.clear()
    await message.answer("Фото добавлено в портфолио.")


@router.message(MasterStates.portfolio_photo)
async def portfolio_expect_photo(message: Message) -> None:
    """Подсказка, если пришло не фото."""
    await message.answer("Нужно отправить именно фото. Попробуйте еще раз.")


async def _send_master_stats(message: Message, master_id: int, period: str) -> None:
    """Отправляет статистику мастера за выбранный период."""
    period_label, start_dt, end_dt = _period_params(period)
    stats = await get_master_extended_stats(
        master_id=master_id,
        start_datetime=start_dt,
        end_datetime=end_dt,
    )
    await message.answer(
        _format_master_stats_text(period_label=period_label, stats=stats),
        reply_markup=_build_stats_period_kb(),
    )


@router.message(Command("статистика"))
@router.message(F.text == "Статистика")
async def master_stats(message: Message) -> None:
    """Показывает статистику мастера за текущий месяц."""
    master = await _master_from_message(message)
    if master is None:
        return
    await _send_master_stats(message=message, master_id=int(master["id"]), period="current")


@router.callback_query(F.data.startswith("master:stats:"))
async def master_stats_period(callback: CallbackQuery) -> None:
    """Переключает период статистики по инлайн-кнопкам."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return

    period = callback.data.split(":")[2]
    if period not in {"current", "previous", "all"}:
        await callback.answer("Неизвестный период", show_alert=True)
        return

    period_label, start_dt, end_dt = _period_params(period)
    stats = await get_master_extended_stats(
        master_id=int(master["id"]),
        start_datetime=start_dt,
        end_datetime=end_dt,
    )
    await edit_or_answer_callback(
        callback,
        _format_master_stats_text(period_label=period_label, stats=stats),
        reply_markup=_build_stats_period_kb(),
    )


@router.message(F.text == "Заметки о клиенте")
async def note_start(message: Message, state: FSMContext) -> None:
    """Старт добавления заметки о клиенте."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.set_state(MasterStates.note_client_query)
    await message.answer("Введите имя клиента или @username для поиска:")


@router.message(MasterStates.note_client_query)
async def note_find_client(message: Message, state: FSMContext) -> None:
    """Поиск клиента по имени или username."""
    query = (message.text or "").strip()
    if not query:
        await message.answer("Введите непустой запрос.")
        return

    clients = await find_clients_by_name_or_username(query=query, limit=20)
    if not clients:
        await message.answer("Клиенты не найдены.")
        return

    if len(clients) == 1:
        await state.update_data(note_client_id=clients[0]["id"])
        await state.set_state(MasterStates.note_text)
        await message.answer(
            f"Клиент выбран: {clients[0]['name']}. Теперь введите текст заметки."
        )
        return

    await message.answer(
        "Найдено несколько клиентов. Выберите нужного:",
        reply_markup=_build_clients_select_kb(clients),
    )


@router.callback_query(F.data.startswith("master:noteclient:"))
async def note_choose_client(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор клиента из списка для заметки."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    client_id = int(callback.data.split(":")[2])
    await state.update_data(note_client_id=client_id)
    await state.set_state(MasterStates.note_text)
    await edit_or_answer_callback(callback, "Введите текст заметки о клиенте:")


@router.message(MasterStates.note_text)
async def note_save(message: Message, state: FSMContext) -> None:
    """Сохраняет заметку к карточке клиента."""
    note = (message.text or "").strip()
    if not note:
        await message.answer("Заметка не может быть пустой.")
        return
    data = await state.get_data()
    client_id = data.get("note_client_id")
    if not client_id:
        await message.answer("Сессия устарела. Начните заново.")
        await state.clear()
        return
    await append_client_note(client_id=int(client_id), note=note)
    await state.clear()
    await message.answer("Заметка сохранена.")


@router.message(Command("добавить_портфолио"))
@router.message(F.text == "➕ Добавить портфолио")
async def portfolio_add_command(message: Message, state: FSMContext) -> None:
    """Запускает отдельный сценарий добавления фото в портфолио по команде."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await state.set_state(MasterStates.portfolio_photo_upload)
    await message.answer(
        "Отправьте фото работы. После фото можно добавить подпись.",
        reply_markup=_build_portfolio_caption_kb(),
    )


@router.message(MasterStates.portfolio_photo_upload, F.photo)
async def portfolio_upload_photo(message: Message, state: FSMContext) -> None:
    """Принимает фото для нового сценария портфолио и переходит к подписи."""
    await safe_delete(message)
    file_id = message.photo[-1].file_id
    await state.update_data(portfolio_file_id=file_id)
    await state.set_state(MasterStates.portfolio_caption)
    await message.answer(
        "Введите подпись к фото или нажмите «Пропустить подпись».",
        reply_markup=_build_portfolio_caption_kb(),
    )


@router.message(MasterStates.portfolio_photo_upload)
async def portfolio_upload_expect_photo(message: Message) -> None:
    """Подсказывает, что в сценарии добавления портфолио нужно прислать фото."""
    await message.answer("Нужно отправить именно фото. Попробуйте ещё раз.")


@router.callback_query(MasterStates.portfolio_caption, F.data == "master:portfolio:skip_caption")
async def portfolio_save_without_caption(callback: CallbackQuery, state: FSMContext) -> None:
    """Сохраняет фото в портфолио без подписи."""
    if callback.message is None:
        await callback.answer()
        return
    data = await state.get_data()
    master_id = data.get("master_id")
    file_id = data.get("portfolio_file_id")
    if not master_id or not file_id:
        await state.clear()
        await edit_or_answer_callback(callback, "Сессия устарела. Запустите /добавить_портфолио снова.")
        return
    await create_portfolio_item(master_id=int(master_id), photo_file_id=str(file_id), caption=None)
    await state.clear()
    await edit_or_answer_callback(callback, "Фото добавлено в портфолио.")


@router.message(MasterStates.portfolio_caption)
async def portfolio_save_caption(message: Message, state: FSMContext) -> None:
    """Сохраняет фото в портфолио с подписью."""
    data = await state.get_data()
    master_id = data.get("master_id")
    file_id = data.get("portfolio_file_id")
    if not master_id or not file_id:
        await state.clear()
        await message.answer("Сессия устарела. Запустите /добавить_портфолио снова.")
        return

    caption = (message.text or "").strip() or None
    await create_portfolio_item(master_id=int(master_id), photo_file_id=str(file_id), caption=caption)
    await state.clear()
    await safe_delete(message)
    await message.answer("Фото добавлено в портфолио.")


@router.callback_query(F.data == "master:cancel")
async def master_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """Отмена активного сценария мастера."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    await edit_or_answer_callback(callback, "Действие отменено.")

