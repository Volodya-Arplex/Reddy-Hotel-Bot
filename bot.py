"""
Официальный Telegram-бот гид и проверка свободных номеров для Отеля «Рэдди» ★★★
(Нижний Новгород, ул. Максима Горького, 115 — https://reddyhotel.ru/)

Работает полностью бесплатно на Render (Docker + Webhook + /health) без внешних платных API.
Живая занятость и актуальные цены подтягиваются напрямую из модуля бронирования сайта reddyhotel.ru.
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import html
import json
import logging
import os
import signal
import smtplib
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from hotel_data import (
    BOOKING_URL,
    CHECK_IN_TIME,
    CHECK_OUT_TIME,
    CONFERENCE_HALLS,
    CONTACTS_TEXT,
    EMAIL_BOOKING,
    GROUPS_TEXT,
    HERO_PHOTO,
    HISTORY_TEXT,
    HOTEL_ADDRESS,
    HOTEL_LAT,
    HOTEL_LON,
    HOTEL_NAME,
    LOYALTY_URL,
    PETS_AND_PARKING_TEXT,
    PHONE_BOOKING,
    PHONE_RECEPTION,
    PHONE_SALES,
    PROMOS_TEXT,
    RESTAURANT_PHOTOS,
    RESTAURANT_TEXT,
    ROOMS,
    ROOMS_BY_CODE,
    ROOMS_BY_ID,
    SITE_URL,
    TELEGRAM_CHANNEL_URL,
    TOUR_3D_URL,
    VK_URL,
    WELCOME_TEXT,
)
from uhotels import RoomAvailability, build_site_booking_url, fetch_availability

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("reddy-hotel-bot")

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
ADMIN_CHAT_ID_RAW = os.getenv("ADMIN_CHAT_ID", "").strip()
ADMIN_CHAT_ID = int(ADMIN_CHAT_ID_RAW) if ADMIN_CHAT_ID_RAW.lstrip("-").isdigit() else 0

# Опциональная отправка заявок на рабочую почту (SMTP)
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "465").strip() or "465")
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
LEAD_EMAIL_TO = os.getenv("LEAD_EMAIL_TO", "").strip()
LEAD_EMAIL_SALES = os.getenv("LEAD_EMAIL_SALES", "").strip()

WEBHOOK_URL = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()
PORT = int(os.getenv("PORT", "10000"))

if not TELEGRAM_TOKEN:
    raise RuntimeError("Укажите TELEGRAM_TOKEN в переменных окружения")

MSK = timezone(timedelta(hours=3))

MONTH_NAMES_RU = [
    "",
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
]

# ---------- Кнопки главного меню ----------

BTN_AVAIL = "📅 Свободные номера"
BTN_ROOMS = "🛏 Номера (с фото)"
BTN_HISTORY = "🏛 История отеля"
BTN_CONF = "🏢 Конференц-залы"
BTN_RESTAURANT = "🍽 Ресторан"
BTN_PROMOS = "🎁 Акции"
BTN_PETS = "🐶 Питомцы и парковка"
BTN_GROUPS = "👥 Группы"
BTN_LEAD = "📝 Оставить заявку"
BTN_CONTACTS = "📞 Контакты и карта"

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        [BTN_AVAIL, BTN_ROOMS],
        [BTN_HISTORY, BTN_CONF],
        [BTN_RESTAURANT, BTN_PROMOS],
        [BTN_PETS, BTN_GROUPS],
        [BTN_LEAD, BTN_CONTACTS],
    ],
    resize_keyboard=True,
    input_field_placeholder="Выберите раздел в меню 👇",
)

# Состояние пользователей в памяти
user_sessions: dict[int, dict[str, Any]] = {}


def today_msk() -> date:
    return datetime.now(MSK).date()


def fmt_date(d: date) -> str:
    return d.strftime("%d.%m.%Y")


def fmt_price(value: int) -> str:
    return f"{value:,}".replace(",", " ") + " ₽"


def nights_word(n: int) -> str:
    if 11 <= n % 100 <= 14:
        return f"{n} ночей"
    last = n % 10
    if last == 1:
        return f"{n} ночь"
    if 2 <= last <= 4:
        return f"{n} ночи"
    return f"{n} ночей"


def get_session(user_id: int) -> dict[str, Any]:
    if user_id not in user_sessions:
        t = today_msk()
        user_sessions[user_id] = {
            "adults": 2,
            "check_in": t,
            "check_out": t + timedelta(days=1),
            "cal_stage": "in",  # "in" | "out"
            "lead_step": None,  # None | "dates" | "contact"
            "lead_type": "",
            "lead_room": "",
            "lead_dates": "",
        }
    return user_sessions[user_id]


def clear_lead(user_id: int) -> None:
    s = get_session(user_id)
    s["lead_step"] = None


def next_weekend_range(base: date) -> tuple[date, date]:
    """Ближайшая пятница → воскресенье (2 ночи)."""
    days_until_fri = (4 - base.weekday()) % 7
    if days_until_fri == 0:
        fri = base
    else:
        fri = base + timedelta(days=days_until_fri)
    return fri, fri + timedelta(days=2)


# ---------- Вспомогательная работа с сообщениями ----------


async def safe_delete(msg) -> None:
    with suppress(Exception):
        await msg.delete()


async def send_or_edit_text(
    update: Update,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    query = update.callback_query
    if query and query.message:
        if query.message.photo:
            await safe_delete(query.message)
            await query.message.chat.send_message(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        try:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
            return
        except BadRequest as e:
            if "Message is not modified" in str(e):
                return
    if update.effective_chat:
        await update.effective_chat.send_message(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=True,
        )


async def send_or_edit_photo(
    update: Update,
    photo_url: str,
    caption: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    query = update.callback_query
    if query and query.message:
        if query.message.photo:
            try:
                await query.edit_message_media(
                    media=InputMediaPhoto(
                        media=photo_url,
                        caption=caption,
                        parse_mode=ParseMode.HTML,
                    ),
                    reply_markup=reply_markup,
                )
                return
            except BadRequest as e:
                if "Message is not modified" in str(e):
                    return
                logger.warning("Не удалось обновить фото, переотправляю: %s", e)
        await safe_delete(query.message)
        try:
            await query.message.chat.send_photo(
                photo=photo_url,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.warning("Ошибка отправки фото %s: %s", photo_url, e)
            await query.message.chat.send_message(
                text=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )
        return

    if update.effective_chat:
        try:
            await update.effective_chat.send_photo(
                photo=photo_url,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        except Exception as e:
            logger.warning("Ошибка отправки фото %s: %s", photo_url, e)
            await update.effective_chat.send_message(
                text=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
            )


# ---------- Календарь выбора дат ----------


def build_calendar_markup(
    year: int,
    month: int,
    stage: str,
    min_date: date,
    selected_in: date | None = None,
    adults: int = 2,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    # Навигация по месяцам
    prev_m = month - 1
    prev_y = year
    if prev_m < 1:
        prev_m = 12
        prev_y -= 1
    next_m = month + 1
    next_y = year
    if next_m > 12:
        next_m = 1
        next_y += 1

    can_prev = (prev_y, prev_m) >= (min_date.year, min_date.month)
    rows.append(
        [
            InlineKeyboardButton(
                "◀️" if can_prev else " ",
                callback_data=f"calnav:{stage}:{prev_y}:{prev_m}" if can_prev else "noop",
            ),
            InlineKeyboardButton(f"{MONTH_NAMES_RU[month]} {year}", callback_data="noop"),
            InlineKeyboardButton("▶️", callback_data=f"calnav:{stage}:{next_y}:{next_m}"),
        ]
    )

    # Дни недели
    rows.append([InlineKeyboardButton(d, callback_data="noop") for d in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")])

    # Сетка дат
    cal = calendar.Calendar(firstweekday=0)
    for week in cal.monthdayscalendar(year, month):
        week_btns: list[InlineKeyboardButton] = []
        for day_num in week:
            if day_num == 0:
                week_btns.append(InlineKeyboardButton(" ", callback_data="noop"))
                continue
            d = date(year, month, day_num)
            if d < min_date:
                week_btns.append(InlineKeyboardButton("·", callback_data="noop"))
            elif selected_in and d == selected_in and stage == "out":
                week_btns.append(InlineKeyboardButton(f"[{day_num}]", callback_data="noop"))
            else:
                week_btns.append(
                    InlineKeyboardButton(
                        str(day_num),
                        callback_data=f"calday:{stage}:{d.isoformat()}",
                    )
                )
        rows.append(week_btns)

    # Быстрый выбор количества гостей
    guest_row = []
    for g in (1, 2, 3, 4):
        mark = f"✅ {g}" if g == adults else f"{g}"
        guest_row.append(InlineKeyboardButton(f"👤 {mark}", callback_data=f"setguests:{g}:cal"))
    rows.append(guest_row)

    rows.append([InlineKeyboardButton("⬅️ К быстрым датам", callback_data="avail:menu")])
    return InlineKeyboardMarkup(rows)


# ---------- Экран проверки свободных номеров (LIVE) ----------


def build_avail_menu_markup(adults: int) -> InlineKeyboardMarkup:
    t = today_msk()
    fri, sun = next_weekend_range(t)
    guest_row = [
        InlineKeyboardButton(
            f"{'✅ ' if g == adults else ''}👤 {g}",
            callback_data=f"setguests:{g}:menu",
        )
        for g in (1, 2, 3, 4)
    ]
    return InlineKeyboardMarkup(
        [
            guest_row,
            [
                InlineKeyboardButton(
                    f"🔥 Сегодня → Завтра ({t.strftime('%d.%m')}–{(t + timedelta(days=1)).strftime('%d.%m')})",
                    callback_data=f"search:{t.isoformat()}:{(t + timedelta(days=1)).isoformat()}",
                )
            ],
            [
                InlineKeyboardButton(
                    f"📆 Завтра на 2 ночи ({(t + timedelta(days=1)).strftime('%d.%m')}–{(t + timedelta(days=3)).strftime('%d.%m')})",
                    callback_data=f"search:{(t + timedelta(days=1)).isoformat()}:{(t + timedelta(days=3)).isoformat()}",
                )
            ],
            [
                InlineKeyboardButton(
                    f"🎉 Выходные Пт–Вс ({fri.strftime('%d.%m')}–{sun.strftime('%d.%m')})",
                    callback_data=f"search:{fri.isoformat()}:{sun.isoformat()}",
                )
            ],
            [InlineKeyboardButton("🗓 Выбрать даты в календаре", callback_data="cal:open")],
            [InlineKeyboardButton("🌐 Открыть сайт бронирования", url=BOOKING_URL)],
        ]
    )


async def show_avail_menu(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    clear_lead(uid)
    s = get_session(uid)
    text = (
        "📅 <b>Проверка свободных номеров и актуальных цен</b>\n\n"
        "Данные подтягиваются <b>в реальном времени с сайта reddyhotel.ru</b> — "
        "вы сразу увидите, какие категории свободны, какие заняты, и точную стоимость проживания.\n\n"
        f"👥 Выбрано взрослых: <b>{s['adults']}</b>\n"
        f"🕐 Заезд с <b>{CHECK_IN_TIME}</b>, выезд до <b>{CHECK_OUT_TIME}</b>\n\n"
        "Выберите количество гостей и даты ниже 👇"
    )
    await send_or_edit_text(update, text, build_avail_menu_markup(s["adults"]))


async def show_calendar(update: Update, stage: str, year: int | None = None, month: int | None = None) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)
    t = today_msk()

    if stage == "in":
        min_d = t
        ref = date(year, month, 1) if (year and month) else t
        header = (
            "🗓 <b>Шаг 1 из 2: выберите дату ЗАЕЗДА</b>\n"
            f"👥 Гостей: <b>{s['adults']}</b>"
        )
        sel_in = None
    else:
        sel_in = s["check_in"]
        min_d = sel_in + timedelta(days=1)
        ref = date(year, month, 1) if (year and month) else min_d
        header = (
            f"🗓 <b>Шаг 2 из 2: выберите дату ВЫЕЗДА</b>\n"
            f"📥 Заезд: <b>{fmt_date(sel_in)}</b> | 👥 Гостей: <b>{s['adults']}</b>"
        )

    markup = build_calendar_markup(
        year=ref.year,
        month=ref.month,
        stage=stage,
        min_date=min_d,
        selected_in=sel_in,
        adults=s["adults"],
    )
    await send_or_edit_text(update, header, markup)


async def show_live_availability(
    update: Update,
    check_in: date,
    check_out: date,
    adults: int,
) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)
    s["check_in"] = check_in
    s["check_out"] = check_out
    s["adults"] = adults

    nights = max(1, (check_out - check_in).days)
    site_url = build_site_booking_url(check_in=check_in, check_out=check_out, adults=adults)

    await send_or_edit_text(
        update,
        f"⏳ Проверяю свободные номера и актуальные цены на сайте <b>reddyhotel.ru</b>\n"
        f"📅 <b>{fmt_date(check_in)} — {fmt_date(check_out)}</b> ({nights_word(nights)}, 👥 {adults})...",
    )

    try:
        rooms = await fetch_availability(check_in, check_out, adults=adults)
    except Exception as e:
        logger.exception("Ошибка запроса доступности uHotels: %s", e)
        err_markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("🔄 Повторить проверку", callback_data=f"search:{check_in.isoformat()}:{check_out.isoformat()}")],
                [InlineKeyboardButton("🌐 Проверить на сайте reddyhotel.ru", url=site_url)],
                [InlineKeyboardButton("📝 Оставить заявку", callback_data="lead:start:room")],
            ]
        )
        await send_or_edit_text(
            update,
            "⚠️ Не удалось временно получить данные с модуля бронирования.\n\n"
            f"Вы можете проверить наличие напрямую на сайте или позвонить на ресепшн:\n"
            f"📞 <b>{PHONE_RECEPTION}</b> (24/7) / отдел бронирования <b>{PHONE_BOOKING}</b>",
            err_markup,
        )
        return

    avail_rooms = [r for r in rooms if r.available]
    busy_rooms = [r for r in rooms if not r.available]

    lines = [
        f"📅 <b>Наличие номеров на {fmt_date(check_in)} — {fmt_date(check_out)}</b>",
        f"🌙 {nights_word(nights)} • 👥 Взрослых: <b>{adults}</b> • 🕐 {CHECK_IN_TIME}/{CHECK_OUT_TIME}",
        "<i>Актуальные данные с сайта reddyhotel.ru</i>\n",
    ]

    if avail_rooms:
        lines.append(f"🟢 <b>Свободно категорий: {len(avail_rooms)}</b>")
        for r in avail_rooms:
            free_note = f"осталось {r.free_count}" if r.free_count <= 5 else f"свободно {r.free_count}"
            lines.append(
                f"• <b>{html.escape(r.name)}</b>\n"
                f"  💰 от <b>{fmt_price(r.min_price)}</b> за {nights_word(nights)} ({free_note})"
            )
    else:
        lines.append("😔 <b>На выбранные даты свободных номеров онлайн не найдено.</b>")
        lines.append(
            f"Попробуйте изменить даты или уточните наличие по телефону ресепшн: <b>{PHONE_RECEPTION}</b>."
        )

    if busy_rooms:
        lines.append("\n🔴 <b>Заняты / нет мест на эти даты:</b>")
        for r in busy_rooms:
            lines.append(f"• <s>{html.escape(r.name)}</s> — занят")

    lines.append(
        f"\n💡 <i>Есть промокоды: <code>Семья</code> (−25% от 2 ночей) и <code>ИГРА</code> (−25% в день матча «Торпедо»).</i>\n"
        f"📞 Ресепшн 24/7: <b>{PHONE_RECEPTION}</b>"
    )

    buttons: list[list[InlineKeyboardButton]] = []
    for r in avail_rooms:
        short = ROOMS_BY_ID.get(r.room_id, {}).get("short_name") or r.name[:24]
        buttons.append(
            [
                InlineKeyboardButton(
                    f"🟢 {short} — от {fmt_price(r.min_price)}",
                    callback_data=f"availroom:{r.room_id}:{check_in.isoformat()}:{check_out.isoformat()}:{adults}:0",
                )
            ]
        )

    guest_row = [
        InlineKeyboardButton(
            f"{'✅ ' if g == adults else ''}👤 {g}",
            callback_data=f"setguests:{g}:res",
        )
        for g in (1, 2, 3, 4)
    ]
    buttons.append(guest_row)
    buttons.append(
        [
            InlineKeyboardButton("🗓 Другие даты", callback_data="cal:open"),
            InlineKeyboardButton("🔄 Обновить", callback_data=f"search:{check_in.isoformat()}:{check_out.isoformat()}"),
        ]
    )
    buttons.append(
        [
            InlineKeyboardButton("🌐 Забронировать на сайте", url=site_url),
            InlineKeyboardButton("📝 Оставить заявку", callback_data="lead:start:room"),
        ]
    )

    await send_or_edit_text(update, "\n".join(lines), InlineKeyboardMarkup(buttons))


async def show_avail_room_detail(
    update: Update,
    room_id: int,
    check_in: date,
    check_out: date,
    adults: int,
    photo_idx: int = 0,
) -> None:
    nights = max(1, (check_out - check_in).days)
    try:
        rooms = await fetch_availability(check_in, check_out, adults=adults)
    except Exception:
        await show_live_availability(update, check_in, check_out, adults)
        return

    match: RoomAvailability | None = next((r for r in rooms if r.room_id == room_id), None)
    static_room = ROOMS_BY_ID.get(room_id) or (ROOMS_BY_CODE.get(match.code) if match else None)

    if not match:
        await show_live_availability(update, check_in, check_out, adults)
        return

    photos = (static_room["photos"] if static_room else []) or match.photos or [HERO_PHOTO]
    photo_idx = photo_idx % len(photos)
    photo_url = photos[photo_idx]

    lines = [
        f"🛏 <b>{html.escape(match.name)}</b>",
        f"📅 <b>{fmt_date(check_in)} — {fmt_date(check_out)}</b> ({nights_word(nights)}, 👥 {adults})",
    ]
    if static_room:
        lines.append(f"📐 {static_room['area']} • 👥 {static_room['capacity']}")
        lines.append(f"🛌 {static_room['beds']}")
    if match.available:
        lines.append(f"🟢 <b>Свободно номеров: {match.free_count}</b>\n")
        lines.append("<b>Актуальные тарифы с сайта:</b>")
        for t in match.tariffs[:4]:
            meal = f" ({t.meals})" if t.meals else ""
            lines.append(f"• {html.escape(t.name)}{html.escape(meal)} — <b>{fmt_price(t.price)}</b>")
    else:
        lines.append("🔴 <b>На выбранные даты занят</b>")

    lines.append(f"\n📞 Ресепшн 24/7: <b>{PHONE_RECEPTION}</b>")

    kb: list[list[InlineKeyboardButton]] = []
    if len(photos) > 1:
        kb.append(
            [
                InlineKeyboardButton(
                    "◀️ Фото",
                    callback_data=f"availroom:{room_id}:{check_in.isoformat()}:{check_out.isoformat()}:{adults}:{(photo_idx - 1) % len(photos)}",
                ),
                InlineKeyboardButton(f"📷 {photo_idx + 1}/{len(photos)}", callback_data="noop"),
                InlineKeyboardButton(
                    "Фото ▶️",
                    callback_data=f"availroom:{room_id}:{check_in.isoformat()}:{check_out.isoformat()}:{adults}:{(photo_idx + 1) % len(photos)}",
                ),
            ]
        )
    kb.append(
        [
            InlineKeyboardButton("🌐 Забронировать на сайте", url=match.booking_url),
            InlineKeyboardButton("📝 Оставить заявку", callback_data=f"lead:room:{room_id}"),
        ]
    )
    kb.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад к списку на эти даты",
                callback_data=f"search:{check_in.isoformat()}:{check_out.isoformat()}",
            )
        ]
    )

    await send_or_edit_photo(update, photo_url, "\n".join(lines), InlineKeyboardMarkup(kb))


# ---------- Гид по номерам (с фото + живой статус на сегодня) ----------


async def show_room_guide(update: Update, room_idx: int = 0, photo_idx: int = 0) -> None:
    room_idx = room_idx % len(ROOMS)
    room = ROOMS[room_idx]
    photos = room["photos"]
    photo_idx = photo_idx % len(photos)

    # Пробуем подтянуть живую цену на сегодня → завтра (с кэшем 60с)
    live_line = ""
    t = today_msk()
    tomorrow = t + timedelta(days=1)
    with suppress(Exception):
        live_rooms = await fetch_availability(t, tomorrow, adults=2, use_cache=True)
        matched = next((r for r in live_rooms if r.room_id == room["room_id"] or r.code == room["code"]), None)
        if matched:
            if matched.available:
                live_line = f"\n🟢 <b>Сегодня свободен:</b> от <b>{fmt_price(matched.min_price)}</b>/ночь (осталось {matched.free_count})"
            else:
                live_line = "\n🔴 <b>На сегодня (1 ночь) занят</b> — проверьте другие даты 👇"

    caption = (
        f"🛏 <b>{room['name']}</b> ({room_idx + 1}/{len(ROOMS)})\n\n"
        f"📐 <b>Площадь:</b> {room['area']}\n"
        f"👥 <b>Вместимость:</b> {room['capacity']}\n"
        f"🛌 <b>Кровати:</b> {room['beds']}\n"
        f"➕ <b>Доп. место:</b> {room['extra_bed']}\n"
        f"{live_line}\n\n"
        f"{room['desc']}\n\n"
        f"📞 Ресепшн 24/7: <b>{PHONE_RECEPTION}</b>"
    )

    kb = [
        [
            InlineKeyboardButton("◀️ Фото", callback_data=f"room:{room_idx}:{(photo_idx - 1) % len(photos)}"),
            InlineKeyboardButton(f"📷 {photo_idx + 1}/{len(photos)}", callback_data="noop"),
            InlineKeyboardButton("Фото ▶️", callback_data=f"room:{room_idx}:{(photo_idx + 1) % len(photos)}"),
        ],
        [
            InlineKeyboardButton("⬅️ Пред. номер", callback_data=f"room:{(room_idx - 1) % len(ROOMS)}:0"),
            InlineKeyboardButton(f"Номер {room_idx + 1}/{len(ROOMS)}", callback_data="noop"),
            InlineKeyboardButton("След. номер ➡️", callback_data=f"room:{(room_idx + 1) % len(ROOMS)}:0"),
        ],
        [
            InlineKeyboardButton("📅 Проверить даты и цены", callback_data="avail:menu"),
        ],
        [
            InlineKeyboardButton("🌐 На сайте", url=room["url"]),
            InlineKeyboardButton("📝 Оставить заявку", callback_data=f"lead:room:{room['room_id']}"),
        ],
    ]
    await send_or_edit_photo(update, photos[photo_idx], caption, InlineKeyboardMarkup(kb))


# ---------- Конференц-залы (с фото) ----------


async def show_conference_guide(update: Update, hall_idx: int = 0, photo_idx: int = 0) -> None:
    hall_idx = hall_idx % len(CONFERENCE_HALLS)
    hall = CONFERENCE_HALLS[hall_idx]
    photos = hall["photos"]
    photo_idx = photo_idx % len(photos)

    caption = (
        f"🏢 <b>Конгресс-центр «Рэдди» — {hall['name']}</b> ({hall_idx + 1}/{len(CONFERENCE_HALLS)})\n\n"
        f"📐 <b>Площадь:</b> {hall['area']}\n"
        f"👥 <b>Вместимость:</b> {hall['capacity']}\n"
        f"🪑 <b>Рассадки:</b> {hall['layouts']}\n"
        f"📽 <b>Оборудование:</b> {hall['equipment']}\n\n"
        "Организуем кофе-брейки, бизнес-ланчи и фуршеты под ваше мероприятие.\n"
        f"📞 Отдел продаж: <b>{PHONE_SALES}</b>"
    )

    kb = [
        [
            InlineKeyboardButton("◀️ Фото", callback_data=f"conf:{hall_idx}:{(photo_idx - 1) % len(photos)}"),
            InlineKeyboardButton(f"📷 {photo_idx + 1}/{len(photos)}", callback_data="noop"),
            InlineKeyboardButton("Фото ▶️", callback_data=f"conf:{hall_idx}:{(photo_idx + 1) % len(photos)}"),
        ],
        [
            InlineKeyboardButton("⬅️ Пред. зал", callback_data=f"conf:{(hall_idx - 1) % len(CONFERENCE_HALLS)}:0"),
            InlineKeyboardButton(f"Зал {hall_idx + 1}/{len(CONFERENCE_HALLS)}", callback_data="noop"),
            InlineKeyboardButton("След. зал ➡️", callback_data=f"conf:{(hall_idx + 1) % len(CONFERENCE_HALLS)}:0"),
        ],
        [
            InlineKeyboardButton("📝 Заявка на конференц-зал", callback_data=f"lead:conf:{hall['key']}"),
            InlineKeyboardButton("🕶 3D-тур", url=TOUR_3D_URL),
        ],
    ]
    await send_or_edit_photo(update, photos[photo_idx], caption, InlineKeyboardMarkup(kb))


# ---------- Ресторан (с фото) ----------


async def show_restaurant(update: Update, photo_idx: int = 0) -> None:
    photo_idx = photo_idx % len(RESTAURANT_PHOTOS)
    kb = [
        [
            InlineKeyboardButton("◀️ Фото", callback_data=f"rest:{(photo_idx - 1) % len(RESTAURANT_PHOTOS)}"),
            InlineKeyboardButton(f"📷 {photo_idx + 1}/{len(RESTAURANT_PHOTOS)}", callback_data="noop"),
            InlineKeyboardButton("Фото ▶️", callback_data=f"rest:{(photo_idx + 1) % len(RESTAURANT_PHOTOS)}"),
        ],
        [
            InlineKeyboardButton("🌐 Забронировать номер с завтраком", url=BOOKING_URL),
        ],
    ]
    await send_or_edit_photo(update, RESTAURANT_PHOTOS[photo_idx], RESTAURANT_TEXT, InlineKeyboardMarkup(kb))


# ---------- Информационные разделы ----------


async def show_history(update: Update) -> None:
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📅 Проверить свободные номера", callback_data="avail:menu"),
                InlineKeyboardButton("🛏 Номера с фото", callback_data="room:0:0"),
            ],
            [InlineKeyboardButton("🌐 Официальный сайт reddyhotel.ru", url=SITE_URL)],
        ]
    )
    await send_or_edit_photo(update, HERO_PHOTO, HISTORY_TEXT, kb)


async def show_promos(update: Update) -> None:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📅 Проверить цены на даты", callback_data="avail:menu")],
            [
                InlineKeyboardButton("🌐 Бронировать с промокодом", url=BOOKING_URL),
                InlineKeyboardButton("⭐ Программа лояльности", url=LOYALTY_URL),
            ],
        ]
    )
    await send_or_edit_text(update, PROMOS_TEXT, kb)


async def show_pets_parking(update: Update) -> None:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📅 Проверить свободные номера", callback_data="avail:menu")],
            [
                InlineKeyboardButton("🌐 Забронировать на сайте", url=BOOKING_URL),
                InlineKeyboardButton("📝 Оставить заявку", callback_data="lead:start:room"),
            ],
        ]
    )
    await send_or_edit_text(update, PETS_AND_PARKING_TEXT, kb)


async def show_groups(update: Update) -> None:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📝 Оставить заявку на группу", callback_data="lead:start:group")],
            [InlineKeyboardButton("🏢 Посмотреть конференц-залы", callback_data="conf:0:0")],
        ]
    )
    await send_or_edit_text(update, GROUPS_TEXT, kb)


async def show_contacts(update: Update) -> None:
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📍 Показать отель на карте", callback_data="map:show")],
            [
                InlineKeyboardButton("🌐 Забронировать на сайте", url=BOOKING_URL),
                InlineKeyboardButton("📝 Оставить заявку", callback_data="lead:menu"),
            ],
            [
                InlineKeyboardButton("📢 Telegram-канал", url=TELEGRAM_CHANNEL_URL),
                InlineKeyboardButton("💙 ВКонтакте", url=VK_URL),
            ],
        ]
    )
    await send_or_edit_text(update, CONTACTS_TEXT, kb)


# ---------- Пошаговая форма заявки (в чат администратору) ----------


async def show_lead_menu(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    clear_lead(uid)
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🛏 Заявка на бронирование номера", callback_data="lead:start:room")],
            [InlineKeyboardButton("🏢 Заявка на конференц-зал", callback_data="lead:start:conf")],
            [InlineKeyboardButton("👥 Заявка на групповой заезд", callback_data="lead:start:group")],
            [InlineKeyboardButton("🌐 Забронировать сразу на сайте", url=BOOKING_URL)],
        ]
    )
    text = (
        "📝 <b>Оставить заявку в отель «Рэдди»</b>\n\n"
        "Выберите, что вас интересует — заявка сразу уйдёт нашему администратору, "
        "и мы свяжемся с вами в ближайшее время.\n\n"
        f"Или позвоните напрямую:\n"
        f"• Ресепшн 24/7: <b>{PHONE_RECEPTION}</b>\n"
        f"• Бронирование: <b>{PHONE_BOOKING}</b>\n"
        f"• Конференции и группы: <b>{PHONE_SALES}</b>"
    )
    await send_or_edit_text(update, text, kb)


async def start_lead_flow(update: Update, lead_type: str, prefill_room: str = "") -> None:
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)
    s["lead_type"] = lead_type
    s["lead_room"] = prefill_room
    s["lead_step"] = "dates"

    type_titles = {
        "room": "🛏 Бронирование номера",
        "conf": "🏢 Аренда конференц-зала",
        "group": "👥 Групповой заезд",
    }
    title = type_titles.get(lead_type, "Заявка")
    room_note = f"\nВыбрано: <b>{html.escape(prefill_room)}</b>" if prefill_room else ""

    kb_rows: list[list[InlineKeyboardButton]] = []
    if lead_type == "room" and s.get("check_in") and s.get("check_out"):
        preset = f"{fmt_date(s['check_in'])} – {fmt_date(s['check_out'])}, {s['adults']} взр."
        kb_rows.append([InlineKeyboardButton(f"✅ Использовать: {preset}", callback_data="lead:usedates")])
    kb_rows.append([InlineKeyboardButton("❌ Отмена", callback_data="lead:cancel")])

    text = (
        f"📝 <b>{title}</b>{room_note}\n\n"
        "<b>Шаг 1 из 2:</b> напишите желаемые <b>даты и количество гостей</b> "
        "(и, если нужно, пожелания: «с собакой», «нужна парковка», «с завтраком»)."
    )
    await send_or_edit_text(update, text, InlineKeyboardMarkup(kb_rows))


async def ask_lead_contact(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)
    s["lead_step"] = "contact"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="lead:cancel")]])
    text = (
        "📝 <b>Шаг 2 из 2:</b> напишите ваше <b>имя и номер телефона</b> "
        "(например: <i>Иван, +7 900 123-45-67</i>)."
    )
    await send_or_edit_text(update, text, kb)


def _send_lead_email_sync(subject: str, body: str, recipients: list[str]) -> None:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = SMTP_USER
    msg["To"] = ", ".join(recipients)
    msg.set_content(body)

    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
    else:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)


async def send_lead_email(lead_type: str, subject: str, body: str) -> None:
    if not (SMTP_HOST and SMTP_USER and SMTP_PASSWORD):
        return
    raw_to = LEAD_EMAIL_SALES if (lead_type in ("conf", "group") and LEAD_EMAIL_SALES) else LEAD_EMAIL_TO
    if not raw_to:
        raw_to = SMTP_USER
    recipients = [addr.strip() for addr in raw_to.replace(";", ",").split(",") if addr.strip()]
    if not recipients:
        return
    try:
        await asyncio.to_thread(_send_lead_email_sync, subject, body, recipients)
        logger.info("Заявка отправлена на почту: %s", ", ".join(recipients))
    except Exception as e:
        logger.error("Ошибка отправки заявки на почту (%s): %s", ", ".join(recipients), e)


async def finish_lead(update: Update, context: ContextTypes.DEFAULT_TYPE, contact_text: str) -> None:
    user = update.effective_user
    uid = user.id if user else 0
    s = get_session(uid)

    lead_type = s.get("lead_type", "")
    type_titles = {
        "room": "🛏 Бронирование номера",
        "conf": "🏢 Конференц-зал",
        "group": "👥 Групповой заезд",
    }
    title = type_titles.get(lead_type, "Заявка")
    room_info = s.get("lead_room") or "не указано"
    dates_info = s.get("lead_dates") or "не указано"

    username_str = f"@{user.username}" if (user and user.username) else "без username"
    full_name = user.full_name if user else "Гость"

    admin_msg = (
        f"🔔 <b>Новая заявка из Telegram-бота «Рэдди»</b>\n\n"
        f"📌 <b>Тип:</b> {title}\n"
        f"🏷 <b>Категория / зал:</b> {html.escape(room_info)}\n"
        f"📅 <b>Даты и пожелания:</b> {html.escape(dates_info)}\n"
        f"📞 <b>Контакт:</b> {html.escape(contact_text)}\n"
        f"👤 <b>Telegram:</b> {html.escape(full_name)} ({html.escape(username_str)}, ID <code>{uid}</code>)"
    )

    if ADMIN_CHAT_ID:
        try:
            await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=admin_msg,
                parse_mode=ParseMode.HTML,
            )
        except Exception as e:
            logger.error("Не удалось отправить заявку в ADMIN_CHAT_ID=%s: %s", ADMIN_CHAT_ID, e)
    else:
        logger.info("Заявка (ADMIN_CHAT_ID не задан): %s", admin_msg)

    email_subject = f"Заявка из Telegram-бота «Рэдди»: {title}"
    email_body = (
        f"Новая заявка из Telegram-бота отеля «Рэдди»\n"
        f"----------------------------------------\n"
        f"Тип заявки: {title}\n"
        f"Категория / зал: {room_info}\n"
        f"Даты и пожелания: {dates_info}\n"
        f"Контакт гостя: {contact_text}\n"
        f"Telegram: {full_name} ({username_str}, ID {uid})\n"
    )
    await send_lead_email(lead_type, email_subject, email_body)

    clear_lead(uid)

    site_url = build_site_booking_url(
        check_in=s.get("check_in"),
        check_out=s.get("check_out"),
        adults=s.get("adults", 2),
    )
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🌐 Забронировать онлайн на сайте", url=site_url)],
            [InlineKeyboardButton("📅 Проверить свободные номера", callback_data="avail:menu")],
        ]
    )
    reply_text = (
        "✅ <b>Спасибо! Ваша заявка принята.</b>\n\n"
        "Администратор свяжется с вами в ближайшее время.\n\n"
        "Если хотите оформить бронь мгновенно — перейдите на наш сайт, "
        "либо позвоните на ресепшн (работаем 24/7):\n"
        f"📞 Ресепшн: <b>{PHONE_RECEPTION}</b>\n"
        f"📞 Отдел бронирования (08:00–20:00): <b>{PHONE_BOOKING}</b>\n"
        f"✉️ <code>{EMAIL_BOOKING}</code>"
    )
    if update.effective_chat:
        await update.effective_chat.send_message(
            text=reply_text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )


# ---------- Команды и обработчики ----------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    clear_lead(uid)
    if not update.effective_chat:
        return

    inline_kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📅 Свободные номера и цены (LIVE)", callback_data="avail:menu")],
            [
                InlineKeyboardButton("🛏 Номера с фото", callback_data="room:0:0"),
                InlineKeyboardButton("🏛 История отеля", callback_data="info:history"),
            ],
            [
                InlineKeyboardButton("🏢 Конференц-залы", callback_data="conf:0:0"),
                InlineKeyboardButton("🌐 Сайт бронирования", url=BOOKING_URL),
            ],
        ]
    )

    try:
        await update.effective_chat.send_photo(
            photo=HERO_PHOTO,
            caption=WELCOME_TEXT,
            parse_mode=ParseMode.HTML,
            reply_markup=inline_kb,
        )
    except Exception:
        await update.effective_chat.send_message(
            text=WELCOME_TEXT,
            parse_mode=ParseMode.HTML,
            reply_markup=inline_kb,
        )

    await update.effective_chat.send_message(
        text="Меню гида всегда под рукой внизу экрана 👇",
        reply_markup=MAIN_KEYBOARD,
    )


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Полезная команда для настройки ADMIN_CHAT_ID на Render."""
    chat = update.effective_chat
    user = update.effective_user
    if not chat:
        return
    await chat.send_message(
        f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>\n"
        f"👤 <b>User ID:</b> <code>{user.id if user else 0}</code>\n\n"
        "<i>Укажите этот Chat ID в переменной окружения ADMIN_CHAT_ID на Render, "
        "чтобы получать заявки гостей сюда.</i>",
        parse_mode=ParseMode.HTML,
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    await query.answer()

    data = query.data or ""
    if data == "noop":
        return

    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)

    if data == "avail:menu":
        await show_avail_menu(update)
        return

    if data == "cal:open":
        s["cal_stage"] = "in"
        await show_calendar(update, stage="in")
        return

    if data.startswith("calnav:"):
        _, stage, y_str, m_str = data.split(":")
        await show_calendar(update, stage=stage, year=int(y_str), month=int(m_str))
        return

    if data.startswith("calday:"):
        _, stage, iso = data.split(":")
        chosen = date.fromisoformat(iso)
        if stage == "in":
            s["check_in"] = chosen
            if s["check_out"] <= chosen:
                s["check_out"] = chosen + timedelta(days=1)
            s["cal_stage"] = "out"
            await show_calendar(update, stage="out", year=chosen.year, month=chosen.month)
        else:
            if chosen <= s["check_in"]:
                chosen = s["check_in"] + timedelta(days=1)
            s["check_out"] = chosen
            await show_live_availability(update, s["check_in"], s["check_out"], s["adults"])
        return

    if data.startswith("setguests:"):
        _, g_str, target = data.split(":")
        s["adults"] = int(g_str)
        if target == "menu":
            await show_avail_menu(update)
        elif target == "cal":
            await show_calendar(update, stage=s.get("cal_stage", "in"))
        else:
            await show_live_availability(update, s["check_in"], s["check_out"], s["adults"])
        return

    if data.startswith("search:"):
        _, d_in_s, d_out_s = data.split(":")
        await show_live_availability(
            update,
            date.fromisoformat(d_in_s),
            date.fromisoformat(d_out_s),
            s["adults"],
        )
        return

    if data.startswith("availroom:"):
        _, rid_s, d_in_s, d_out_s, ad_s, pidx_s = data.split(":")
        await show_avail_room_detail(
            update,
            room_id=int(rid_s),
            check_in=date.fromisoformat(d_in_s),
            check_out=date.fromisoformat(d_out_s),
            adults=int(ad_s),
            photo_idx=int(pidx_s),
        )
        return

    if data.startswith("room:"):
        _, ridx_s, pidx_s = data.split(":")
        await show_room_guide(update, int(ridx_s), int(pidx_s))
        return

    if data.startswith("conf:"):
        _, hidx_s, pidx_s = data.split(":")
        await show_conference_guide(update, int(hidx_s), int(pidx_s))
        return

    if data.startswith("rest:"):
        _, pidx_s = data.split(":")
        await show_restaurant(update, int(pidx_s))
        return

    if data == "info:history":
        await show_history(update)
        return

    if data == "map:show":
        if query.message:
            await query.message.chat.send_venue(
                latitude=HOTEL_LAT,
                longitude=HOTEL_LON,
                title=HOTEL_NAME,
                address=HOTEL_ADDRESS,
            )
        return

    if data == "lead:menu":
        await show_lead_menu(update)
        return

    if data == "lead:cancel":
        clear_lead(uid)
        await send_or_edit_text(update, "Заявка отменена. Выберите нужный раздел в меню 👇")
        return

    if data == "lead:usedates":
        s["lead_dates"] = f"{fmt_date(s['check_in'])} – {fmt_date(s['check_out'])}, {s['adults']} взр."
        await ask_lead_contact(update)
        return

    if data.startswith("lead:start:"):
        lead_type = data.split(":")[2]
        await start_lead_flow(update, lead_type)
        return

    if data.startswith("lead:room:"):
        rid = int(data.split(":")[2])
        rname = ROOMS_BY_ID.get(rid, {}).get("name", f"Номер #{rid}")
        await start_lead_flow(update, "room", prefill_room=rname)
        return

    if data.startswith("lead:conf:"):
        key = data.split(":")[2]
        hname = next((h["name"] for h in CONFERENCE_HALLS if h["key"] == key), "Конференц-зал")
        await start_lead_flow(update, "conf", prefill_room=hname)
        return


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)

    # Навигация по кнопкам нижнего меню (сбрасывает незавершённую заявку)
    menu_handlers = {
        BTN_AVAIL: show_avail_menu,
        BTN_ROOMS: lambda u: show_room_guide(u, 0, 0),
        BTN_HISTORY: show_history,
        BTN_CONF: lambda u: show_conference_guide(u, 0, 0),
        BTN_RESTAURANT: lambda u: show_restaurant(u, 0),
        BTN_PROMOS: show_promos,
        BTN_PETS: show_pets_parking,
        BTN_GROUPS: show_groups,
        BTN_LEAD: show_lead_menu,
        BTN_CONTACTS: show_contacts,
    }
    if text in menu_handlers:
        clear_lead(uid)
        await menu_handlers[text](update)
        return

    # Если гость заполняет форму заявки
    if s.get("lead_step") == "dates":
        s["lead_dates"] = text
        await ask_lead_contact(update)
        return

    if s.get("lead_step") == "contact":
        await finish_lead(update, context, text)
        return

    # Подсказка по свободным сообщениям
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📅 Свободные номера и цены", callback_data="avail:menu")],
            [
                InlineKeyboardButton("🛏 Номера с фото", callback_data="room:0:0"),
                InlineKeyboardButton("📝 Оставить заявку", callback_data="lead:menu"),
            ],
            [InlineKeyboardButton("🌐 Сайт бронирования reddyhotel.ru", url=BOOKING_URL)],
        ]
    )
    await update.message.reply_text(
        "Воспользуйтесь кнопками меню ниже, чтобы посмотреть свободные номера, фото и услуги отеля «Рэдди».\n\n"
        f"Если нужен срочный ответ — звоните на круглосуточный ресепшн: <b>{PHONE_RECEPTION}</b>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


# ---------- Инициализация и запуск (Render Webhook + /health / Polling) ----------


async def post_init(app: Application) -> None:
    commands = [
        BotCommand("start", "Главное меню и гид по отелю"),
        BotCommand("rooms", "Номера с фото"),
        BotCommand("availability", "Свободные номера и цены"),
        BotCommand("contacts", "Контакты и карта"),
        BotCommand("myid", "Узнать ID чата для заявок"),
    ]
    with suppress(Exception):
        await app.bot.set_my_commands(commands)
    me = await app.bot.get_me()
    logger.info("Бот %s (@%s) запущен (ADMIN_CHAT_ID=%s)", HOTEL_NAME, me.username, ADMIN_CHAT_ID)


async def run_webhook_with_health(app: Application) -> None:
    import tornado.web

    class HealthHandler(tornado.web.RequestHandler):
        def get(self):
            self.set_status(200)
            self.write("OK — Reddy Hotel Bot is alive!")

        def head(self):
            self.set_status(200)

    class TelegramWebhookHandler(tornado.web.RequestHandler):
        def initialize(self, ptb_app: Application, secret_token: str):
            self.ptb_app = ptb_app
            self.secret_token = secret_token

        async def post(self):
            incoming = self.request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if incoming != self.secret_token:
                self.set_status(403)
                self.write("Forbidden")
                return
            try:
                data = json.loads(self.request.body.decode("utf-8"))
                update = Update.de_json(data, self.ptb_app.bot)
                if update:
                    await self.ptb_app.update_queue.put(update)
            except Exception:
                logger.exception("Ошибка разбора webhook")
            self.set_status(200)
            self.write("OK")

    secret = hashlib.sha256(TELEGRAM_TOKEN.encode()).hexdigest()[:32]
    url_path = f"webhook/{secret[:16]}"
    full_url = f"{WEBHOOK_URL.rstrip('/')}/{url_path}"

    await app.initialize()
    await post_init(app)
    await app.start()
    await app.bot.set_webhook(
        url=full_url,
        secret_token=secret,
        drop_pending_updates=False,
    )

    tornado_app = tornado.web.Application(
        [
            (r"/", HealthHandler),
            (r"/health", HealthHandler),
            (
                rf"/{url_path}",
                TelegramWebhookHandler,
                {"ptb_app": app, "secret_token": secret},
            ),
        ]
    )
    tornado_app.listen(PORT, address="0.0.0.0")
    logger.info("Запуск Reddy Hotel Bot: Webhook + /health на порту %s", PORT)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    try:
        await stop_event.wait()
    finally:
        with suppress(Exception):
            await app.stop()
        with suppress(Exception):
            await app.shutdown()


def main() -> None:
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_start))
    app.add_handler(CommandHandler("rooms", lambda u, c: show_room_guide(u, 0, 0)))
    app.add_handler(CommandHandler("availability", lambda u, c: show_avail_menu(u)))
    app.add_handler(CommandHandler("contacts", lambda u, c: show_contacts(u)))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    if WEBHOOK_URL:
        asyncio.run(run_webhook_with_health(app))
    else:
        logger.info("Запуск Reddy Hotel Bot в режиме Polling")
        app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
