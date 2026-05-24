"""Хендлеры клиентов: запись, управление записями и портфолио."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from config import load_config
from database import (
    create_booking,
    create_client,
    create_review,
    get_available_slots,
    get_booking_details,
    get_client_by_telegram_id,
    get_client_upcoming_bookings,
    get_master_extended_stats,
    get_masters,
    get_portfolio,
    get_services,
    get_waitlist_for_open_slot,
    get_setting,
    update_booking,
)
from utils.message_manager import edit_or_answer, edit_or_answer_callback, safe_delete

router = Router(name="client")
logger = logging.getLogger(__name__)
_ADMIN_IDS = set(load_config().admin_ids)


class BookingStates(StatesGroup):
    """FSM-состояния клиента для записи и переноса."""

    choosing_master = State()
    choosing_service = State()
    choosing_date = State()
    choosing_time = State()
    confirming = State()
    reschedule_confirming = State()


class OnboardingStates(StatesGroup):
    """FSM-состояния онбординга нового клиента."""

    waiting_for_name = State()
    waiting_for_phone = State()


async def _is_client_banned(telegram_id: int) -> bool:
    """Проверяет, заблокирован ли клиент администратором."""
    client = await get_client_by_telegram_id(telegram_id)
    if client is None:
        return False
    return int(client["is_banned"] or 0) == 1


def _build_client_main_menu_kb() -> InlineKeyboardMarkup:
    """Главное меню клиента в две колонки."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✂️ Записаться", callback_data="menu:book"),
                InlineKeyboardButton(text="📋 Мои записи", callback_data="menu:bookings"),
            ],
            [
                InlineKeyboardButton(text="🖼 Портфолио", callback_data="menu:portfolio"),
                InlineKeyboardButton(text="⭐️ Оставить отзыв", callback_data="menu:review"),
            ],
            [
                InlineKeyboardButton(text="👤 Мой профиль", callback_data="menu:profile"),
                InlineKeyboardButton(text="❓ Помощь", callback_data="menu:help"),
            ],
        ]
    )


def _build_help_back_kb() -> InlineKeyboardMarkup:
    """Кнопка возврата из раздела помощи."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="← Назад", callback_data="menu:back")]]
    )


def _get_help_text() -> str:
    """Текст помощи по использованию бота."""
    return (
        "❓ <b>Как пользоваться ботом</b>\n\n"
        "✂️ <b>Записаться</b> — выбери мастера, услугу и удобное время\n"
        "📋 <b>Мои записи</b> — посмотреть или отменить запись\n"
        "🖼 <b>Портфолио</b> — фото работ мастеров\n"
        "👤 <b>Профиль</b> — история визитов и бонусы\n\n"
        "Если что-то пошло не так — просто напиши /start и начни сначала.\n"
        "По вопросам: @username_администратора"
    )


def _format_main_menu_text(
    display_name: str,
    nearest_booking: dict[str, Any] | None,
    *,
    is_new_client: bool,
) -> str:
    """Формирует приветственный текст для нового или возвращающегося клиента."""
    safe_name = html.escape(display_name or "Гость")
    if is_new_client:
        return (
            f"👋 Привет, <b>{safe_name}</b>!\n\n"
            "Здесь можно записаться к мастеру быстро и без звонков.\n"
            "Выбери что хочешь сделать 👇"
        )

    nearest_line = ""
    if nearest_booking is not None:
        booking_dt = datetime.fromisoformat(nearest_booking["datetime"]).strftime("%d.%m.%Y, %H:%M")
        service_name = html.escape(nearest_booking["service_name"])
        master_name = html.escape(nearest_booking["master_name"])
        nearest_line = (
            f"📅 Ближайшая запись: <b>{service_name}</b> — "
            f"<b>{booking_dt}</b>, мастер <b>{master_name}</b>\n\n"
        )
    return (
        f"С возвращением, <b>{safe_name}</b>! 👋\n\n"
        f"{nearest_line}"
        "Что будем делать? 👇"
    )


async def _show_main_menu(
    message: Message,
    *,
    display_name: str,
    nearest_booking: dict[str, Any] | None,
    is_new_client: bool,
) -> None:
    """Отправляет клиенту приветственный текст и главное меню."""
    await message.answer(
        _format_main_menu_text(
            display_name=display_name,
            nearest_booking=nearest_booking,
            is_new_client=is_new_client,
        ),
        reply_markup=_build_client_main_menu_kb(),
        parse_mode=ParseMode.HTML,
    )


def _onboarding_phone_kb() -> ReplyKeyboardMarkup:
    """Клавиатура для отправки контакта."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="📱 Поделиться номером", request_contact=True)]],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def _normalize_client_name(raw_value: str) -> str | None:
    """Проверяет и нормализует ФИО клиента."""
    cleaned = " ".join((raw_value or "").strip().split())
    if not (2 <= len(cleaned) <= 60):
        return None
    if not re.fullmatch(r"[A-Za-zА-Яа-яЁё\s]+", cleaned):
        return None
    parts = [part for part in cleaned.split(" ") if part]
    if len(parts) < 2:
        return None
    return cleaned


def _normalize_phone(raw_value: str) -> str | None:
    """Проверяет и нормализует телефон в формат +7XXXXXXXXXX."""
    value = (raw_value or "").strip()
    has_plus = value.startswith("+")
    digits = re.sub(r"\D", "", value)
    if has_plus and not value.startswith("+7"):
        return None
    if len(digits) == 11 and digits.startswith("8"):
        digits = f"7{digits[1:]}"
    elif len(digits) == 11 and digits.startswith("7"):
        pass
    else:
        return None
    if len(digits) != 11 or not digits.startswith("7"):
        return None
    return f"+{digits}"


async def _onboarding_start(message: Message, state: FSMContext) -> None:
    """Запускает онбординг нового клиента."""
    await state.clear()
    await state.set_state(OnboardingStates.waiting_for_name)
    sent = await message.answer(
        (
            "✨ <b>Добро пожаловать в Lumina Studio!</b>\n\n"
            "Мы — студия красоты, где каждый клиент особенный.\n"
            "Стрижки, укладки, уход и стиль — всё в одном месте,\n"
            "с мастерами которые любят своё дело 💙\n\n"
            "Чтобы записаться к нам, нужно пройти\n"
            "быструю регистрацию — займёт 30 секунд.\n\n"
            "Как тебя зовут? Напиши имя и фамилию 👇"
        ),
        parse_mode=ParseMode.HTML,
    )
    await state.update_data(last_bot_message_id=sent.message_id)


async def _send_onboarding_prompt(
    message: Message,
    state: FSMContext,
    text: str,
    *,
    reply_markup=None,
) -> None:
    """Удаляет прошлый шаг и сообщение пользователя, отправляет новый шаг онбординга."""
    data = await state.get_data()
    last_message_id = data.get("last_bot_message_id")
    if last_message_id:
        try:
            await message.bot.delete_message(message.chat.id, int(last_message_id))
        except Exception:
            pass
    await safe_delete(message)
    sent = await message.answer(text, reply_markup=reply_markup, parse_mode=ParseMode.HTML)
    await state.update_data(last_bot_message_id=sent.message_id)


async def _nav_send(message: Message, text: str, reply_markup=None) -> None:
    """Отправляет навигационный экран: edit для callback-сообщений, answer для обычных."""
    if message.from_user is not None and message.from_user.is_bot:
        await edit_or_answer(message, text, reply_markup=reply_markup, parse_mode=ParseMode.HTML)
        return
    await message.answer(text, reply_markup=reply_markup, parse_mode=ParseMode.HTML)


_WEEKDAY_SHORT = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
_WEEKDAY_FULL = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
_MONTHS_GENITIVE = [
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
]


def _format_date_button(value: datetime) -> str:
    """Формат короткой даты для кнопок выбора дня."""
    return f"{_WEEKDAY_SHORT[value.weekday()]} {value.day} {_MONTHS_GENITIVE[value.month - 1]}"


def _format_weekday_date(value: datetime) -> str:
    """Формат даты с днем недели для сообщений."""
    return f"{_WEEKDAY_FULL[value.weekday()]}, {value.day} {_MONTHS_GENITIVE[value.month - 1]}"


def _build_dual_nav_row(back_text: str = "← Назад") -> list[InlineKeyboardButton]:
    """Стандартный ряд навигации назад и в главное меню."""
    return [
        InlineKeyboardButton(text=back_text, callback_data="book:back"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="book:menu"),
    ]


async def _build_masters_kb(masters: list[Any]) -> InlineKeyboardMarkup:
    """Кнопки выбора мастера с рейтингом и количеством отзывов."""
    rows: list[list[InlineKeyboardButton]] = []
    for master in masters:
        stats = await get_master_extended_stats(master_id=int(master["id"]))
        avg_rating = stats["avg_rating"]
        reviews_count = int(stats["reviews_count"] or 0)
        rating_text = f"{avg_rating:.1f}" if avg_rating is not None else "—"
        speciality = master["speciality"] or "Мастер"
        rows.append(
            [
                InlineKeyboardButton(
                    text=(
                        f"👤 {master['name']} — {speciality} "
                        f"⭐️ {rating_text} ({reviews_count} отзывов)"
                    ),
                    callback_data=f"book:master:{master['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="🎲 Любой свободный мастер", callback_data="book:master:any")])
    rows.append([InlineKeyboardButton(text="← Главное меню", callback_data="book:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_services_kb(services: list[Any]) -> InlineKeyboardMarkup:
    """Кнопки выбора услуги с навигацией."""
    rows = []
    for service in services:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"✂️ {service['name']} — {service['duration_minutes']} мин — {service['price']} ₽",
                    callback_data=f"book:service:{service['id']}",
                )
            ]
        )
    rows.append(_build_dual_nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _build_dates_kb(master_id: int, service_id: int) -> InlineKeyboardMarkup:
    """Кнопки выбора даты (только с доступными слотами), по 3 в ряд."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    today = datetime.now().date()

    for offset in range(14):
        current_date = today + timedelta(days=offset)
        date_str = current_date.isoformat()
        slots = await get_available_slots(master_id=master_id, date=date_str)
        service_slots = [slot for slot in slots if int(slot["service_id"]) == int(service_id)]
        if not service_slots:
            continue

        button_text = _format_date_button(datetime.combine(current_date, datetime.min.time()))
        row.append(InlineKeyboardButton(text=button_text, callback_data=f"book:date:{date_str}"))
        if len(row) == 3:
            rows.append(row)
            row = []

    if row:
        rows.append(row)
    rows.append(_build_dual_nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_time_kb(date_str: str, slots: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    """Кнопки выбора времени из свободных слотов, по 3 в ряд."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []

    for slot in slots:
        start_dt = datetime.fromisoformat(slot["start_datetime"])
        value = f"{date_str}|{start_dt.strftime('%H:%M')}"
        row.append(InlineKeyboardButton(text=start_dt.strftime("%H:%M"), callback_data=f"book:time:{value}"))
        if len(row) == 3:
            rows.append(row)
            row = []

    if row:
        rows.append(row)
    rows.append(_build_dual_nav_row())
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_confirm_kb() -> InlineKeyboardMarkup:
    """Кнопки подтверждения записи."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Подтвердить запись", callback_data="book:confirm")],
            [InlineKeyboardButton(text="← Изменить", callback_data="book:back")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="book:cancel")],
        ]
    )


def _build_success_kb() -> InlineKeyboardMarkup:
    """Кнопки после успешного создания записи."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📋 Мои записи", callback_data="menu:bookings"),
                InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:back"),
            ]
        ]
    )


def _build_master_booking_actions_kb(booking_id: int) -> InlineKeyboardMarkup:
    """Кнопки для мастера в уведомлении о новой записи."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Принято", callback_data=f"master_booking:accept:{booking_id}"),
                InlineKeyboardButton(text="❌ Отменить запись", callback_data=f"master_booking:cancel:{booking_id}"),
            ]
        ]
    )


def _build_rebook_kb() -> InlineKeyboardMarkup:
    """Кнопка для клиента: записаться снова."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Записаться снова", callback_data="reactivate:start")]]
    )


def _build_reschedule_confirm_kb() -> InlineKeyboardMarkup:
    """Кнопки подтверждения переноса."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Подтвердить перенос", callback_data="book:reschedule_confirm"),
                InlineKeyboardButton(text="Отмена", callback_data="book:cancel"),
            ]
        ]
    )


def _build_booking_actions_kb(booking_id: int) -> InlineKeyboardMarkup:
    """Кнопки действий для конкретной записи клиента."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Отменить", callback_data=f"booking:cancel:{booking_id}"),
                InlineKeyboardButton(text="Перенести", callback_data=f"booking:reschedule:{booking_id}"),
            ]
        ]
    )


def _build_bookings_list_kb(bookings: list[Any]) -> InlineKeyboardMarkup:
    """Клавиатура действий по списку записей клиента."""
    rows: list[list[InlineKeyboardButton]] = []
    for item in bookings:
        booking_id = int(item["id"])
        rows.append(
            [
                InlineKeyboardButton(text=f"❌ Отменить #{booking_id}", callback_data=f"booking:cancel:{booking_id}"),
                InlineKeyboardButton(text=f"🔁 Перенести #{booking_id}", callback_data=f"booking:reschedule:{booking_id}"),
            ]
        )
    rows.append([InlineKeyboardButton(text="🏠 Главное меню", callback_data="menu:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_portfolio_masters_kb(masters: list[Any]) -> InlineKeyboardMarkup:
    """Кнопки выбора мастера для портфолио."""
    rows = [
        [InlineKeyboardButton(text=master["name"], callback_data=f"portfolio:master:{master['id']}")]
        for master in masters
    ]
    rows.append([InlineKeyboardButton(text="Отмена", callback_data="book:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_waitlist_open_slot_kb(master_id: int, service_id: int, date_value: str) -> InlineKeyboardMarkup:
    """Кнопка быстрого перехода к записи из листа ожидания."""
    callback = f"waitlist:book:{master_id}:{service_id}:{date_value}"
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="Записаться", callback_data=callback)]]
    )


async def _prompt_service_selection(message: Message, state: FSMContext, master: Any) -> None:
    """Показывает услуги выбранного мастера."""
    services = await get_services(master_id=master["id"])
    if not services:
        await _nav_send(message, "У выбранного мастера пока нет услуг.")
        return

    await state.update_data(
        mode="new",
        target_booking_id=None,
        master_id=master["id"],
        master_name=master["name"],
        master_telegram_id=master["telegram_id"],
    )
    await state.set_state(BookingStates.choosing_service)
    bio = (master["bio"] or "").strip()
    bio_line = f"\n<i>{html.escape(bio)}</i>\n" if bio else "\n"
    await _nav_send(
        message,
        (
            f"💈 <b>Мастер: {html.escape(master['name'])}</b>\n"
            f"{bio_line}\n"
            "Выбери услугу 👇"
        ),
        reply_markup=_build_services_kb(services),
    )


async def _pick_any_available_master(masters: list[Any]) -> Any | None:
    """Подбирает мастера с ближайшим доступным слотом."""
    today = datetime.now().date()
    best_master: Any | None = None
    best_time: datetime | None = None

    for master in masters:
        for offset in range(14):
            current_date = today + timedelta(days=offset)
            slots = await get_available_slots(master_id=int(master["id"]), date=current_date.isoformat())
            if not slots:
                continue
            earliest_for_day = min(datetime.fromisoformat(slot["start_datetime"]) for slot in slots)
            if best_time is None or earliest_for_day < best_time:
                best_time = earliest_for_day
                best_master = master
            break

    return best_master


async def _show_master_selection(message: Message, state: FSMContext) -> None:
    """Показывает выбор мастера с улучшенным UX."""
    masters = await get_masters(active_only=True)
    if not masters:
        await _nav_send(message, "Сейчас нет доступных мастеров для записи.")
        return

    await state.set_state(BookingStates.choosing_master)
    await _nav_send(
        message,
        "✂️ <b>Выбор мастера</b>\n\nВыбери мастера или запишись к любому свободному 👇",
        reply_markup=await _build_masters_kb(masters),
    )


async def _show_date_selection(message: Message, state: FSMContext) -> None:
    """Показывает шаг выбора даты с информацией по услуге."""
    data = await state.get_data()
    master_id = data.get("master_id")
    service_id = data.get("service_id")
    if master_id is None or service_id is None:
        await _nav_send(message, "Сессия устарела, начните заново.")
        await state.clear()
        return

    dates_kb = await _build_dates_kb(master_id=int(master_id), service_id=int(service_id))
    date_buttons_count = sum(
        1
        for row in dates_kb.inline_keyboard
        for button in row
        if button.callback_data and button.callback_data.startswith("book:date:")
    )
    if date_buttons_count == 0:
        await _nav_send(
            message,
            "На ближайшие 14 дней нет свободных слотов для этой услуги. Попробуйте другого мастера.",
        )
        return

    await state.set_state(BookingStates.choosing_date)
    await _nav_send(
        message,
        (
            "📅 <b>Выбор даты</b>\n"
            f"Услуга: <b>{html.escape(str(data.get('service_name', '—')))}</b> · "
            f"<b>{data.get('service_duration', '—')} мин</b> · <b>{data.get('service_price', '—')} ₽</b>\n\n"
            "Выбери удобный день 👇"
        ),
        reply_markup=dates_kb,
    )


async def _show_time_selection(message: Message, state: FSMContext, date_str: str) -> None:
    """Показывает шаг выбора времени."""
    data = await state.get_data()
    master_id = data.get("master_id")
    service_id = data.get("service_id")
    if master_id is None or service_id is None:
        await _nav_send(message, "Сессия устарела, начните заново.")
        await state.clear()
        return

    slots = await get_available_slots(master_id=int(master_id), date=date_str)
    service_slots = [slot for slot in slots if int(slot["service_id"]) == int(service_id)]
    if not service_slots:
        await _nav_send(message, "На выбранную дату свободных окон нет.")
        return

    selected_date = datetime.fromisoformat(date_str)
    await state.update_data(selected_date=date_str)
    await state.set_state(BookingStates.choosing_time)
    await _nav_send(
        message,
        (
            "🕐 <b>Выбор времени</b>\n"
            f"📅 {_WEEKDAY_FULL[selected_date.weekday()]}, <b>{selected_date.day} {_MONTHS_GENITIVE[selected_date.month - 1]}</b>\n\n"
            "Свободные окна 👇"
        ),
        reply_markup=_build_time_kb(date_str=date_str, slots=service_slots),
    )


async def _start_booking_flow(message: Message, state: FSMContext) -> None:
    """Запускает диалог записи."""
    await state.clear()
    await _show_master_selection(message=message, state=state)


async def _notify_waitlist_about_open_slot(
    callback: CallbackQuery,
    master_id: int,
    service_id: int,
    date_value: str,
) -> None:
    """Уведомляет клиентов из листа ожидания об освободившемся окне."""
    candidates = await get_waitlist_for_open_slot(
        master_id=master_id,
        service_id=service_id,
        preferred_date=date_value,
    )
    if not candidates:
        return

    master_name = "мастеру"
    masters = await get_masters(active_only=False)
    for master in masters:
        if master["id"] == master_id:
            master_name = master["name"]
            break

    for candidate in candidates:
        tg_id = candidate["client_telegram_id"]
        if not tg_id:
            continue
        try:
            await callback.bot.send_message(
                chat_id=tg_id,
                text=(
                    f"Открылось окно, хотите записаться?\n"
                    f"Мастер: {master_name}\n"
                    f"Дата: {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')}"
                ),
                reply_markup=_build_waitlist_open_slot_kb(master_id, service_id, date_value),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            continue


@router.message(CommandStart(magic=F.args.is_(None)))
async def client_start(message: Message, state: FSMContext) -> None:
    """Шаг 1: приветствие и главное меню."""
    tech_mode = await get_setting("tech_mode")
    if tech_mode == "1" and message.from_user.id not in _ADMIN_IDS:
        reason = await get_setting("tech_mode_reason") or "Технические работы"
        await message.answer(f"Бот временно недоступен. {reason}", parse_mode=ParseMode.HTML)
        return

    await state.clear()
    user = message.from_user
    client = await get_client_by_telegram_id(user.id)
    nearest_booking: dict[str, Any] | None = None
    is_new_client = client is None

    if client is None:
        await _onboarding_start(message, state)
        return

    display_name = client["name"] or user.first_name or user.full_name or "Гость"
    upcoming = await get_client_upcoming_bookings(client_id=client["id"])
    if upcoming:
        nearest_booking = dict(upcoming[0])

    await _show_main_menu(message, display_name=display_name, nearest_booking=nearest_booking, is_new_client=is_new_client)


@router.message(OnboardingStates.waiting_for_name)
async def onboarding_name_step(message: Message, state: FSMContext) -> None:
    """Шаг онбординга: ввод имени и фамилии."""
    full_name = _normalize_client_name(message.text or "")
    if full_name is None:
        await _send_onboarding_prompt(
            message,
            state,
            "Пожалуйста, напиши настоящее имя и фамилию — например: <b>Анна Смирнова</b>",
        )
        return

    await state.update_data(onboarding_name=full_name)
    await state.set_state(OnboardingStates.waiting_for_phone)
    await _send_onboarding_prompt(
        message,
        state,
        (
            f"Приятно познакомиться, <b>{html.escape(full_name)}</b>! 👋\n\n"
            "Теперь номер телефона — он нужен мастеру\n"
            "на случай если нужно будет связаться с тобой.\n\n"
            "Отправь номер в любом формате\n"
            "или нажми кнопку ниже 👇"
        ),
        reply_markup=_onboarding_phone_kb(),
    )


@router.message(OnboardingStates.waiting_for_phone, F.contact)
async def onboarding_phone_contact_step(message: Message, state: FSMContext) -> None:
    """Шаг онбординга: обработка телефона из контакта."""
    phone = _normalize_phone(message.contact.phone_number if message.contact else "")
    await _finish_onboarding(message=message, state=state, normalized_phone=phone)


@router.message(OnboardingStates.waiting_for_phone)
async def onboarding_phone_text_step(message: Message, state: FSMContext) -> None:
    """Шаг онбординга: обработка телефона из текстового ввода."""
    phone = _normalize_phone(message.text or "")
    await _finish_onboarding(message=message, state=state, normalized_phone=phone)


async def _finish_onboarding(message: Message, state: FSMContext, normalized_phone: str | None) -> None:
    """Финализирует регистрацию нового клиента."""
    if normalized_phone is None:
        await _send_onboarding_prompt(
            message,
            state,
            "Не могу распознать номер 🤔\nПопробуй написать так: <b>+79991234567</b>",
            reply_markup=_onboarding_phone_kb(),
        )
        return

    data = await state.get_data()
    full_name = data.get("onboarding_name")
    if not full_name:
        await safe_delete(message)
        await state.clear()
        await message.answer("Сессия регистрации устарела. Напиши /start и начни заново.", parse_mode=ParseMode.HTML)
        return

    existing = await get_client_by_telegram_id(message.from_user.id)
    if existing is None:
        await create_client(
            telegram_id=message.from_user.id,
            username=message.from_user.username,
            name=full_name,
            phone=normalized_phone,
        )

    last_message_id = data.get("last_bot_message_id")
    if last_message_id:
        try:
            await message.bot.delete_message(message.chat.id, int(last_message_id))
        except Exception:
            pass
    await safe_delete(message)
    await state.clear()
    await message.answer(
        (
            "🎉 <b>Регистрация завершена!</b>\n\n"
            f"Добро пожаловать в <b>Lumina Studio</b>, <b>{html.escape(full_name)}</b>!\n\n"
            "Теперь ты можешь записываться к нашим мастерам\n"
            "в любое время, без звонков и ожидания 🙌\n\n"
            "Увидимся в студии! ✨"
        ),
        reply_markup=ReplyKeyboardRemove(),
        parse_mode=ParseMode.HTML,
    )

    await asyncio.sleep(1.5)
    await _show_main_menu(
        message,
        display_name=full_name,
        nearest_booking=None,
        is_new_client=False,
    )


@router.callback_query(F.data == "menu:back")
async def menu_back(callback: CallbackQuery, state: FSMContext) -> None:
    """Возвращает клиента в главное меню."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    client = await get_client_by_telegram_id(callback.from_user.id)
    nearest_booking: dict[str, Any] | None = None
    display_name = callback.from_user.first_name or callback.from_user.full_name or "Гость"
    is_new_client = client is None
    if client is not None:
        display_name = client["name"] or display_name
        upcoming = await get_client_upcoming_bookings(client_id=client["id"])
        if upcoming:
            nearest_booking = dict(upcoming[0])
    await edit_or_answer_callback(
        callback,
        _format_main_menu_text(
            display_name=display_name,
            nearest_booking=nearest_booking,
            is_new_client=is_new_client,
        ),
        reply_markup=_build_client_main_menu_kb(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "menu:help")
async def menu_help(callback: CallbackQuery) -> None:
    """Показывает клиенту раздел помощи."""
    if callback.message is None:
        await callback.answer()
        return
    await edit_or_answer_callback(
        callback,
        _get_help_text(),
        reply_markup=_build_help_back_kb(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "menu:book")
async def start_booking_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Запускает запись из главного меню."""
    if callback.message is None:
        await callback.answer()
        return
    if await _is_client_banned(callback.from_user.id):
        await edit_or_answer_callback(
            callback,
            "Запись недоступна. Обратитесь к администратору.",
            parse_mode=ParseMode.HTML,
        )
        return
    await _start_booking_flow(message=callback.message, state=state)


@router.callback_query(F.data == "menu:bookings")
async def my_appointments_menu(callback: CallbackQuery) -> None:
    """Показывает список записей через главное меню."""
    if callback.message is None:
        await callback.answer()
        return
    await _send_my_appointments_callback(callback, callback.from_user.id)


@router.callback_query(F.data == "menu:portfolio")
async def portfolio_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Открывает портфолио через главное меню."""
    if callback.message is None:
        await callback.answer()
        return
    await _show_portfolio_entrypoint_callback(callback, state)


@router.callback_query(F.data == "menu:review")
async def review_menu(callback: CallbackQuery) -> None:
    """Показывает подсказку, где оставить отзыв."""
    if callback.message is None:
        await callback.answer()
        return
    await edit_or_answer_callback(
        callback,
        "⭐️ Оценить визит можно после завершённой записи, когда бот пришлёт кнопки оценки от 1 до 5.",
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "menu:profile")
async def profile_menu(callback: CallbackQuery) -> None:
    """Показывает краткий профиль клиента."""
    if callback.message is None:
        await callback.answer()
        return
    client = await get_client_by_telegram_id(callback.from_user.id)
    if client is None:
        await edit_or_answer_callback(
            callback,
            "Профиль пока пустой. Нажмите <b>✂️ Записаться</b>, чтобы создать первую запись.",
            parse_mode=ParseMode.HTML,
        )
        return
    visits = int(client["visit_count"] or 0)
    created_at = datetime.fromisoformat(client["created_at"]).strftime("%d.%m.%Y")
    upcoming = await get_client_upcoming_bookings(client_id=client["id"])
    next_visit = "Пока нет"
    if upcoming:
        next_item = upcoming[0]
        next_visit = (
            f"{next_item['service_name']} — "
            f"{datetime.fromisoformat(next_item['datetime']).strftime('%d.%m.%Y %H:%M')}"
        )
    await edit_or_answer_callback(
        callback,
        (
            "👤 <b>Мой профиль</b>\n\n"
            f"<b>Имя:</b> {html.escape(client['name'] or '—')}\n"
            f"<b>Визитов:</b> {visits}\n"
            f"<b>В базе с:</b> {created_at}\n"
            f"<b>Ближайшая запись:</b> {html.escape(next_visit)}"
        ),
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("помощь"))
async def help_command(message: Message) -> None:
    """Команда помощи с кнопкой возврата в меню."""
    await message.answer(_get_help_text(), reply_markup=_build_help_back_kb(), parse_mode=ParseMode.HTML)


@router.message(F.text == "Записаться")
async def start_booking(message: Message, state: FSMContext) -> None:
    """Запускает диалог новой записи."""
    tech_mode = await get_setting("tech_mode")
    if tech_mode == "1" and message.from_user.id not in _ADMIN_IDS:
        reason = await get_setting("tech_mode_reason") or "Технические работы"
        await message.answer(f"Бот временно недоступен. {reason}", parse_mode=ParseMode.HTML)
        return
    if await _is_client_banned(message.from_user.id):
        await message.answer("Запись недоступна. Обратитесь к администратору.", parse_mode=ParseMode.HTML)
        return
    await _start_booking_flow(message=message, state=state)


@router.callback_query(F.data == "reactivate:start")
async def start_booking_from_reactivation(callback: CallbackQuery, state: FSMContext) -> None:
    """Старт записи из реактивационного сообщения."""
    if callback.message is None:
        await callback.answer()
        return
    if await _is_client_banned(callback.from_user.id):
        await callback.answer("Запись недоступна. Обратитесь к администратору.", show_alert=True)
        return
    await callback.answer()
    await _start_booking_flow(message=callback.message, state=state)


@router.callback_query(F.data == "book:menu")
async def booking_to_main_menu(callback: CallbackQuery, state: FSMContext) -> None:
    """Выход из диалога записи в главное меню."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    await menu_back(callback, state)


@router.callback_query(F.data == "book:back")
async def booking_step_back(callback: CallbackQuery, state: FSMContext) -> None:
    """Возврат на предыдущий шаг в диалоге записи."""
    if callback.message is None:
        await callback.answer()
        return

    current_state = await state.get_state()
    await callback.answer()
    if current_state == BookingStates.choosing_service.state:
        await _show_master_selection(callback.message, state)
        return
    if current_state == BookingStates.choosing_date.state:
        data = await state.get_data()
        masters = await get_masters(active_only=True)
        master = next((row for row in masters if int(row["id"]) == int(data.get("master_id", 0))), None)
        if master is not None:
            await _prompt_service_selection(callback.message, state, master)
            return
    if current_state == BookingStates.choosing_time.state:
        await _show_date_selection(callback.message, state)
        return
    if current_state == BookingStates.confirming.state:
        data = await state.get_data()
        selected_date = data.get("selected_date")
        if selected_date:
            await _show_time_selection(callback.message, state, selected_date)
            return
        await _show_date_selection(callback.message, state)
        return
    if current_state == BookingStates.reschedule_confirming.state:
        data = await state.get_data()
        selected_date = data.get("selected_date")
        if selected_date:
            await _show_time_selection(callback.message, state, selected_date)
            return
    await _show_master_selection(callback.message, state)


@router.callback_query(F.data.startswith("book:master:"))
async def choose_master(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор мастера."""
    if callback.message is None:
        await callback.answer()
        return

    masters = await get_masters(active_only=True)
    if not masters:
        await callback.answer("Нет доступных мастеров", show_alert=True)
        return

    raw_master = callback.data.split(":")[2]
    if raw_master == "any":
        picked_master = await _pick_any_available_master(masters)
        if picked_master is None:
            await callback.answer("Свободных мастеров пока нет", show_alert=True)
            return
        await callback.answer("Подбираем ближайшего свободного мастера")
        await _prompt_service_selection(message=callback.message, state=state, master=picked_master)
        return

    master_id = int(raw_master)
    master = next((row for row in masters if int(row["id"]) == master_id), None)
    if master is None:
        await callback.answer("Мастер не найден", show_alert=True)
        return

    await callback.answer()
    await _prompt_service_selection(message=callback.message, state=state, master=master)


@router.callback_query(F.data.startswith("book:service:"))
async def choose_service(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор услуги и переход к датам."""
    if callback.message is None:
        await callback.answer()
        return

    service_id = int(callback.data.split(":")[2])
    data = await state.get_data()
    master_id = data.get("master_id")
    if master_id is None:
        await callback.answer("Сессия устарела, начните заново", show_alert=True)
        await state.clear()
        return

    services = await get_services(master_id=master_id)
    service = next((row for row in services if row["id"] == service_id), None)
    if service is None:
        await callback.answer("Услуга не найдена", show_alert=True)
        return

    await state.update_data(
        service_id=service["id"],
        service_name=service["name"],
        service_duration=service["duration_minutes"],
        service_price=service["price"],
    )
    await callback.answer()
    await _show_date_selection(callback.message, state)


@router.callback_query(F.data.startswith("book:date:"))
async def choose_date(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор даты и переход к выбору времени."""
    if callback.message is None:
        await callback.answer()
        return

    date_str = callback.data.split(":")[2]
    data = await state.get_data()
    master_id = data.get("master_id")
    service_id = data.get("service_id")

    if master_id is None or service_id is None:
        await callback.answer("Сессия устарела, начните заново", show_alert=True)
        await state.clear()
        return

    await callback.answer()
    await _show_time_selection(callback.message, state, date_str)


@router.callback_query(F.data.startswith("book:time:"))
async def choose_time(callback: CallbackQuery, state: FSMContext) -> None:
    """Выбор времени и показ подтверждения."""
    if callback.message is None:
        await callback.answer()
        return

    value = callback.data.replace("book:time:", "", 1)
    date_str, time_str = value.split("|", maxsplit=1)
    booking_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")

    data = await state.get_data()
    mode = data.get("mode", "new")
    await state.update_data(
        booking_datetime=booking_dt.strftime("%Y-%m-%d %H:%M:%S"),
        booking_datetime_pretty=booking_dt.strftime("%d.%m.%Y %H:%M"),
    )

    if mode == "reschedule":
        await state.set_state(BookingStates.reschedule_confirming)
        await edit_or_answer_callback(
            callback,
            (
                "Подтвердите перенос записи:\n"
                f"Мастер: {data.get('master_name', '—')}\n"
                f"Услуга: {data.get('service_name', '—')}\n"
                f"Новая дата и время: {booking_dt.strftime('%d.%m.%Y %H:%M')}"
            ),
            reply_markup=_build_reschedule_confirm_kb(),
            parse_mode=ParseMode.HTML,
        )
        return

    await state.set_state(BookingStates.confirming)
    weekday_date = _format_weekday_date(booking_dt)
    await edit_or_answer_callback(
        callback,
        (
            "✅ <b>Проверь запись</b>\n\n"
            f"👤 Мастер: <b>{html.escape(str(data.get('master_name', '—')))}</b>\n"
            f"✂️ Услуга: <b>{html.escape(str(data.get('service_name', '—')))}</b>\n"
            f"📅 Дата: <b>{weekday_date}</b>\n"
            f"🕐 Время: <b>{booking_dt.strftime('%H:%M')}</b>\n"
            f"⏱ Длительность: <b>{data.get('service_duration', '—')} мин</b>\n"
            f"💰 Стоимость: <b>{data.get('service_price', '—')} ₽</b>\n\n"
            "Всё верно?"
        ),
        reply_markup=_build_confirm_kb(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "book:confirm")
async def confirm_booking(callback: CallbackQuery, state: FSMContext) -> None:
    """Финал новой записи: сохраняет в БД и уведомляет мастера."""
    if callback.message is None:
        await callback.answer()
        return
    if await _is_client_banned(callback.from_user.id):
        await callback.answer("Запись недоступна. Обратитесь к администратору.", show_alert=True)
        await state.clear()
        return

    data = await state.get_data()
    master_id = data.get("master_id")
    service_id = data.get("service_id")
    booking_datetime = data.get("booking_datetime")
    if master_id is None or service_id is None or booking_datetime is None:
        await callback.answer("Сессия устарела, начните заново", show_alert=True)
        await state.clear()
        return

    client = await get_client_by_telegram_id(callback.from_user.id)
    if client is None:
        client_name = callback.from_user.full_name or "Клиент"
        client_id = await create_client(
            telegram_id=callback.from_user.id,
            name=client_name,
            username=callback.from_user.username,
        )
    else:
        client_id = client["id"]
        client_name = client["name"]

    booking_id = await create_booking(
        client_id=client_id,
        master_id=master_id,
        service_id=service_id,
        datetime_value=booking_datetime,
        status="confirmed",
        reminder_sent=0,
    )

    master_telegram_id = data.get("master_telegram_id")
    if master_telegram_id:
        dt_value = datetime.fromisoformat(booking_datetime)
        weekday_date = _format_weekday_date(dt_value)
        service_name = html.escape(str(data.get("service_name", "услуга")))
        username_part = f" (@{callback.from_user.username})" if callback.from_user.username else ""
        text = (
            "🔔 <b>Новая запись!</b>\n\n"
            f"👤 Клиент: <b>{html.escape(client_name)}</b>{username_part}\n"
            f"✂️ Услуга: <b>{service_name}</b>\n"
            f"📅 <b>{weekday_date}</b> в <b>{dt_value.strftime('%H:%M')}</b>"
        )
        try:
            await callback.bot.send_message(
                chat_id=int(master_telegram_id),
                text=text,
                reply_markup=_build_master_booking_actions_kb(booking_id),
                parse_mode=ParseMode.HTML,
            )
        except Exception as error:  # noqa: BLE001
            logger.warning(
                "Не удалось отправить уведомление мастеру telegram_id=%s: %s",
                master_telegram_id,
                error,
            )

    await state.clear()
    await callback.answer("Запись подтверждена")
    confirmed_dt = datetime.fromisoformat(booking_datetime)
    confirmed_weekday_date = _format_weekday_date(confirmed_dt)
    await callback.message.answer(
        (
            "🎉 <b>Запись подтверждена!</b>\n\n"
            f"👤 <b>{html.escape(str(data.get('master_name', '—')))}</b>\n"
            f"✂️ <b>{html.escape(str(data.get('service_name', '—')))}</b>\n"
            f"📅 <b>{confirmed_weekday_date}</b> в <b>{confirmed_dt.strftime('%H:%M')}</b>\n\n"
            "Мы напомним за 24 часа и за 2 часа до визита.\n"
            "Чтобы отменить — зайди в 📋 Мои записи.\n\n"
            "До встречи! 👋"
        ),
        reply_markup=_build_success_kb(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("master_booking:accept:"))
async def master_accept_booking(callback: CallbackQuery) -> None:
    """Подтверждение мастером новой записи из уведомления."""
    booking_id = int(callback.data.split(":")[2])
    details = await get_booking_details(booking_id)
    if details is None:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if int(details["master_telegram_id"] or 0) != callback.from_user.id:
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    await update_booking(booking_id=booking_id, status="confirmed")
    await callback.answer("Запись принята")
    if callback.message is not None:
        await callback.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("master_booking:cancel:"))
async def master_cancel_booking(callback: CallbackQuery) -> None:
    """Отмена записи мастером с уведомлением клиента."""
    booking_id = int(callback.data.split(":")[2])
    details = await get_booking_details(booking_id)
    if details is None:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if int(details["master_telegram_id"] or 0) != callback.from_user.id:
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    if details["status"] not in {"pending", "confirmed"}:
        await callback.answer("Запись уже неактивна", show_alert=True)
        return

    await update_booking(booking_id=booking_id, status="cancelled")
    await callback.answer("Запись отменена")
    if callback.message is not None:
        await callback.message.edit_reply_markup(reply_markup=None)

    client_tg_id = details["client_telegram_id"]
    if client_tg_id:
        dt_value = datetime.fromisoformat(details["datetime"])
        try:
            await callback.bot.send_message(
                chat_id=client_tg_id,
                text=(
                    "😔 <b>К сожалению, запись отменена мастером.</b>\n\n"
                    f"✂️ Услуга: <b>{html.escape(str(details['service_name'] or '—'))}</b>\n"
                    f"📅 <b>{_format_weekday_date(dt_value)}</b> в <b>{dt_value.strftime('%H:%M')}</b>\n\n"
                    "Приносим извинения за неудобства."
                ),
                reply_markup=_build_rebook_kb(),
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


@router.callback_query(F.data == "book:reschedule_confirm")
async def confirm_reschedule(callback: CallbackQuery, state: FSMContext) -> None:
    """Подтверждает перенос существующей записи."""
    if callback.message is None:
        await callback.answer()
        return

    data = await state.get_data()
    booking_id = data.get("target_booking_id")
    new_datetime = data.get("booking_datetime")
    if booking_id is None or new_datetime is None:
        await callback.answer("Сессия устарела, начните заново", show_alert=True)
        await state.clear()
        return

    details = await get_booking_details(int(booking_id))
    if details is None:
        await callback.answer("Запись не найдена", show_alert=True)
        await state.clear()
        return
    if details["client_telegram_id"] != callback.from_user.id:
        await callback.answer("Недостаточно прав", show_alert=True)
        await state.clear()
        return

    await update_booking(
        booking_id=int(booking_id),
        datetime_value=new_datetime,
        status="confirmed",
        reminder_sent=0,
    )

    try:
        await callback.bot.send_message(
            chat_id=details["master_telegram_id"],
            text=(
                f"Запись перенесена: {details['client_name']}, {details['service_name']}, "
                f"{datetime.fromisoformat(new_datetime).strftime('%d.%m.%Y %H:%M')}"
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass

    await state.clear()
    await callback.answer("Запись перенесена")
    await callback.message.answer(
        "Запись успешно перенесена.",
        reply_markup=_build_client_main_menu_kb(),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data == "book:cancel")
async def cancel_booking_flow(callback: CallbackQuery, state: FSMContext) -> None:
    """Отменяет текущий FSM-поток."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    await edit_or_answer_callback(
        callback,
        "Действие отменено. Выберите следующее действие:",
        reply_markup=_build_client_main_menu_kb(),
        parse_mode=ParseMode.HTML,
    )


@router.message(Command("мои_записи"))
@router.message(F.text == "Мои записи")
async def my_appointments(message: Message) -> None:
    """Показывает предстоящие записи клиента с кнопками действий."""
    await _send_my_appointments(message, message.from_user.id)


async def _send_my_appointments(message: Message, telegram_id: int) -> None:
    """Отправляет предстоящие записи клиента в чат."""
    client = await get_client_by_telegram_id(telegram_id)
    if client is None:
        await message.answer("У вас пока нет записей.", parse_mode=ParseMode.HTML)
        return

    bookings = await get_client_upcoming_bookings(client_id=client["id"])
    if not bookings:
        await message.answer("У вас нет предстоящих записей.", parse_mode=ParseMode.HTML)
        return

    await message.answer("Ваши предстоящие записи:", parse_mode=ParseMode.HTML)
    for item in bookings:
        dt_value = datetime.fromisoformat(item["datetime"]).strftime("%d.%m.%Y %H:%M")
        text = (
            f"Запись #{item['id']}\n"
            f"Мастер: {item['master_name']}\n"
            f"Услуга: {item['service_name']}\n"
            f"Дата и время: {dt_value}\n"
            f"Статус: {item['status']}"
        )
        await message.answer(
            text,
            reply_markup=_build_booking_actions_kb(item["id"]),
            parse_mode=ParseMode.HTML,
        )


async def _send_my_appointments_callback(callback: CallbackQuery, telegram_id: int) -> None:
    """Отправляет предстоящие записи клиента из callback-сценария."""
    client = await get_client_by_telegram_id(telegram_id)
    if client is None:
        await edit_or_answer_callback(callback, "У вас пока нет записей.", parse_mode=ParseMode.HTML)
        return

    bookings = await get_client_upcoming_bookings(client_id=client["id"])
    if not bookings:
        await edit_or_answer_callback(callback, "У вас нет предстоящих записей.", parse_mode=ParseMode.HTML)
        return

    lines = ["<b>Ваши предстоящие записи:</b>"]
    for item in bookings:
        dt_value = datetime.fromisoformat(item["datetime"]).strftime("%d.%m.%Y %H:%M")
        lines.append(
            f"\n#{item['id']} — {html.escape(item['service_name'])}\n"
            f"👤 {html.escape(item['master_name'])}\n"
            f"📅 {dt_value}\n"
            f"Статус: {item['status']}"
        )
    await edit_or_answer_callback(
        callback,
        "\n".join(lines),
        reply_markup=_build_bookings_list_kb(bookings),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("booking:cancel:"))
async def cancel_existing_booking(callback: CallbackQuery) -> None:
    """Отменяет выбранную запись клиента, уведомляет мастера и waitlist."""
    if callback.message is None:
        await callback.answer()
        return

    booking_id = int(callback.data.split(":")[2])
    details = await get_booking_details(booking_id)
    if details is None:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if details["client_telegram_id"] != callback.from_user.id:
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    if details["status"] not in {"pending", "confirmed"}:
        await callback.answer("Запись уже неактивна", show_alert=True)
        return

    await update_booking(booking_id=booking_id, status="cancelled")

    date_value = datetime.fromisoformat(details["datetime"]).date().isoformat()
    try:
        await callback.bot.send_message(
            chat_id=details["master_telegram_id"],
            text=(
                f"Запись отменена: {details['client_name']}, {details['service_name']}, "
                f"{datetime.fromisoformat(details['datetime']).strftime('%d.%m.%Y %H:%M')}"
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        pass

    await _notify_waitlist_about_open_slot(
        callback=callback,
        master_id=details["master_id"],
        service_id=details["service_id"],
        date_value=date_value,
    )

    await edit_or_answer_callback(
        callback,
        "Запись отменена. Мастер и лист ожидания уведомлены.",
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("booking:reschedule:"))
async def start_reschedule(callback: CallbackQuery, state: FSMContext) -> None:
    """Запускает перенос выбранной записи на другую дату/время."""
    if callback.message is None:
        await callback.answer()
        return

    booking_id = int(callback.data.split(":")[2])
    details = await get_booking_details(booking_id)
    if details is None:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if details["client_telegram_id"] != callback.from_user.id:
        await callback.answer("Недостаточно прав", show_alert=True)
        return
    if details["status"] not in {"pending", "confirmed"}:
        await callback.answer("Запись уже неактивна", show_alert=True)
        return

    await state.clear()
    await state.update_data(
        mode="reschedule",
        target_booking_id=booking_id,
        master_id=details["master_id"],
        master_name=details["master_name"],
        master_telegram_id=details["master_telegram_id"],
        service_id=details["service_id"],
        service_name=details["service_name"],
        service_duration=details["service_duration"],
        service_price=details["service_price"],
    )
    await state.set_state(BookingStates.choosing_date)

    await edit_or_answer_callback(
        callback,
        "Выберите новую дату (на 14 дней вперед):",
        reply_markup=await _build_dates_kb(
            master_id=details["master_id"],
            service_id=details["service_id"],
        ),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("waitlist:book:"))
async def book_from_waitlist(callback: CallbackQuery, state: FSMContext) -> None:
    """Быстрый старт записи из уведомления листа ожидания."""
    if callback.message is None:
        await callback.answer()
        return
    if await _is_client_banned(callback.from_user.id):
        await callback.answer("Запись недоступна. Обратитесь к администратору.", show_alert=True)
        return

    _, _, master_id_raw, service_id_raw, date_value = callback.data.split(":")
    master_id = int(master_id_raw)
    service_id = int(service_id_raw)

    masters = await get_masters(active_only=True)
    master = next((row for row in masters if row["id"] == master_id), None)
    if master is None:
        await callback.answer("Мастер недоступен", show_alert=True)
        return

    services = await get_services(master_id=master_id)
    service = next((row for row in services if row["id"] == service_id), None)
    if service is None:
        await callback.answer("Услуга недоступна", show_alert=True)
        return

    slots = await get_available_slots(master_id=master_id, date=date_value)
    service_slots = [slot for slot in slots if slot["service_id"] == service_id]
    if not service_slots:
        await callback.answer("Окно уже занято, выберите другую дату", show_alert=True)
        return

    await state.clear()
    await state.update_data(
        mode="new",
        target_booking_id=None,
        master_id=master_id,
        master_name=master["name"],
        master_telegram_id=master["telegram_id"],
        service_id=service_id,
        service_name=service["name"],
        service_duration=service["duration_minutes"],
        service_price=service["price"],
        selected_date=date_value,
    )
    await state.set_state(BookingStates.choosing_time)
    await edit_or_answer_callback(
        callback,
        f"Выберите время на {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')}:",
        reply_markup=_build_time_kb(date_str=date_value, slots=service_slots),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("review:rate:"))
async def save_review_rating(callback: CallbackQuery) -> None:
    """Сохраняет оценку клиента по завершенной записи."""
    if callback.message is None:
        await callback.answer()
        return

    _, _, booking_id_raw, rating_raw = callback.data.split(":")
    booking_id = int(booking_id_raw)
    rating = int(rating_raw)

    details = await get_booking_details(booking_id)
    if details is None:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if details["client_telegram_id"] != callback.from_user.id:
        await callback.answer("Недостаточно прав", show_alert=True)
        return

    try:
        await create_review(booking_id=booking_id, rating=rating)
        await edit_or_answer_callback(
            callback,
            f"Спасибо! Оценка {rating}/5 сохранена.",
            parse_mode=ParseMode.HTML,
        )
    except Exception:
        await callback.answer("Оценка уже сохранена", show_alert=True)


@router.message(F.text == "Портфолио")
async def portfolio_entrypoint(message: Message, state: FSMContext) -> None:
    """Точка входа для портфолио мастеров."""
    await _show_portfolio_entrypoint(message, state)


async def _show_portfolio_entrypoint(message: Message, state: FSMContext) -> None:
    """Открывает выбор мастера для портфолио."""
    masters = await get_masters(active_only=True)
    if not masters:
        await message.answer("Сейчас нет активных мастеров.", parse_mode=ParseMode.HTML)
        return

    if len(masters) == 1:
        await _send_master_portfolio(message, master_id=masters[0]["id"], master_name=masters[0]["name"])
        return

    await state.clear()
    await message.answer(
        "Выберите мастера для просмотра портфолио:",
        reply_markup=_build_portfolio_masters_kb(masters),
        parse_mode=ParseMode.HTML,
    )


async def _show_portfolio_entrypoint_callback(callback: CallbackQuery, state: FSMContext) -> None:
    """Открывает выбор мастера для портфолио из callback-сценария."""
    masters = await get_masters(active_only=True)
    if not masters:
        await edit_or_answer_callback(callback, "Сейчас нет активных мастеров.", parse_mode=ParseMode.HTML)
        return

    if len(masters) == 1:
        if callback.message is not None:
            await safe_delete(callback.message)
            await _send_master_portfolio(callback.message, master_id=masters[0]["id"], master_name=masters[0]["name"])
        await callback.answer()
        return

    await state.clear()
    await edit_or_answer_callback(
        callback,
        "Выберите мастера для просмотра портфолио:",
        reply_markup=_build_portfolio_masters_kb(masters),
        parse_mode=ParseMode.HTML,
    )


@router.callback_query(F.data.startswith("portfolio:master:"))
async def portfolio_by_master(callback: CallbackQuery) -> None:
    """Показывает портфолио выбранного мастера."""
    if callback.message is None:
        await callback.answer()
        return

    master_id = int(callback.data.split(":")[2])
    masters = await get_masters(active_only=True)
    master = next((row for row in masters if row["id"] == master_id), None)
    if master is None:
        await callback.answer("Мастер не найден", show_alert=True)
        return

    await callback.answer()
    await safe_delete(callback.message)
    await _send_master_portfolio(callback.message, master_id=master_id, master_name=master["name"])


async def _send_master_portfolio(message: Message, master_id: int, master_name: str) -> None:
    """Отправляет последние работы мастера."""
    items = await get_portfolio(master_id=master_id)
    if not items:
        await message.answer(
            f"У мастера {html.escape(master_name)} пока нет работ в портфолио.",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.answer(
        f"Портфолио мастера <b>{html.escape(master_name)}</b>:",
        parse_mode=ParseMode.HTML,
    )
    for item in items[:10]:
        await message.answer_photo(
            photo=item["photo_file_id"],
            caption=item["caption"] or f"Работа #{item['id']}",
            parse_mode=ParseMode.HTML,
        )
