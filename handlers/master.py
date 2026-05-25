"""РџР°РЅРµР»СЊ РјР°СЃС‚РµСЂР°: СЂР°СЃРїРёСЃР°РЅРёРµ, СѓСЃР»СѓРіРё, Р±Р»РѕРєРёСЂРѕРІРєРё, С‡Р°СЃС‹ СЂР°Р±РѕС‚С‹, РїРѕСЂС‚С„РѕР»РёРѕ."""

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
    0: "РџРѕРЅРµРґРµР»СЊРЅРёРє",
    1: "Р’С‚РѕСЂРЅРёРє",
    2: "РЎСЂРµРґР°",
    3: "Р§РµС‚РІРµСЂРі",
    4: "РџСЏС‚РЅРёС†Р°",
    5: "РЎСѓР±Р±РѕС‚Р°",
    6: "Р’РѕСЃРєСЂРµСЃРµРЅСЊРµ",
}


class MasterStates(StatesGroup):
    """FSM-СЃРѕСЃС‚РѕСЏРЅРёСЏ РїР°РЅРµР»Рё РјР°СЃС‚РµСЂР°."""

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
    """РЈРґР°Р»СЏРµС‚ РїСЂРµРґС‹РґСѓС‰РёРµ СЃРѕРѕР±С‰РµРЅРёСЏ FSM Рё РѕС‚РїСЂР°РІР»СЏРµС‚ СЃР»РµРґСѓСЋС‰РёР№ С€Р°Рі."""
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
    """РџСЂРѕРІРµСЂСЏРµС‚ РґРѕСЃС‚СѓРї Рё РІРѕР·РІСЂР°С‰Р°РµС‚ РїСЂРѕС„РёР»СЊ РјР°СЃС‚РµСЂР°."""
    master = await get_master_by_telegram_id(message.from_user.id)
    if master is None or int(master["is_active"]) != 1:
        await message.answer("Р”РѕСЃС‚СѓРї Рє РїР°РЅРµР»Рё РјР°СЃС‚РµСЂР° Р·Р°РєСЂС‹С‚.")
        return None
    return master


async def _master_from_callback(callback: CallbackQuery) -> Any | None:
    """РџСЂРѕРІРµСЂСЏРµС‚ РґРѕСЃС‚СѓРї РїРѕ callback."""
    master = await get_master_by_telegram_id(callback.from_user.id)
    if master is None or int(master["is_active"]) != 1:
        await callback.answer("РќРµС‚ РґРѕСЃС‚СѓРїР°", show_alert=True)
        return None
    return master


def _build_block_dates_kb(days: int = 14) -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё РІС‹Р±РѕСЂР° РґР°С‚С‹ Р±Р»РѕРєРёСЂРѕРІРєРё."""
    rows: list[list[InlineKeyboardButton]] = []
    row: list[InlineKeyboardButton] = []
    today = datetime.now().date()
    weekday_short = ["РџРЅ", "Р’С‚", "РЎСЂ", "Р§С‚", "РџС‚", "РЎР±", "Р’СЃ"]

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
    rows.append([InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_block_reason_kb() -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё РїСЂРёС‡РёРЅ Р±Р»РѕРєРёСЂРѕРІРєРё РґР°С‚С‹."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Р’С‹С…РѕРґРЅРѕР№", callback_data="master:blockreason:Р’С‹С…РѕРґРЅРѕР№"),
                InlineKeyboardButton(text="РћС‚РїСѓСЃРє", callback_data="master:blockreason:РћС‚РїСѓСЃРє"),
            ],
            [InlineKeyboardButton(text="Р”СЂСѓРіР°СЏ РїСЂРёС‡РёРЅР°", callback_data="master:blockreason:other")],
            [InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")],
        ]
    )


def _build_services_manage_kb() -> InlineKeyboardMarkup:
    """Р“Р»Р°РІРЅРѕРµ РјРµРЅСЋ СѓРїСЂР°РІР»РµРЅРёСЏ СѓСЃР»СѓРіР°РјРё."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="Р”РѕР±Р°РІРёС‚СЊ СѓСЃР»СѓРіСѓ", callback_data="master:service:add")],
            [InlineKeyboardButton(text="Р РµРґР°РєС‚РёСЂРѕРІР°С‚СЊ СѓСЃР»СѓРіСѓ", callback_data="master:service:edit")],
            [InlineKeyboardButton(text="РЈРґР°Р»РёС‚СЊ СѓСЃР»СѓРіСѓ", callback_data="master:service:delete")],
            [InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")],
        ]
    )


def _build_services_select_kb(services: list[Any], action: str) -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё РІС‹Р±РѕСЂР° СѓСЃР»СѓРіРё РґР»СЏ СЂРµРґР°РєС‚РёСЂРѕРІР°РЅРёСЏ/СѓРґР°Р»РµРЅРёСЏ."""
    rows = []
    for service in services:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{service['name']} В· {service['duration_minutes']} РјРёРЅ В· {service['price']} в‚Ѕ",
                    callback_data=f"master:service:{action}:{service['id']}",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_weekday_kb() -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё РІС‹Р±РѕСЂР° РґРЅСЏ РЅРµРґРµР»Рё РґР»СЏ СЂР°Р±РѕС‡РёС… С‡Р°СЃРѕРІ."""
    rows = [
        [
            InlineKeyboardButton(text="РџРЅ", callback_data="master:workday:0"),
            InlineKeyboardButton(text="Р’С‚", callback_data="master:workday:1"),
            InlineKeyboardButton(text="РЎСЂ", callback_data="master:workday:2"),
            InlineKeyboardButton(text="Р§С‚", callback_data="master:workday:3"),
        ],
        [
            InlineKeyboardButton(text="РџС‚", callback_data="master:workday:4"),
            InlineKeyboardButton(text="РЎР±", callback_data="master:workday:5"),
            InlineKeyboardButton(text="Р’СЃ", callback_data="master:workday:6"),
        ],
        [InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_clients_select_kb(clients: list[Any]) -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё РІС‹Р±РѕСЂР° РєР»РёРµРЅС‚Р° РґР»СЏ Р·Р°РјРµС‚РєРё."""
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
    rows.append([InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_portfolio_actions_kb() -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё СЂР°Р·РґРµР»Р° РїРѕСЂС‚С„РѕР»РёРѕ РјР°СЃС‚РµСЂР°."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="вћ• Р”РѕР±Р°РІРёС‚СЊ С„РѕС‚Рѕ", callback_data="master:portfolio:add")],
            [InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")],
        ]
    )


def _build_portfolio_caption_kb() -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё РґР»СЏ С€Р°РіР° РІРІРѕРґР° РїРѕРґРїРёСЃРё Рє С„РѕС‚Рѕ."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="РџСЂРѕРїСѓСЃС‚РёС‚СЊ РїРѕРґРїРёСЃСЊ", callback_data="master:portfolio:skip_caption")],
            [InlineKeyboardButton(text="РћС‚РјРµРЅР°", callback_data="master:cancel")],
        ]
    )


def _parse_time_range(value: str) -> tuple[str, str] | None:
    """РџР°СЂСЃРёС‚ РёРЅС‚РµСЂРІР°Р» СЂР°Р±РѕС‡РµРіРѕ РІСЂРµРјРµРЅРё HH:MM-HH:MM."""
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
    """Р¤РѕСЂРјР°С‚РёСЂСѓРµС‚ СЃРїРёСЃРѕРє Р·Р°РїРёСЃРµР№ РјР°СЃС‚РµСЂР°."""
    if not rows:
        return f"{title}\nР—Р°РїРёСЃРµР№ РЅРµС‚."

    lines = [title]
    for item in rows:
        dt_value = datetime.fromisoformat(item["datetime"]).strftime("%d.%m %H:%M")
        status = item["status"]
        client_name = item["client_name"]
        service_name = item["service_name"]
        lines.append(f"вЂў {dt_value} вЂ” {client_name}, {service_name} ({status})")
    return "\n".join(lines)


def _build_stats_period_kb() -> InlineKeyboardMarkup:
    """РљРЅРѕРїРєРё РІС‹Р±РѕСЂР° РїРµСЂРёРѕРґР° СЃС‚Р°С‚РёСЃС‚РёРєРё."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Р­С‚РѕС‚ РјРµСЃСЏС†", callback_data="master:stats:current"),
                InlineKeyboardButton(text="РџСЂРѕС€Р»С‹Р№ РјРµСЃСЏС†", callback_data="master:stats:previous"),
            ],
            [InlineKeyboardButton(text="Р’СЃС‘ РІСЂРµРјСЏ", callback_data="master:stats:all")],
        ]
    )


def _month_bounds(base_date: datetime) -> tuple[datetime, datetime]:
    """Р’РѕР·РІСЂР°С‰Р°РµС‚ РіСЂР°РЅРёС†С‹ РјРµСЃСЏС†Р° [start, end)."""
    start = base_date.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def _period_params(period: str) -> tuple[str, str | None, str | None]:
    """Р“РѕС‚РѕРІРёС‚ РїРѕРґРїРёСЃСЊ РїРµСЂРёРѕРґР° Рё РіСЂР°РЅРёС†С‹ РґР»СЏ Р·Р°РїСЂРѕСЃРѕРІ."""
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
        return ("РІСЃС‘ РІСЂРµРјСЏ", None, None)

    cur_start, cur_end = _month_bounds(now)
    return (
        f"{cur_start.strftime('%m.%Y')}",
        cur_start.isoformat(sep=" "),
        cur_end.isoformat(sep=" "),
    )


def _weekday_name_from_sqlite_index(index: int | None) -> str:
    """РџСЂРµРѕР±СЂР°Р·СѓРµС‚ РёРЅРґРµРєСЃ РґРЅСЏ SQLite (%w) РІ СЂСѓСЃСЃРєРѕРµ РЅР°Р·РІР°РЅРёРµ."""
    if index is None:
        return "вЂ”"
    mapping = {
        0: "Р’РѕСЃРєСЂРµСЃРµРЅСЊРµ",
        1: "РџРѕРЅРµРґРµР»СЊРЅРёРє",
        2: "Р’С‚РѕСЂРЅРёРє",
        3: "РЎСЂРµРґР°",
        4: "Р§РµС‚РІРµСЂРі",
        5: "РџСЏС‚РЅРёС†Р°",
        6: "РЎСѓР±Р±РѕС‚Р°",
    }
    return mapping.get(index, "вЂ”")


def _format_master_stats_text(period_label: str, stats: dict[str, Any]) -> str:
    """Р¤РѕСЂРјР°С‚РёСЂСѓРµС‚ РєСЂР°СЃРёРІРѕРµ СЃРѕРѕР±С‰РµРЅРёРµ СЃС‚Р°С‚РёСЃС‚РёРєРё РјР°СЃС‚РµСЂР°."""
    top_services = stats["top_services"]
    if top_services:
        top_lines = []
        for idx, item in enumerate(top_services, start=1):
            top_lines.append(f"{idx}. {item['service_name']} вЂ” {item['bookings_count']}")
        top_text = "\n".join(top_lines)
    else:
        top_text = "РќРµС‚ РґР°РЅРЅС‹С…"

    avg_rating = "вЂ”" if stats["avg_rating"] is None else f"{stats['avg_rating']:.2f}"
    busiest_day = _weekday_name_from_sqlite_index(stats["busiest_weekday_index"])
    busiest_count = stats["busiest_weekday_count"]

    return (
        "рџ“Љ РЎС‚Р°С‚РёСЃС‚РёРєР° РјР°СЃС‚РµСЂР°\n"
        "в”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓ\n"
        f"рџ—“ РџРµСЂРёРѕРґ: {period_label}\n"
        "в”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓ\n"
        f"рџ“Њ Р—Р°РїРёСЃРё: РІСЃРµРіРѕ {stats['total_bookings']} | РІС‹РїРѕР»РЅРµРЅРѕ {stats['completed_bookings']} | РѕС‚РјРµРЅРµРЅРѕ {stats['cancelled_bookings']}\n"
        f"рџ’° Р’С‹СЂСѓС‡РєР°: {stats['revenue']:.2f} в‚Ѕ\n"
        "в”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓ\n"
        f"рџ”Ґ РўРѕРї-3 СѓСЃР»СѓРіРё:\n{top_text}\n"
        "в”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓв”Ѓ\n"
        f"рџ‘Ґ РљР»РёРµРЅС‚С‹: РЅРѕРІС‹С… {stats['new_clients']} | РїРѕРІС‚РѕСЂРЅС‹С… {stats['repeat_clients']}\n"
        f"в­ђ РЎСЂРµРґРЅСЏСЏ РѕС†РµРЅРєР°: {avg_rating} ({stats['reviews_count']} РѕС‚Р·С‹РІРѕРІ)\n"
        f"рџ“… РЎР°РјС‹Р№ Р·Р°РіСЂСѓР¶РµРЅРЅС‹Р№ РґРµРЅСЊ: {busiest_day} ({busiest_count} Р·Р°РїРёСЃРµР№)"
    )


@router.message(CommandStart(magic=F.args == "master"))
@router.message(Command("master"))
@router.message(Command("РјР°СЃС‚РµСЂ"))
async def master_start(message: Message, state: FSMContext) -> None:
    """РљРѕРјР°РЅРґР° РІС…РѕРґР° РІ РїР°РЅРµР»СЊ РјР°СЃС‚РµСЂР°."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await message.answer(
        f"РџР°РЅРµР»СЊ РјР°СЃС‚РµСЂР° РѕС‚РєСЂС‹С‚Р°: {master['name']}\nР’С‹Р±РµСЂРёС‚Рµ СЂР°Р·РґРµР»:",
        reply_markup=master_main_keyboard(),
    )


@router.message(F.text == "Р Р°СЃРїРёСЃР°РЅРёРµ СЃРµРіРѕРґРЅСЏ")
async def schedule_today(message: Message) -> None:
    """РџРѕРєР°Р·С‹РІР°РµС‚ СЂР°СЃРїРёСЃР°РЅРёРµ РјР°СЃС‚РµСЂР° РЅР° С‚РµРєСѓС‰РёР№ РґРµРЅСЊ."""
    master = await _master_from_message(message)
    if master is None:
        return

    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1)
    rows = await get_master_bookings_between(master["id"], start.isoformat(sep=" "), end.isoformat(sep=" "))
    await message.answer(_format_schedule_rows(rows, "Р Р°СЃРїРёСЃР°РЅРёРµ РЅР° СЃРµРіРѕРґРЅСЏ:"))


@router.message(F.text == "Р Р°СЃРїРёСЃР°РЅРёРµ РЅР° РЅРµРґРµР»СЋ")
async def schedule_week(message: Message) -> None:
    """РџРѕРєР°Р·С‹РІР°РµС‚ СЂР°СЃРїРёСЃР°РЅРёРµ РјР°СЃС‚РµСЂР° РЅР° 7 РґРЅРµР№ РІРїРµСЂРµРґ."""
    master = await _master_from_message(message)
    if master is None:
        return

    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=7)
    rows = await get_master_bookings_between(master["id"], start.isoformat(sep=" "), end.isoformat(sep=" "))
    await message.answer(_format_schedule_rows(rows, "Р Р°СЃРїРёСЃР°РЅРёРµ РЅР° 7 РґРЅРµР№:"))


@router.message(F.text == "Р—Р°Р±Р»РѕРєРёСЂРѕРІР°С‚СЊ РґР°С‚Сѓ")
async def block_date_start(message: Message, state: FSMContext) -> None:
    """Р—Р°РїСѓСЃРєР°РµС‚ СЃС†РµРЅР°СЂРёР№ Р±Р»РѕРєРёСЂРѕРІРєРё РґР°С‚С‹."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.set_state(MasterStates.block_date_select)
    await message.answer("Р’С‹Р±РµСЂРёС‚Рµ РґР°С‚Сѓ РґР»СЏ Р±Р»РѕРєРёСЂРѕРІРєРё:", reply_markup=_build_block_dates_kb())


@router.callback_query(F.data.startswith("master:blockdate:"))
async def block_date_choose(callback: CallbackQuery, state: FSMContext) -> None:
    """Р’С‹Р±РѕСЂ РґР°С‚С‹ Р±Р»РѕРєРёСЂРѕРІРєРё."""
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
        f"Р’С‹Р±СЂР°РЅР° РґР°С‚Р°: {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')}\nРЈРєР°Р¶РёС‚Рµ РїСЂРёС‡РёРЅСѓ:",
        reply_markup=_build_block_reason_kb(),
    )


@router.callback_query(F.data.startswith("master:blockreason:"))
async def block_date_reason(callback: CallbackQuery, state: FSMContext) -> None:
    """Р’С‹Р±РѕСЂ РїСЂРёС‡РёРЅС‹ Р±Р»РѕРєРёСЂРѕРІРєРё."""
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
        await callback.answer("РЎРµСЃСЃРёСЏ СѓСЃС‚Р°СЂРµР»Р°", show_alert=True)
        await state.clear()
        return

    if reason == "other":
        await state.set_state(MasterStates.block_date_custom_reason)
        await edit_or_answer_callback(callback, "Р’РІРµРґРёС‚Рµ РїСЂРёС‡РёРЅСѓ Р±Р»РѕРєРёСЂРѕРІРєРё (РЅР°РїСЂРёРјРµСЂ: РѕС‚РїСѓСЃРє, Р±РѕР»СЊРЅРёС‡РЅС‹Р№):")
        return

    await create_blocked_slot(master_id=master["id"], date=date_value, reason=reason)
    await state.clear()
    await edit_or_answer_callback(
        callback,
        f"Р”Р°С‚Р° {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')} Р·Р°Р±Р»РѕРєРёСЂРѕРІР°РЅР° ({reason})."
    )


@router.message(MasterStates.block_date_custom_reason)
async def block_date_custom_reason(message: Message, state: FSMContext) -> None:
    """РЎРѕС…СЂР°РЅСЏРµС‚ РїСЂРѕРёР·РІРѕР»СЊРЅСѓСЋ РїСЂРёС‡РёРЅСѓ Р±Р»РѕРєРёСЂРѕРІРєРё."""
    master = await _master_from_message(message)
    if master is None:
        return
    data = await state.get_data()
    date_value = data.get("blocked_date")
    if not date_value:
        await message.answer("РЎРµСЃСЃРёСЏ СѓСЃС‚Р°СЂРµР»Р°. Р—Р°РїСѓСЃС‚РёС‚Рµ Р·Р°РЅРѕРІРѕ.")
        await state.clear()
        return
    reason = message.text.strip() if message.text else "Р—Р°РЅСЏС‚Рѕ"
    await create_blocked_slot(master_id=master["id"], date=date_value, reason=reason)
    await state.clear()
    await message.answer(
        f"Р”Р°С‚Р° {datetime.fromisoformat(date_value).strftime('%d.%m.%Y')} Р·Р°Р±Р»РѕРєРёСЂРѕРІР°РЅР° ({reason})."
    )


@router.message(F.text == "РЈРїСЂР°РІР»РµРЅРёРµ СѓСЃР»СѓРіР°РјРё")
async def services_manage_start(message: Message) -> None:
    """РћС‚РєСЂС‹РІР°РµС‚ СЂР°Р·РґРµР» СѓРїСЂР°РІР»РµРЅРёСЏ СѓСЃР»СѓРіР°РјРё."""
    master = await _master_from_message(message)
    if master is None:
        return
    await message.answer("РЈРїСЂР°РІР»РµРЅРёРµ СѓСЃР»СѓРіР°РјРё:", reply_markup=_build_services_manage_kb())


@router.callback_query(F.data == "master:service:add")
async def service_add_start(callback: CallbackQuery, state: FSMContext) -> None:
    """РЎС‚Р°СЂС‚ РґРѕР±Р°РІР»РµРЅРёСЏ СѓСЃР»СѓРіРё."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await state.set_state(MasterStates.service_add_name)
    await edit_or_answer_callback(callback, "Р’РІРµРґРёС‚Рµ РЅР°Р·РІР°РЅРёРµ СѓСЃР»СѓРіРё:")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(MasterStates.service_add_name)
async def service_add_name(message: Message, state: FSMContext) -> None:
    """РЁР°Рі РІРІРѕРґР° РЅР°Р·РІР°РЅРёСЏ РЅРѕРІРѕР№ СѓСЃР»СѓРіРё."""
    master = await _master_from_message(message)
    if master is None:
        return
    name = (message.text or "").strip()
    if not name:
        await _send_fsm_prompt(message, state, "РќР°Р·РІР°РЅРёРµ РЅРµ РјРѕР¶РµС‚ Р±С‹С‚СЊ РїСѓСЃС‚С‹Рј. Р’РІРµРґРёС‚Рµ СЃРЅРѕРІР°:")
        return
    await state.update_data(service_name=name, master_id=master["id"])
    await state.set_state(MasterStates.service_add_duration)
    await _send_fsm_prompt(message, state, "Р’РІРµРґРёС‚Рµ РґР»РёС‚РµР»СЊРЅРѕСЃС‚СЊ РІ РјРёРЅСѓС‚Р°С… (РЅР°РїСЂРёРјРµСЂ, 60):")


@router.message(MasterStates.service_add_duration)
async def service_add_duration(message: Message, state: FSMContext) -> None:
    """РЁР°Рі РІРІРѕРґР° РґР»РёС‚РµР»СЊРЅРѕСЃС‚Рё РЅРѕРІРѕР№ СѓСЃР»СѓРіРё."""
    text = (message.text or "").strip()
    if not text.isdigit() or int(text) <= 0:
        await _send_fsm_prompt(message, state, "Р’РІРµРґРёС‚Рµ РєРѕСЂСЂРµРєС‚РЅСѓСЋ РґР»РёС‚РµР»СЊРЅРѕСЃС‚СЊ (С†РµР»РѕРµ С‡РёСЃР»Рѕ РјРёРЅСѓС‚):")
        return
    await state.update_data(service_duration=int(text))
    await state.set_state(MasterStates.service_add_price)
    await _send_fsm_prompt(message, state, "Р’РІРµРґРёС‚Рµ С†РµРЅСѓ СѓСЃР»СѓРіРё (РЅР°РїСЂРёРјРµСЂ, 1500):")


@router.message(MasterStates.service_add_price)
async def service_add_price(message: Message, state: FSMContext) -> None:
    """РЁР°Рі РІРІРѕРґР° С†РµРЅС‹ Рё СЃРѕС…СЂР°РЅРµРЅРёРµ СѓСЃР»СѓРіРё."""
    data = await state.get_data()
    text = (message.text or "").replace(",", ".").strip()
    try:
        price = float(text)
    except ValueError:
        await _send_fsm_prompt(message, state, "Р’РІРµРґРёС‚Рµ РєРѕСЂСЂРµРєС‚РЅСѓСЋ С†РµРЅСѓ (С‡РёСЃР»Рѕ):")
        return
    if price <= 0:
        await _send_fsm_prompt(message, state, "Р¦РµРЅР° РґРѕР»Р¶РЅР° Р±С‹С‚СЊ Р±РѕР»СЊС€Рµ 0:")
        return

    await create_service(
        master_id=int(data["master_id"]),
        name=data["service_name"],
        duration_minutes=int(data["service_duration"]),
        price=price,
    )
    await state.clear()
    await message.answer("РЈСЃР»СѓРіР° РґРѕР±Р°РІР»РµРЅР°.")


@router.callback_query(F.data == "master:service:edit")
async def service_edit_start(callback: CallbackQuery) -> None:
    """РџРѕРєР°Р·С‹РІР°РµС‚ СЃРїРёСЃРѕРє СѓСЃР»СѓРі РґР»СЏ СЂРµРґР°РєС‚РёСЂРѕРІР°РЅРёСЏ."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    services = await get_services(master_id=master["id"])
    if not services:
        await callback.answer("РЈСЃР»СѓРі РїРѕРєР° РЅРµС‚", show_alert=True)
        return
    await edit_or_answer_callback(
        callback,
        "Р’С‹Р±РµСЂРёС‚Рµ СѓСЃР»СѓРіСѓ РґР»СЏ СЂРµРґР°РєС‚РёСЂРѕРІР°РЅРёСЏ:",
        reply_markup=_build_services_select_kb(services, action="edit"),
    )


@router.callback_query(F.data.startswith("master:service:edit:"))
async def service_edit_choose(callback: CallbackQuery, state: FSMContext) -> None:
    """Р’С‹Р±РѕСЂ СѓСЃР»СѓРіРё Рё РІРІРѕРґ РЅРѕРІС‹С… РґР°РЅРЅС‹С…."""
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
    await edit_or_answer_callback(callback, "Р’РІРµРґРёС‚Рµ РЅРѕРІС‹Рµ РґР°РЅРЅС‹Рµ РІ С„РѕСЂРјР°С‚Рµ: РќР°Р·РІР°РЅРёРµ;Р”Р»РёС‚РµР»СЊРЅРѕСЃС‚СЊ;Р¦РµРЅР°")
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(MasterStates.service_edit_values)
async def service_edit_values(message: Message, state: FSMContext) -> None:
    """Р РµРґР°РєС‚РёСЂСѓРµС‚ СѓСЃР»СѓРіСѓ РїРѕ С„РѕСЂРјР°С‚Сѓ РѕРґРЅРѕР№ СЃС‚СЂРѕРєРѕР№."""
    data = await state.get_data()
    raw = (message.text or "").strip()
    parts = [item.strip() for item in raw.split(";")]
    if len(parts) != 3:
        await _send_fsm_prompt(message, state, "РќСѓР¶РµРЅ С„РѕСЂРјР°С‚: РќР°Р·РІР°РЅРёРµ;Р”Р»РёС‚РµР»СЊРЅРѕСЃС‚СЊ;Р¦РµРЅР°")
        return
    name, duration_raw, price_raw = parts
    if not duration_raw.isdigit() or int(duration_raw) <= 0:
        await _send_fsm_prompt(message, state, "Р”Р»РёС‚РµР»СЊРЅРѕСЃС‚СЊ РґРѕР»Р¶РЅР° Р±С‹С‚СЊ РїРѕР»РѕР¶РёС‚РµР»СЊРЅС‹Рј С‡РёСЃР»РѕРј.")
        return
    try:
        price = float(price_raw.replace(",", "."))
    except ValueError:
        await _send_fsm_prompt(message, state, "Р¦РµРЅР° РґРѕР»Р¶РЅР° Р±С‹С‚СЊ С‡РёСЃР»РѕРј.")
        return
    if price <= 0:
        await _send_fsm_prompt(message, state, "Р¦РµРЅР° РґРѕР»Р¶РЅР° Р±С‹С‚СЊ Р±РѕР»СЊС€Рµ 0.")
        return

    await update_service(
        service_id=int(data["service_id"]),
        name=name,
        duration_minutes=int(duration_raw),
        price=price,
    )
    await state.clear()
    await message.answer("РЈСЃР»СѓРіР° РѕР±РЅРѕРІР»РµРЅР°.")


@router.callback_query(F.data == "master:service:delete")
async def service_delete_start(callback: CallbackQuery) -> None:
    """РџРѕРєР°Р·С‹РІР°РµС‚ СЃРїРёСЃРѕРє СѓСЃР»СѓРі РґР»СЏ СѓРґР°Р»РµРЅРёСЏ."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    services = await get_services(master_id=master["id"])
    if not services:
        await callback.answer("РЈСЃР»СѓРі РїРѕРєР° РЅРµС‚", show_alert=True)
        return
    await edit_or_answer_callback(
        callback,
        "Р’С‹Р±РµСЂРёС‚Рµ СѓСЃР»СѓРіСѓ РґР»СЏ СѓРґР°Р»РµРЅРёСЏ:",
        reply_markup=_build_services_select_kb(services, action="delete"),
    )


@router.callback_query(F.data.startswith("master:service:delete:"))
async def service_delete_confirm(callback: CallbackQuery) -> None:
    """РЈРґР°Р»СЏРµС‚ РІС‹Р±СЂР°РЅРЅСѓСЋ СѓСЃР»СѓРіСѓ."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    service_id = int(callback.data.split(":")[3])
    services = await get_services(master_id=master["id"])
    if not any(int(service["id"]) == service_id for service in services):
        await callback.answer("РЈСЃР»СѓРіР° РЅРµ РЅР°Р№РґРµРЅР°", show_alert=True)
        return

    await delete_service(service_id)
    await edit_or_answer_callback(callback, "РЈСЃР»СѓРіР° СѓСЃРїРµС€РЅРѕ СѓРґР°Р»РµРЅР°.")


@router.message(F.text == "РќР°СЃС‚СЂРѕРёС‚СЊ СЂР°Р±РѕС‡РёРµ С‡Р°СЃС‹")
async def working_hours_start(message: Message, state: FSMContext) -> None:
    """Р—Р°РїСѓСЃРєР°РµС‚ РЅР°СЃС‚СЂРѕР№РєСѓ СЂР°Р±РѕС‡РµРіРѕ РІСЂРµРјРµРЅРё."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await message.answer("Р’С‹Р±РµСЂРёС‚Рµ РґРµРЅСЊ РЅРµРґРµР»Рё:", reply_markup=_build_weekday_kb())


@router.callback_query(F.data.startswith("master:workday:"))
async def working_hours_day(callback: CallbackQuery, state: FSMContext) -> None:
    """Р’С‹Р±РѕСЂ РґРЅСЏ РЅРµРґРµР»Рё РґР»СЏ РЅР°СЃС‚СЂРѕР№РєРё С‡Р°СЃРѕРІ."""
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
        f"Р’РІРµРґРёС‚Рµ СЂР°Р±РѕС‡РёРµ С‡Р°СЃС‹ РґР»СЏ {_WEEKDAY_LABELS[weekday]} РІ С„РѕСЂРјР°С‚Рµ HH:MM-HH:MM.\n"
        "РџСЂРёРјРµСЂ: 10:00-19:00"
    )
    await state.update_data(last_bot_message_id=callback.message.message_id)


@router.message(MasterStates.workday_time_range)
async def working_hours_save(message: Message, state: FSMContext) -> None:
    """РЎРѕС…СЂР°РЅСЏРµС‚ СЂР°Р±РѕС‡РёРµ С‡Р°СЃС‹ РІС‹Р±СЂР°РЅРЅРѕРіРѕ РґРЅСЏ."""
    parsed = _parse_time_range(message.text or "")
    if parsed is None:
        await _send_fsm_prompt(message, state, "РќРµРІРµСЂРЅС‹Р№ С„РѕСЂРјР°С‚. РСЃРїРѕР»СЊР·СѓР№С‚Рµ HH:MM-HH:MM, РЅР°РїСЂРёРјРµСЂ 10:00-19:00")
        return
    start_time, end_time = parsed
    data = await state.get_data()
    master_id = int(data["master_id"])
    weekday = int(data["weekday"])
    await upsert_schedule_for_weekday(master_id=master_id, weekday=weekday, start_time=start_time, end_time=end_time)
    await state.clear()
    await message.answer(
        f"Р Р°Р±РѕС‡РёРµ С‡Р°СЃС‹ РЅР° {_WEEKDAY_LABELS[weekday]} СЃРѕС…СЂР°РЅРµРЅС‹: {start_time}-{end_time}."
    )


@router.message(F.text == "РџРѕСЂС‚С„РѕР»РёРѕ")
async def portfolio_start(message: Message, state: FSMContext) -> None:
    """Р—Р°РїСѓСЃРєР°РµС‚ РґРѕР±Р°РІР»РµРЅРёРµ СЂР°Р±РѕС‚С‹ РІ РїРѕСЂС‚С„РѕР»РёРѕ."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await state.set_state(MasterStates.portfolio_photo)
    await message.answer("РћС‚РїСЂР°РІСЊС‚Рµ С„РѕС‚Рѕ СЂР°Р±РѕС‚С‹ СЃ РїРѕРґРїРёСЃСЊСЋ (РїРѕРґРїРёСЃСЊ РЅРµРѕР±СЏР·Р°С‚РµР»СЊРЅР°).")


@router.message(MasterStates.portfolio_photo, F.photo)
async def portfolio_save(message: Message, state: FSMContext) -> None:
    """РЎРѕС…СЂР°РЅСЏРµС‚ РѕС‚РїСЂР°РІР»РµРЅРЅРѕРµ С„РѕС‚Рѕ РІ РїРѕСЂС‚С„РѕР»РёРѕ РјР°СЃС‚РµСЂР°."""
    data = await state.get_data()
    master_id = int(data["master_id"])
    file_id = message.photo[-1].file_id
    caption = message.caption
    await create_portfolio_item(master_id=master_id, photo_file_id=file_id, caption=caption)
    await state.clear()
    await message.answer("Р¤РѕС‚Рѕ РґРѕР±Р°РІР»РµРЅРѕ РІ РїРѕСЂС‚С„РѕР»РёРѕ.")


@router.message(MasterStates.portfolio_photo)
async def portfolio_expect_photo(message: Message) -> None:
    """РџРѕРґСЃРєР°Р·РєР°, РµСЃР»Рё РїСЂРёС€Р»Рѕ РЅРµ С„РѕС‚Рѕ."""
    await message.answer("РќСѓР¶РЅРѕ РѕС‚РїСЂР°РІРёС‚СЊ РёРјРµРЅРЅРѕ С„РѕС‚Рѕ. РџРѕРїСЂРѕР±СѓР№С‚Рµ РµС‰Рµ СЂР°Р·.")


async def _send_master_stats(message: Message, master_id: int, period: str) -> None:
    """РћС‚РїСЂР°РІР»СЏРµС‚ СЃС‚Р°С‚РёСЃС‚РёРєСѓ РјР°СЃС‚РµСЂР° Р·Р° РІС‹Р±СЂР°РЅРЅС‹Р№ РїРµСЂРёРѕРґ."""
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


@router.message(Command("СЃС‚Р°С‚РёСЃС‚РёРєР°"))
@router.message(F.text == "РЎС‚Р°С‚РёСЃС‚РёРєР°")
async def master_stats(message: Message) -> None:
    """РџРѕРєР°Р·С‹РІР°РµС‚ СЃС‚Р°С‚РёСЃС‚РёРєСѓ РјР°СЃС‚РµСЂР° Р·Р° С‚РµРєСѓС‰РёР№ РјРµСЃСЏС†."""
    master = await _master_from_message(message)
    if master is None:
        return
    await _send_master_stats(message=message, master_id=int(master["id"]), period="current")


@router.callback_query(F.data.startswith("master:stats:"))
async def master_stats_period(callback: CallbackQuery) -> None:
    """РџРµСЂРµРєР»СЋС‡Р°РµС‚ РїРµСЂРёРѕРґ СЃС‚Р°С‚РёСЃС‚РёРєРё РїРѕ РёРЅР»Р°Р№РЅ-РєРЅРѕРїРєР°Рј."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return

    period = callback.data.split(":")[2]
    if period not in {"current", "previous", "all"}:
        await callback.answer("РќРµРёР·РІРµСЃС‚РЅС‹Р№ РїРµСЂРёРѕРґ", show_alert=True)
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


@router.message(F.text == "Р—Р°РјРµС‚РєРё Рѕ РєР»РёРµРЅС‚Рµ")
async def note_start(message: Message, state: FSMContext) -> None:
    """РЎС‚Р°СЂС‚ РґРѕР±Р°РІР»РµРЅРёСЏ Р·Р°РјРµС‚РєРё Рѕ РєР»РёРµРЅС‚Рµ."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.set_state(MasterStates.note_client_query)
    await message.answer("Р’РІРµРґРёС‚Рµ РёРјСЏ РєР»РёРµРЅС‚Р° РёР»Рё @username РґР»СЏ РїРѕРёСЃРєР°:")


@router.message(MasterStates.note_client_query)
async def note_find_client(message: Message, state: FSMContext) -> None:
    """РџРѕРёСЃРє РєР»РёРµРЅС‚Р° РїРѕ РёРјРµРЅРё РёР»Рё username."""
    query = (message.text or "").strip()
    if not query:
        await message.answer("Р’РІРµРґРёС‚Рµ РЅРµРїСѓСЃС‚РѕР№ Р·Р°РїСЂРѕСЃ.")
        return

    clients = await find_clients_by_name_or_username(query=query, limit=20)
    if not clients:
        await message.answer("РљР»РёРµРЅС‚С‹ РЅРµ РЅР°Р№РґРµРЅС‹.")
        return

    if len(clients) == 1:
        await state.update_data(note_client_id=clients[0]["id"])
        await state.set_state(MasterStates.note_text)
        await message.answer(
            f"РљР»РёРµРЅС‚ РІС‹Р±СЂР°РЅ: {clients[0]['name']}. РўРµРїРµСЂСЊ РІРІРµРґРёС‚Рµ С‚РµРєСЃС‚ Р·Р°РјРµС‚РєРё."
        )
        return

    await message.answer(
        "РќР°Р№РґРµРЅРѕ РЅРµСЃРєРѕР»СЊРєРѕ РєР»РёРµРЅС‚РѕРІ. Р’С‹Р±РµСЂРёС‚Рµ РЅСѓР¶РЅРѕРіРѕ:",
        reply_markup=_build_clients_select_kb(clients),
    )


@router.callback_query(F.data.startswith("master:noteclient:"))
async def note_choose_client(callback: CallbackQuery, state: FSMContext) -> None:
    """Р’С‹Р±РѕСЂ РєР»РёРµРЅС‚Р° РёР· СЃРїРёСЃРєР° РґР»СЏ Р·Р°РјРµС‚РєРё."""
    if callback.message is None:
        await callback.answer()
        return
    master = await _master_from_callback(callback)
    if master is None:
        return
    client_id = int(callback.data.split(":")[2])
    await state.update_data(note_client_id=client_id)
    await state.set_state(MasterStates.note_text)
    await edit_or_answer_callback(callback, "Р’РІРµРґРёС‚Рµ С‚РµРєСЃС‚ Р·Р°РјРµС‚РєРё Рѕ РєР»РёРµРЅС‚Рµ:")


@router.message(MasterStates.note_text)
async def note_save(message: Message, state: FSMContext) -> None:
    """РЎРѕС…СЂР°РЅСЏРµС‚ Р·Р°РјРµС‚РєСѓ Рє РєР°СЂС‚РѕС‡РєРµ РєР»РёРµРЅС‚Р°."""
    note = (message.text or "").strip()
    if not note:
        await message.answer("Р—Р°РјРµС‚РєР° РЅРµ РјРѕР¶РµС‚ Р±С‹С‚СЊ РїСѓСЃС‚РѕР№.")
        return
    data = await state.get_data()
    client_id = data.get("note_client_id")
    if not client_id:
        await message.answer("РЎРµСЃСЃРёСЏ СѓСЃС‚Р°СЂРµР»Р°. РќР°С‡РЅРёС‚Рµ Р·Р°РЅРѕРІРѕ.")
        await state.clear()
        return
    await append_client_note(client_id=int(client_id), note=note)
    await state.clear()
    await message.answer("Р—Р°РјРµС‚РєР° СЃРѕС…СЂР°РЅРµРЅР°.")


@router.message(Command("РґРѕР±Р°РІРёС‚СЊ_РїРѕСЂС‚С„РѕР»РёРѕ"))
@router.message(F.text == "➕ Добавить портфолио")
async def portfolio_add_command(message: Message, state: FSMContext) -> None:
    """Р—Р°РїСѓСЃРєР°РµС‚ РѕС‚РґРµР»СЊРЅС‹Р№ СЃС†РµРЅР°СЂРёР№ РґРѕР±Р°РІР»РµРЅРёСЏ С„РѕС‚Рѕ РІ РїРѕСЂС‚С„РѕР»РёРѕ РїРѕ РєРѕРјР°РЅРґРµ."""
    master = await _master_from_message(message)
    if master is None:
        return
    await state.clear()
    await state.update_data(master_id=master["id"])
    await state.set_state(MasterStates.portfolio_photo_upload)
    await message.answer(
        "РћС‚РїСЂР°РІСЊС‚Рµ С„РѕС‚Рѕ СЂР°Р±РѕС‚С‹. РџРѕСЃР»Рµ С„РѕС‚Рѕ РјРѕР¶РЅРѕ РґРѕР±Р°РІРёС‚СЊ РїРѕРґРїРёСЃСЊ.",
        reply_markup=_build_portfolio_caption_kb(),
    )


@router.message(MasterStates.portfolio_photo_upload, F.photo)
async def portfolio_upload_photo(message: Message, state: FSMContext) -> None:
    """РџСЂРёРЅРёРјР°РµС‚ С„РѕС‚Рѕ РґР»СЏ РЅРѕРІРѕРіРѕ СЃС†РµРЅР°СЂРёСЏ РїРѕСЂС‚С„РѕР»РёРѕ Рё РїРµСЂРµС…РѕРґРёС‚ Рє РїРѕРґРїРёСЃРё."""
    await safe_delete(message)
    file_id = message.photo[-1].file_id
    await state.update_data(portfolio_file_id=file_id)
    await state.set_state(MasterStates.portfolio_caption)
    await message.answer(
        "Р’РІРµРґРёС‚Рµ РїРѕРґРїРёСЃСЊ Рє С„РѕС‚Рѕ РёР»Рё РЅР°Р¶РјРёС‚Рµ В«РџСЂРѕРїСѓСЃС‚РёС‚СЊ РїРѕРґРїРёСЃСЊВ».",
        reply_markup=_build_portfolio_caption_kb(),
    )


@router.message(MasterStates.portfolio_photo_upload)
async def portfolio_upload_expect_photo(message: Message) -> None:
    """РџРѕРґСЃРєР°Р·С‹РІР°РµС‚, С‡С‚Рѕ РІ СЃС†РµРЅР°СЂРёРё РґРѕР±Р°РІР»РµРЅРёСЏ РїРѕСЂС‚С„РѕР»РёРѕ РЅСѓР¶РЅРѕ РїСЂРёСЃР»Р°С‚СЊ С„РѕС‚Рѕ."""
    await message.answer("РќСѓР¶РЅРѕ РѕС‚РїСЂР°РІРёС‚СЊ РёРјРµРЅРЅРѕ С„РѕС‚Рѕ. РџРѕРїСЂРѕР±СѓР№С‚Рµ РµС‰С‘ СЂР°Р·.")


@router.callback_query(MasterStates.portfolio_caption, F.data == "master:portfolio:skip_caption")
async def portfolio_save_without_caption(callback: CallbackQuery, state: FSMContext) -> None:
    """РЎРѕС…СЂР°РЅСЏРµС‚ С„РѕС‚Рѕ РІ РїРѕСЂС‚С„РѕР»РёРѕ Р±РµР· РїРѕРґРїРёСЃРё."""
    if callback.message is None:
        await callback.answer()
        return
    data = await state.get_data()
    master_id = data.get("master_id")
    file_id = data.get("portfolio_file_id")
    if not master_id or not file_id:
        await state.clear()
        await edit_or_answer_callback(callback, "РЎРµСЃСЃРёСЏ СѓСЃС‚Р°СЂРµР»Р°. Р—Р°РїСѓСЃС‚РёС‚Рµ /РґРѕР±Р°РІРёС‚СЊ_РїРѕСЂС‚С„РѕР»РёРѕ СЃРЅРѕРІР°.")
        return
    await create_portfolio_item(master_id=int(master_id), photo_file_id=str(file_id), caption=None)
    await state.clear()
    await edit_or_answer_callback(callback, "Р¤РѕС‚Рѕ РґРѕР±Р°РІР»РµРЅРѕ РІ РїРѕСЂС‚С„РѕР»РёРѕ.")


@router.message(MasterStates.portfolio_caption)
async def portfolio_save_caption(message: Message, state: FSMContext) -> None:
    """РЎРѕС…СЂР°РЅСЏРµС‚ С„РѕС‚Рѕ РІ РїРѕСЂС‚С„РѕР»РёРѕ СЃ РїРѕРґРїРёСЃСЊСЋ."""
    data = await state.get_data()
    master_id = data.get("master_id")
    file_id = data.get("portfolio_file_id")
    if not master_id or not file_id:
        await state.clear()
        await message.answer("РЎРµСЃСЃРёСЏ СѓСЃС‚Р°СЂРµР»Р°. Р—Р°РїСѓСЃС‚РёС‚Рµ /РґРѕР±Р°РІРёС‚СЊ_РїРѕСЂС‚С„РѕР»РёРѕ СЃРЅРѕРІР°.")
        return

    caption = (message.text or "").strip() or None
    await create_portfolio_item(master_id=int(master_id), photo_file_id=str(file_id), caption=caption)
    await state.clear()
    await safe_delete(message)
    await message.answer("Р¤РѕС‚Рѕ РґРѕР±Р°РІР»РµРЅРѕ РІ РїРѕСЂС‚С„РѕР»РёРѕ.")


@router.callback_query(F.data == "master:cancel")
async def master_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    """РћС‚РјРµРЅР° Р°РєС‚РёРІРЅРѕРіРѕ СЃС†РµРЅР°СЂРёСЏ РјР°СЃС‚РµСЂР°."""
    if callback.message is None:
        await callback.answer()
        return
    await state.clear()
    await edit_or_answer_callback(callback, "Р”РµР№СЃС‚РІРёРµ РѕС‚РјРµРЅРµРЅРѕ.")

