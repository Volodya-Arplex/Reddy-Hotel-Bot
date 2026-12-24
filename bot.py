"""
Официальный Telegram-бот гид и проверка свободных номеров для Отеля «Рэдди» ★★★
(Нижний Новгород, ул. Максима Горького, 115 — https://reddyhotel.ru/)

Возможности:
- Живая проверка свободных номеров и актуальных цен с reddyhotel.ru (uHotels API)
- Ввод промокодов (Семья, ИГРА) с пересчётом цены со скидкой
- Гид по 7 категориям номеров, 6 конференц-залам и ресторану с реальными фото
- Пошаговые заявки в Telegram (ADMIN_CHAT_ID) + дублирование на рабочую почту (SMTP)
- Отзывы и предложения гостей в отдельный закрытый чат админов (REVIEWS_CHAT_ID)
- Панель администратора (видна только админам): статистика, список пользователей,
  предупреждения / бан на 7 дней / бан навсегда, выдача прав руководителям
- Усиленная защита: RBAC, анти-флуд, валидация входных данных, constant-time webhook check
"""

from __future__ import annotations

import asyncio
import calendar
import hashlib
import hmac
import html
import json
import logging
import os
import re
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
from storage import (
    PROMO_CODES,
    BotStorage,
    PromoRule,
    RateLimiter,
    apply_promo_price,
    resolve_promo,
)
from uhotels import RoomAvailability, build_site_booking_url, fetch_availability

load_dotenv()

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
# Не светим TELEGRAM_TOKEN в логах Render
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("reddy-hotel-bot")


def _env_int(name: str, default: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if raw and raw.lstrip("-").isdigit():
        return int(raw)
    return default


TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
OWNER_ID = _env_int("OWNER_ID", 1174815437)
ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "").strip()
ADMIN_CHAT_ID = _env_int("ADMIN_CHAT_ID", 0)
REVIEWS_CHAT_ID = _env_int("REVIEWS_CHAT_ID", 0)

# Опциональная отправка заявок на рабочую почту (SMTP)
SMTP_HOST = os.getenv("SMTP_HOST", "").strip()
SMTP_PORT = _env_int("SMTP_PORT", 465) or 465
SMTP_USER = os.getenv("SMTP_USER", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()
LEAD_EMAIL_TO = os.getenv("LEAD_EMAIL_TO", "").strip()
LEAD_EMAIL_SALES = os.getenv("LEAD_EMAIL_SALES", "").strip()

WEBHOOK_URL = (os.getenv("WEBHOOK_URL") or os.getenv("RENDER_EXTERNAL_URL") or "").strip()
PORT = _env_int("PORT", 10000) or 10000

MAX_TEXT_LEN = 1000
MAX_WEBHOOK_BYTES = 256 * 1024
USERS_PER_PAGE = 8

if not TELEGRAM_TOKEN:
    raise RuntimeError("Укажите TELEGRAM_TOKEN в переменных окружения")

storage = BotStorage(
    env_owner_id=OWNER_ID,
    env_admin_ids_raw=ADMIN_IDS_RAW,
    env_admin_chat_id=ADMIN_CHAT_ID,
    env_reviews_chat_id=REVIEWS_CHAT_ID,
)
rate_limiter = RateLimiter(max_events=10, window_sec=5.0)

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
BTN_REVIEW = "⭐ Оставить отзыв"
BTN_CONTACTS = "📞 Контакты и карта"
BTN_ADMIN = "🛡 Админ-панель"


def get_main_keyboard(user_id: int) -> ReplyKeyboardMarkup:
    rows = [
        [BTN_AVAIL, BTN_ROOMS],
        [BTN_HISTORY, BTN_CONF],
        [BTN_RESTAURANT, BTN_PROMOS],
        [BTN_PETS, BTN_GROUPS],
        [BTN_LEAD, BTN_REVIEW],
        [BTN_CONTACTS],
    ]
    if storage.is_admin(user_id):
        rows[-1].append(BTN_ADMIN)
    return ReplyKeyboardMarkup(
        rows,
        resize_keyboard=True,
        input_field_placeholder="Выберите раздел в меню 👇",
    )


# Сессии пользователей в памяти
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
            "cal_stage": "in",
            "promo_code": "",
            "input_mode": None,  # None | lead_dates | lead_contact | review_text | promo_input | adm_add_admin | adm_find_user
            "lead_type": "",
            "lead_room": "",
            "lead_dates": "",
            "review_rating": "",
        }
    return user_sessions[user_id]


def clear_input_mode(user_id: int) -> None:
    get_session(user_id)["input_mode"] = None


def get_active_promo(user_id: int) -> PromoRule | None:
    return resolve_promo(get_session(user_id).get("promo_code", ""))


def next_weekend_range(base: date) -> tuple[date, date]:
    days_until_fri = (4 - base.weekday()) % 7
    fri = base + timedelta(days=days_until_fri)
    return fri, fri + timedelta(days=2)


def validate_date_range(check_in: date, check_out: date) -> tuple[date, date]:
    t = today_msk()
    max_d = t + timedelta(days=365)
    if check_in < t:
        check_in = t
    if check_in > max_d:
        check_in = max_d
    if check_out <= check_in:
        check_out = check_in + timedelta(days=1)
    if (check_out - check_in).days > 60:
        check_out = check_in + timedelta(days=60)
    return check_in, check_out


# ---------- Контроль доступа, баны и анти-флуд ----------


async def check_access(update: Update, *, require_admin: bool = False) -> bool:
    """Единая точка проверки пользователя: трекинг, анти-флуд, бан, RBAC."""
    user = update.effective_user
    if not user:
        return False

    uid = user.id
    storage.touch_user(uid, user.full_name or "", user.username or "")

    if require_admin and not storage.is_admin(uid):
        if update.callback_query:
            await update.callback_query.answer("⛔ Доступ только для администраторов.", show_alert=True)
        elif update.effective_chat:
            await update.effective_chat.send_message("⛔ Эта функция доступна только администраторам отеля.")
        return False

    if not storage.is_admin(uid):
        is_banned, ban_desc = storage.get_ban_status(uid)
        if is_banned:
            msg = (
                f"⛔ <b>Доступ к боту ограничен ({html.escape(ban_desc)}).</b>\n\n"
                f"По вопросам бронирования обращайтесь на ресепшн: <b>{PHONE_RECEPTION}</b>"
            )
            if update.callback_query:
                await update.callback_query.answer(f"⛔ Доступ ограничен ({ban_desc})", show_alert=True)
            elif update.effective_chat:
                await update.effective_chat.send_message(msg, parse_mode=ParseMode.HTML)
            return False

        if not rate_limiter.allow(uid):
            if update.callback_query:
                await update.callback_query.answer("⏳ Слишком много запросов, подождите пару секунд.", show_alert=False)
            return False

    return True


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


# ---------- Безопасная отправка Email (SMTP) ----------


def _clean_header(val: str) -> str:
    """Защита от SMTP Header Injection (удаляем переводы строк)."""
    return re.sub(r"[\r\n]+", " ", val).strip()


def _send_lead_email_sync(subject: str, body: str, recipients: list[str]) -> None:
    msg = EmailMessage()
    msg["Subject"] = _clean_header(subject)
    msg["From"] = _clean_header(SMTP_USER)
    msg["To"] = ", ".join(_clean_header(r) for r in recipients)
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

    rows.append([InlineKeyboardButton(d, callback_data="noop") for d in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")])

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

    guest_row = [
        InlineKeyboardButton(f"{'✅ ' if g == adults else ''}👤 {g}", callback_data=f"setguests:{g}:cal")
        for g in (1, 2, 3, 4)
    ]
    rows.append(guest_row)
    rows.append([InlineKeyboardButton("⬅️ К быстрым датам", callback_data="avail:menu")])
    return InlineKeyboardMarkup(rows)


# ---------- Экран проверки свободных номеров (LIVE + Промокоды) ----------


def build_avail_menu_markup(adults: int, promo: PromoRule | None) -> InlineKeyboardMarkup:
    t = today_msk()
    fri, sun = next_weekend_range(t)
    guest_row = [
        InlineKeyboardButton(
            f"{'✅ ' if g == adults else ''}👤 {g}",
            callback_data=f"setguests:{g}:menu",
        )
        for g in (1, 2, 3, 4)
    ]
    promo_row = (
        [
            InlineKeyboardButton(f"🎟 Промокод: {promo.code} (−{promo.discount_pct}%)", callback_data="promo:menu"),
            InlineKeyboardButton("✕ Сбросить", callback_data="promo:clear:menu"),
        ]
        if promo
        else [InlineKeyboardButton("🎟 Ввести промокод на скидку", callback_data="promo:menu")]
    )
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
            promo_row,
            [InlineKeyboardButton("🌐 Открыть сайт бронирования", url=BOOKING_URL)],
        ]
    )


async def show_avail_menu(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    clear_input_mode(uid)
    s = get_session(uid)
    promo = get_active_promo(uid)
    promo_line = (
        f"🎟 Активный промокод: <b>{promo.code}</b> (−{promo.discount_pct}%, {promo.note})\n"
        if promo
        else "🎟 Промокод: <i>не применён (доступны <code>Семья</code> и <code>ИГРА</code>)</i>\n"
    )
    text = (
        "📅 <b>Проверка свободных номеров и актуальных цен</b>\n\n"
        "Данные подтягиваются <b>в реальном времени с сайта reddyhotel.ru</b> — "
        "вы сразу увидите, какие категории свободны, какие заняты, и точную стоимость проживания.\n\n"
        f"👥 Выбрано взрослых: <b>{s['adults']}</b>\n"
        f"{promo_line}"
        f"🕐 Заезд с <b>{CHECK_IN_TIME}</b>, выезд до <b>{CHECK_OUT_TIME}</b>\n\n"
        "Выберите количество гостей и даты ниже 👇"
    )
    await send_or_edit_text(update, text, build_avail_menu_markup(s["adults"], promo))


async def show_promo_menu(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)
    s["input_mode"] = "promo_input"
    promo = get_active_promo(uid)
    cur = f"\n✅ Сейчас активен: <b>{promo.code}</b> (−{promo.discount_pct}%)" if promo else ""
    kb = [
        [InlineKeyboardButton("👨‍👩‍👧 Применить «Семья» (−25%, от 2 ночей)", callback_data="promo:set:СЕМЬЯ")],
        [InlineKeyboardButton("🏒 Применить «ИГРА» (−25%, день матча «Торпедо»)", callback_data="promo:set:ИГРА")],
    ]
    if promo:
        kb.append([InlineKeyboardButton("✕ Сбросить промокод", callback_data="promo:clear:res")])
    kb.append([InlineKeyboardButton("⬅️ Назад к номерам", callback_data=f"search:{s['check_in'].isoformat()}:{s['check_out'].isoformat()}")])
    text = (
        f"🎟 <b>Промокод на скидку</b>{cur}\n\n"
        "Нажмите на готовый промокод ниже <b>или введите код текстом</b> — "
        "я сразу пересчитаю цены с учётом скидки!\n\n"
        "• <code>Семья</code> — <b>−25%</b> при бронировании от 2 ночей\n"
        "• <code>ИГРА</code> — <b>−25%</b> в дату домашнего матча ХК «Торпедо»"
    )
    await send_or_edit_text(update, text, InlineKeyboardMarkup(kb))


async def show_calendar(update: Update, stage: str, year: int | None = None, month: int | None = None) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)
    t = today_msk()

    if stage == "in":
        min_d = t
        ref = date(year, month, 1) if (year and month) else t
        header = f"🗓 <b>Шаг 1 из 2: выберите дату ЗАЕЗДА</b>\n👥 Гостей: <b>{s['adults']}</b>"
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
    clear_input_mode(uid)
    check_in, check_out = validate_date_range(check_in, check_out)
    adults = max(1, min(6, adults))

    s = get_session(uid)
    s["check_in"] = check_in
    s["check_out"] = check_out
    s["adults"] = adults
    promo = get_active_promo(uid)

    nights = max(1, (check_out - check_in).days)
    site_url = build_site_booking_url(
        check_in=check_in,
        check_out=check_out,
        adults=adults,
        promo=promo.code if promo else None,
    )
    storage.inc_stat("searches")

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
        "<i>Актуальные данные с сайта reddyhotel.ru</i>",
    ]

    if promo:
        if nights >= promo.min_nights:
            lines.append(
                f"🎟 <b>Применён промокод «{promo.code}» (−{promo.discount_pct}%)</b> — цены ниже пересчитаны со скидкой!\n"
            )
        else:
            lines.append(
                f"⚠️ Промокод <b>«{promo.code}» (−{promo.discount_pct}%)</b> действует от <b>{nights_word(promo.min_nights)}</b>! "
                "Выберите 2+ ночи, чтобы скидка применилась.\n"
            )
    else:
        lines.append("")

    if avail_rooms:
        lines.append(f"🟢 <b>Свободно категорий: {len(avail_rooms)}</b>")
        for r in avail_rooms:
            free_note = f"осталось {r.free_count}" if r.free_count <= 5 else f"свободно {r.free_count}"
            final_price, applied = apply_promo_price(r.min_price, promo, nights)
            if applied:
                saved = r.min_price - final_price
                price_str = f"<s>{fmt_price(r.min_price)}</s> → <b>{fmt_price(final_price)}</b> (выгода {fmt_price(saved)})"
            else:
                price_str = f"от <b>{fmt_price(r.min_price)}</b>"
            lines.append(
                f"• <b>{html.escape(r.name)}</b>\n"
                f"  💰 {price_str} за {nights_word(nights)} ({free_note})"
            )
    else:
        lines.append("😔 <b>На выбранные даты свободных номеров онлайн не найдено.</b>")
        lines.append(f"Попробуйте изменить даты или позвоните на ресепшн: <b>{PHONE_RECEPTION}</b>.")

    if busy_rooms:
        lines.append("\n🔴 <b>Заняты / нет мест на эти даты:</b>")
        for r in busy_rooms:
            lines.append(f"• <s>{html.escape(r.name)}</s> — занят")

    lines.append(f"\n📞 Ресепшн 24/7: <b>{PHONE_RECEPTION}</b>")

    buttons: list[list[InlineKeyboardButton]] = []
    for r in avail_rooms:
        short = ROOMS_BY_ID.get(r.room_id, {}).get("short_name") or r.name[:24]
        final_price, _ = apply_promo_price(r.min_price, promo, nights)
        buttons.append(
            [
                InlineKeyboardButton(
                    f"🟢 {short} — от {fmt_price(final_price)}",
                    callback_data=f"availroom:{r.room_id}:{check_in.isoformat()}:{check_out.isoformat()}:{adults}:0",
                )
            ]
        )

    guest_row = [
        InlineKeyboardButton(f"{'✅ ' if g == adults else ''}👤 {g}", callback_data=f"setguests:{g}:res")
        for g in (1, 2, 3, 4)
    ]
    buttons.append(guest_row)
    buttons.append(
        [
            InlineKeyboardButton(
                f"🎟 Промокод: {promo.code}" if promo else "🎟 Ввести промокод",
                callback_data="promo:menu",
            ),
            InlineKeyboardButton("🗓 Другие даты", callback_data="cal:open"),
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
    uid = update.effective_user.id if update.effective_user else 0
    promo = get_active_promo(uid)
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

    booking_url = build_site_booking_url(
        check_in=check_in,
        check_out=check_out,
        adults=adults,
        room_id=room_id,
        promo=promo.code if promo else None,
    )

    lines = [
        f"🛏 <b>{html.escape(match.name)}</b>",
        f"📅 <b>{fmt_date(check_in)} — {fmt_date(check_out)}</b> ({nights_word(nights)}, 👥 {adults})",
    ]
    if static_room:
        lines.append(f"📐 {static_room['area']} • 👥 {static_room['capacity']}")
        lines.append(f"🛌 {static_room['beds']}")
    if match.available:
        lines.append(f"🟢 <b>Свободно номеров: {match.free_count}</b>")
        if promo and nights >= promo.min_nights:
            lines.append(f"🎟 <b>Промокод «{promo.code}» (−{promo.discount_pct}%) применён!</b>\n")
        else:
            lines.append("")
        lines.append("<b>Актуальные тарифы:</b>")
        for t in match.tariffs[:4]:
            meal = f" ({t.meals})" if t.meals else ""
            fp, applied = apply_promo_price(t.price, promo, nights)
            if applied:
                p_txt = f"<s>{fmt_price(t.price)}</s> → <b>{fmt_price(fp)}</b>"
            else:
                p_txt = f"<b>{fmt_price(t.price)}</b>"
            lines.append(f"• {html.escape(t.name)}{html.escape(meal)} — {p_txt}")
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
            InlineKeyboardButton("🎟 Промокод", callback_data="promo:menu"),
            InlineKeyboardButton("📝 Оставить заявку", callback_data=f"lead:room:{room_id}"),
        ]
    )
    kb.append([InlineKeyboardButton("🌐 Забронировать на сайте", url=booking_url)])
    kb.append(
        [
            InlineKeyboardButton(
                "⬅️ Назад к списку на эти даты",
                callback_data=f"search:{check_in.isoformat()}:{check_out.isoformat()}",
            )
        ]
    )

    await send_or_edit_photo(update, photo_url, "\n".join(lines), InlineKeyboardMarkup(kb))


# ---------- Гид по номерам, конференц-залам и ресторану ----------


async def show_room_guide(update: Update, room_idx: int = 0, photo_idx: int = 0) -> None:
    room_idx = room_idx % len(ROOMS)
    room = ROOMS[room_idx]
    photos = room["photos"]
    photo_idx = photo_idx % len(photos)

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
        [InlineKeyboardButton("📅 Проверить даты и цены", callback_data="avail:menu")],
        [
            InlineKeyboardButton("🌐 На сайте", url=room["url"]),
            InlineKeyboardButton("📝 Оставить заявку", callback_data=f"lead:room:{room['room_id']}"),
        ],
    ]
    await send_or_edit_photo(update, photos[photo_idx], caption, InlineKeyboardMarkup(kb))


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


async def show_restaurant(update: Update, photo_idx: int = 0) -> None:
    photo_idx = photo_idx % len(RESTAURANT_PHOTOS)
    kb = [
        [
            InlineKeyboardButton("◀️ Фото", callback_data=f"rest:{(photo_idx - 1) % len(RESTAURANT_PHOTOS)}"),
            InlineKeyboardButton(f"📷 {photo_idx + 1}/{len(RESTAURANT_PHOTOS)}", callback_data="noop"),
            InlineKeyboardButton("Фото ▶️", callback_data=f"rest:{(photo_idx + 1) % len(RESTAURANT_PHOTOS)}"),
        ],
        [InlineKeyboardButton("🌐 Забронировать номер с завтраком", url=BOOKING_URL)],
    ]
    await send_or_edit_photo(update, RESTAURANT_PHOTOS[photo_idx], RESTAURANT_TEXT, InlineKeyboardMarkup(kb))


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
            [InlineKeyboardButton("🎟 Применить промокод и проверить цены", callback_data="promo:menu")],
            [
                InlineKeyboardButton("🌐 Бронировать на сайте", url=BOOKING_URL),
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


# ---------- Отзывы и предложения гостей (в отдельный чат админов) ----------


async def show_review_menu(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    clear_input_mode(uid)
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⭐⭐⭐⭐⭐ 5", callback_data="rev:rate:5"),
                InlineKeyboardButton("⭐⭐⭐⭐ 4", callback_data="rev:rate:4"),
                InlineKeyboardButton("⭐⭐⭐ 3", callback_data="rev:rate:3"),
            ],
            [
                InlineKeyboardButton("⭐⭐ 2", callback_data="rev:rate:2"),
                InlineKeyboardButton("⭐ 1", callback_data="rev:rate:1"),
                InlineKeyboardButton("💡 Предложение", callback_data="rev:rate:idea"),
            ],
        ]
    )
    text = (
        "⭐ <b>Отзывы и предложения — Отель «Рэдди»</b>\n\n"
        "Ваше мнение очень важно для нас! Все отзывы и идеи передаются "
        "<b>напрямую руководству отеля</b> в закрытый канал.\n\n"
        "Выберите оценку или формат обращения 👇"
    )
    await send_or_edit_text(update, text, kb)


async def ask_review_text(update: Update, rating_code: str) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)
    rating_map = {
        "5": "⭐⭐⭐⭐⭐ (5/5)",
        "4": "⭐⭐⭐⭐ (4/5)",
        "3": "⭐⭐⭐ (3/5)",
        "2": "⭐⭐ (2/5)",
        "1": "⭐ (1/5)",
        "idea": "💡 Предложение / замечание",
    }
    s["review_rating"] = rating_map.get(rating_code, "⭐ Отзыв")
    s["input_mode"] = "review_text"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="rev:cancel")]])
    await send_or_edit_text(
        update,
        f"Вы выбрали: <b>{s['review_rating']}</b>\n\n"
        "Напишите ваш отзыв или предложение одним сообщением (до 1000 символов) 👇",
        kb,
    )


async def finish_review(update: Update, context: ContextTypes.DEFAULT_TYPE, review_text: str) -> None:
    user = update.effective_user
    uid = user.id if user else 0
    s = get_session(uid)

    wait = rate_limiter.check_cooldown(uid, "review", 60.0)
    if wait > 0 and not storage.is_admin(uid):
        if update.effective_chat:
            await update.effective_chat.send_message(
                f"⏳ Вы недавно уже отправляли отзыв. Попробуйте снова через {wait} сек."
            )
        return

    clean_text = review_text.strip()[:MAX_TEXT_LEN]
    rating = s.get("review_rating") or "⭐ Отзыв"
    full_name = user.full_name if user else "Гость"
    username_str = f"@{user.username}" if (user and user.username) else "без username"

    storage.add_review(uid, full_name, username_str, rating, clean_text)
    clear_input_mode(uid)

    admin_msg = (
        f"💬 <b>Новый отзыв / предложение — «Рэдди»</b>\n\n"
        f"⭐ <b>Оценка:</b> {html.escape(rating)}\n"
        f"📝 <b>Текст:</b>\n{html.escape(clean_text)}\n\n"
        f"👤 <b>Гость:</b> {html.escape(full_name)} ({html.escape(username_str)}, ID <code>{uid}</code>)"
    )

    targets: list[int] = []
    if storage.reviews_chat_id:
        targets = [storage.reviews_chat_id]
    elif storage.leads_chat_id:
        targets = [storage.leads_chat_id]
    else:
        targets = sorted(storage.all_admins)

    for chat_id in targets:
        with suppress(Exception):
            await context.bot.send_message(chat_id=chat_id, text=admin_msg, parse_mode=ParseMode.HTML)

    if update.effective_chat:
        await update.effective_chat.send_message(
            "✅ <b>Спасибо за ваш отзыв!</b>\n"
            "Мы передали его напрямую руководству отеля «Рэдди». Будем рады видеть вас снова!",
            parse_mode=ParseMode.HTML,
        )


# ---------- Пошаговая форма заявки (Telegram + Email) ----------


async def show_lead_menu(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    clear_input_mode(uid)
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
    s["input_mode"] = "lead_dates"

    type_titles = {
        "room": "🛏 Бронирование номера",
        "conf": "🏢 Аренда конференц-зала",
        "group": "👥 Групповой заезд",
    }
    title = type_titles.get(lead_type, "Заявка")
    room_note = f"\nВыбрано: <b>{html.escape(prefill_room)}</b>" if prefill_room else ""
    promo = get_active_promo(uid)
    promo_note = f"\n🎟 Промокод: <b>{promo.code}</b> (−{promo.discount_pct}%)" if promo else ""

    kb_rows: list[list[InlineKeyboardButton]] = []
    if lead_type == "room" and s.get("check_in") and s.get("check_out"):
        preset = f"{fmt_date(s['check_in'])} – {fmt_date(s['check_out'])}, {s['adults']} взр."
        kb_rows.append([InlineKeyboardButton(f"✅ Использовать: {preset}", callback_data="lead:usedates")])
    kb_rows.append([InlineKeyboardButton("❌ Отмена", callback_data="lead:cancel")])

    text = (
        f"📝 <b>{title}</b>{room_note}{promo_note}\n\n"
        "<b>Шаг 1 из 2:</b> напишите желаемые <b>даты и количество гостей</b> "
        "(и, если нужно, пожелания: «с собакой», «нужна парковка», «с завтраком»)."
    )
    await send_or_edit_text(update, text, InlineKeyboardMarkup(kb_rows))


async def ask_lead_contact(update: Update) -> None:
    uid = update.effective_user.id if update.effective_user else 0
    get_session(uid)["input_mode"] = "lead_contact"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="lead:cancel")]])
    text = (
        "📝 <b>Шаг 2 из 2:</b> напишите ваше <b>имя и номер телефона</b> "
        "(например: <i>Иван, +7 900 123-45-67</i>)."
    )
    await send_or_edit_text(update, text, kb)


async def finish_lead(update: Update, context: ContextTypes.DEFAULT_TYPE, contact_text: str) -> None:
    user = update.effective_user
    uid = user.id if user else 0
    s = get_session(uid)

    wait = rate_limiter.check_cooldown(uid, "lead", 60.0)
    if wait > 0 and not storage.is_admin(uid):
        if update.effective_chat:
            await update.effective_chat.send_message(
                f"⏳ Вы только что отправили заявку. Следующую можно отправить через {wait} сек."
            )
        return

    lead_type = s.get("lead_type", "")
    type_titles = {
        "room": "🛏 Бронирование номера",
        "conf": "🏢 Конференц-зал",
        "group": "👥 Групповой заезд",
    }
    title = type_titles.get(lead_type, "Заявка")
    room_info = (s.get("lead_room") or "не указано")[:200]
    dates_info = (s.get("lead_dates") or "не указано")[:MAX_TEXT_LEN]
    clean_contact = contact_text.strip()[:300]
    promo = get_active_promo(uid)
    promo_str = f"{promo.code} (−{promo.discount_pct}%)" if promo else "не указан"

    username_str = f"@{user.username}" if (user and user.username) else "без username"
    full_name = user.full_name if user else "Гость"

    storage.inc_stat("leads")

    admin_msg = (
        f"🔔 <b>Новая заявка из Telegram-бота «Рэдди»</b>\n\n"
        f"📌 <b>Тип:</b> {title}\n"
        f"🏷 <b>Категория / зал:</b> {html.escape(room_info)}\n"
        f"📅 <b>Даты и пожелания:</b> {html.escape(dates_info)}\n"
        f"🎟 <b>Промокод:</b> {html.escape(promo_str)}\n"
        f"📞 <b>Контакт:</b> {html.escape(clean_contact)}\n"
        f"👤 <b>Telegram:</b> {html.escape(full_name)} ({html.escape(username_str)}, ID <code>{uid}</code>)"
    )

    lead_targets: list[int] = []
    if storage.leads_chat_id:
        lead_targets = [storage.leads_chat_id]
    elif storage.owner_id:
        lead_targets = [storage.owner_id]
    elif storage.all_admins:
        lead_targets = [sorted(storage.all_admins)[0]]

    for cid in lead_targets:
        try:
            await context.bot.send_message(chat_id=cid, text=admin_msg, parse_mode=ParseMode.HTML)
        except Exception as e:
            logger.error("Не удалось отправить заявку в chat_id=%s: %s", cid, e)

    email_subject = f"Заявка из Telegram-бота «Рэдди»: {title}"
    email_body = (
        f"Новая заявка из Telegram-бота отеля «Рэдди»\n"
        f"----------------------------------------\n"
        f"Тип заявки: {title}\n"
        f"Категория / зал: {room_info}\n"
        f"Даты и пожелания: {dates_info}\n"
        f"Промокод: {promo_str}\n"
        f"Контакт гостя: {clean_contact}\n"
        f"Telegram: {full_name} ({username_str}, ID {uid})\n"
    )
    await send_lead_email(lead_type, email_subject, email_body)

    clear_input_mode(uid)

    site_url = build_site_booking_url(
        check_in=s.get("check_in"),
        check_out=s.get("check_out"),
        adults=s.get("adults", 2),
        promo=promo.code if promo else None,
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


# ---------- Панель Администратора (ТОЛЬКО для админов) ----------


async def show_admin_panel(update: Update) -> None:
    if not await check_access(update, require_admin=True):
        return
    uid = update.effective_user.id if update.effective_user else 0
    clear_input_mode(uid)
    st = storage.summary_stats()
    leads_status = f"<code>{storage.leads_chat_id}</code>" if storage.leads_chat_id else "<i>не задан (/setleads)</i>"
    reviews_status = f"<code>{storage.reviews_chat_id}</code>" if storage.reviews_chat_id else "<i>не задан (/setreviews)</i>"
    smtp_status = "✅ подключена" if (SMTP_HOST and SMTP_USER and SMTP_PASSWORD) else "⚪ не настроена"

    text = (
        "🛡 <b>Панель администратора — Отель «Рэдди»</b>\n\n"
        "📊 <b>Статистика бота:</b>\n"
        f"• 👥 Всего пользователей: <b>{st['total_users']}</b>\n"
        f"• 🔥 Активных за 24 ч: <b>{st['active_24h']}</b>\n"
        f"• ⛔ В бане: <b>{st['banned']}</b>\n"
        f"• 👑 Администраторов: <b>{st['admins']}</b>\n"
        f"• 📅 Проверок дат: <b>{st['searches']}</b>\n"
        f"• 📝 Заявок получено: <b>{st['leads']}</b>\n"
        f"• ⭐ Отзывов получено: <b>{st['reviews']}</b>\n\n"
        f"📬 <b>Чат заявок:</b> {leads_status}\n"
        f"💬 <b>Чат отзывов:</b> {reviews_status}\n"
        f"✉️ <b>Почта SMTP:</b> {smtp_status}"
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("👥 Пользователи и баны", callback_data="adm:users:0"),
                InlineKeyboardButton("👑 Администраторы", callback_data="adm:admins"),
            ],
            [
                InlineKeyboardButton("⭐ Последние отзывы", callback_data="adm:reviews"),
                InlineKeyboardButton("🔍 Найти юзера по ID", callback_data="adm:finduser"),
            ],
            [InlineKeyboardButton("🔄 Обновить статистику", callback_data="adm:home")],
        ]
    )
    await send_or_edit_text(update, text, kb)


async def show_admin_users(update: Update, page: int = 0) -> None:
    if not await check_access(update, require_admin=True):
        return
    users = storage.list_users_sorted()
    total = len(users)
    pages = max(1, (total + USERS_PER_PAGE - 1) // USERS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    chunk = users[page * USERS_PER_PAGE : (page + 1) * USERS_PER_PAGE]

    lines = [f"👥 <b>Пользователи бота</b> (всего: {total}, стр. {page + 1}/{pages})\n"]
    kb: list[list[InlineKeyboardButton]] = []

    if not chunk:
        lines.append("<i>Пока нет пользователей.</i>")
    else:
        for u in chunk:
            uid = int(u["id"])
            is_banned, _ = storage.get_ban_status(uid)
            badge = "👑" if storage.is_admin(uid) else ("⛔" if is_banned else ("⚠️" if u.get("warnings") else "👤"))
            uname = f" @{u['username']}" if u.get("username") else ""
            lines.append(
                f"{badge} <b>{html.escape(str(u.get('name', uid)))}</b>{html.escape(uname)} "
                f"(<code>{uid}</code>) — {u.get('actions', 0)} действ."
            )
            kb.append(
                [
                    InlineKeyboardButton(
                        f"{badge} {str(u.get('name', uid))[:24]} ({uid})",
                        callback_data=f"adm:user:{uid}:{page}",
                    )
                ]
            )

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ Назад", callback_data=f"adm:users:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Вперёд ▶️", callback_data=f"adm:users:{page + 1}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton("⬅️ В админ-панель", callback_data="adm:home")])

    await send_or_edit_text(update, "\n".join(lines), InlineKeyboardMarkup(kb))


async def show_admin_user_card(update: Update, target_id: int, back_page: int = 0) -> None:
    if not await check_access(update, require_admin=True):
        return
    u = storage.get_user(target_id)
    is_banned, ban_desc = storage.get_ban_status(target_id)
    is_adm = storage.is_admin(target_id)

    name = u.get("name", f"ID {target_id}") if u else f"ID {target_id}"
    uname = f"@{u['username']}" if (u and u.get("username")) else "нет"
    first_seen = u.get("first_seen", "—") if u else "—"
    last_seen = u.get("last_seen", "—") if u else "—"
    actions = u.get("actions", 0) if u else 0
    warnings = u.get("warnings", 0) if u else 0

    status_txt = "👑 Администратор" if is_adm else (f"⛔ Забанен ({ban_desc})" if is_banned else "✅ Активен")

    text = (
        f"👤 <b>Карточка пользователя</b>\n\n"
        f"• <b>Имя:</b> {html.escape(str(name))}\n"
        f"• <b>Username:</b> {html.escape(uname)}\n"
        f"• <b>ID:</b> <code>{target_id}</code>\n"
        f"• <b>Статус:</b> {status_txt}\n"
        f"• <b>Предупреждений:</b> {warnings}\n"
        f"• <b>Действий в боте:</b> {actions}\n"
        f"• <b>Первый вход:</b> {first_seen}\n"
        f"• <b>Последняя активность:</b> {last_seen}"
    )

    kb: list[list[InlineKeyboardButton]] = []
    if not is_adm:
        kb.append([InlineKeyboardButton("⚠️ Выдать предупреждение", callback_data=f"adm:warn:{target_id}:{back_page}")])
        kb.append(
            [
                InlineKeyboardButton("⏳ Бан на 7 дней", callback_data=f"adm:ban7:{target_id}:{back_page}"),
                InlineKeyboardButton("⛔ Бан навсегда", callback_data=f"adm:baninf:{target_id}:{back_page}"),
            ]
        )
        if is_banned:
            kb.append([InlineKeyboardButton("✅ Снять бан", callback_data=f"adm:unban:{target_id}:{back_page}")])
        kb.append([InlineKeyboardButton("👑 Сделать админом", callback_data=f"adm:mkadm:{target_id}:{back_page}")])
    else:
        if not storage.is_owner(target_id):
            kb.append([InlineKeyboardButton("❌ Снять права админа", callback_data=f"adm:rmadm:{target_id}:{back_page}")])

    kb.append([InlineKeyboardButton("⬅️ К списку пользователей", callback_data=f"adm:users:{back_page}")])
    await send_or_edit_text(update, text, InlineKeyboardMarkup(kb))


async def show_admin_admins(update: Update) -> None:
    if not await check_access(update, require_admin=True):
        return
    admins = sorted(storage.all_admins)
    lines = ["👑 <b>Администраторы (руководители)</b>\n"]
    kb: list[list[InlineKeyboardButton]] = []

    for aid in admins:
        u = storage.get_user(aid)
        name = u.get("name", f"ID {aid}") if u else f"ID {aid}"
        tag = " (владелец)" if storage.is_owner(aid) else ""
        lines.append(f"• <b>{html.escape(str(name))}</b> — <code>{aid}</code>{tag}")
        if not storage.is_owner(aid) and aid in storage.dynamic_admins:
            kb.append([InlineKeyboardButton(f"❌ Снять права: {name} ({aid})", callback_data=f"adm:rmadm:{aid}:0")])

    lines.append(
        "\n💡 <i>Чтобы список админов сохранялся после редеплоя Render, "
        f"укажите в Render Environment:</i>\n<code>ADMIN_IDS={storage.format_admin_ids_env()}</code>"
    )
    kb.append([InlineKeyboardButton("➕ Добавить руководителя по ID", callback_data="adm:addadmin")])
    kb.append([InlineKeyboardButton("⬅️ В админ-панель", callback_data="adm:home")])
    await send_or_edit_text(update, "\n".join(lines), InlineKeyboardMarkup(kb))


async def show_admin_reviews(update: Update) -> None:
    if not await check_access(update, require_admin=True):
        return
    revs = list(reversed(storage.recent_reviews[-10:]))
    lines = ["⭐ <b>Последние отзывы и предложения гостей</b>\n"]
    if not revs:
        lines.append("<i>Отзывов пока нет.</i>")
    else:
        for r in revs:
            lines.append(
                f"• <b>{html.escape(str(r.get('rating', '')))}</b> ({r.get('at', '')})\n"
                f"  <i>{html.escape(str(r.get('text', ''))[:200])}</i>\n"
                f"  👤 {html.escape(str(r.get('name', '')))} (<code>{r.get('user_id')}</code>)\n"
            )
    lines.append(
        "<i>Чтобы отзывы автоматически летели в отдельный закрытый чат админов — "
        "добавьте бота в этот чат и напишите там <code>/setreviews</code> "
        "(или укажите REVIEWS_CHAT_ID на Render).</i>"
    )
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ В админ-панель", callback_data="adm:home")]])
    await send_or_edit_text(update, "\n".join(lines), kb)


# ---------- Команды ----------


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update):
        return
    uid = update.effective_user.id if update.effective_user else 0
    clear_input_mode(uid)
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
                InlineKeyboardButton("⭐ Оставить отзыв", callback_data="rev:menu"),
            ],
            [InlineKeyboardButton("🌐 Сайт бронирования", url=BOOKING_URL)],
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
        reply_markup=get_main_keyboard(uid),
    )


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_admin_panel(update)


async def cmd_myid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update):
        return
    chat = update.effective_chat
    user = update.effective_user
    if not chat:
        return
    await chat.send_message(
        f"🆔 <b>Chat ID:</b> <code>{chat.id}</code>\n"
        f"👤 <b>User ID:</b> <code>{user.id if user else 0}</code>\n\n"
        "<i>Укажите этот Chat ID в Render Environment:\n"
        "• <code>ADMIN_CHAT_ID</code> — для приёма заявок\n"
        "• <code>REVIEWS_CHAT_ID</code> — для чата отзывов\n"
        "• <code>ADMIN_IDS</code> — для выдачи прав админа</i>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_setleads(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, require_admin=True):
        return
    chat = update.effective_chat
    if not chat:
        return
    storage.leads_chat_id = chat.id
    storage.save()
    await chat.send_message(
        f"✅ <b>Этот чат назначен для приёма заявок!</b>\n"
        f"Чтобы настройка сохранилась после перезапуска Render, добавьте в Environment:\n"
        f"<code>ADMIN_CHAT_ID={chat.id}</code>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_setreviews(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await check_access(update, require_admin=True):
        return
    chat = update.effective_chat
    if not chat:
        return
    storage.reviews_chat_id = chat.id
    storage.save()
    await chat.send_message(
        f"✅ <b>Этот чат назначен для отзывов и предложений гостей!</b>\n"
        f"Чтобы настройка сохранилась после перезапуска Render, добавьте в Environment:\n"
        f"<code>REVIEWS_CHAT_ID={chat.id}</code>",
        parse_mode=ParseMode.HTML,
    )


# ---------- Обработка Callback-кнопок ----------


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
    data = query.data or ""
    if data == "noop":
        await query.answer()
        return

    is_admin_cb = data.startswith("adm:")
    if not await check_access(update, require_admin=is_admin_cb):
        return
    await query.answer()

    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)

    try:
        # ---- Проверка доступности и календарь ----
        if data == "avail:menu":
            await show_avail_menu(update)
            return

        if data == "cal:open":
            s["cal_stage"] = "in"
            await show_calendar(update, stage="in")
            return

        if data.startswith("calnav:"):
            _, stage, y_str, m_str = data.split(":")
            if stage not in ("in", "out"):
                return
            await show_calendar(update, stage=stage, year=int(y_str), month=int(m_str))
            return

        if data.startswith("calday:"):
            _, stage, iso = data.split(":")
            chosen = date.fromisoformat(iso)
            if stage == "in":
                chosen, d_out = validate_date_range(chosen, s["check_out"])
                s["check_in"] = chosen
                s["check_out"] = d_out
                s["cal_stage"] = "out"
                await show_calendar(update, stage="out", year=chosen.year, month=chosen.month)
            else:
                d_in, d_out = validate_date_range(s["check_in"], chosen)
                s["check_in"] = d_in
                s["check_out"] = d_out
                await show_live_availability(update, d_in, d_out, s["adults"])
            return

        if data.startswith("setguests:"):
            _, g_str, target = data.split(":")
            s["adults"] = max(1, min(6, int(g_str)))
            if target == "menu":
                await show_avail_menu(update)
            elif target == "cal":
                await show_calendar(update, stage=s.get("cal_stage", "in"))
            else:
                await show_live_availability(update, s["check_in"], s["check_out"], s["adults"])
            return

        if data.startswith("search:"):
            _, d_in_s, d_out_s = data.split(":")
            await show_live_availability(update, date.fromisoformat(d_in_s), date.fromisoformat(d_out_s), s["adults"])
            return

        if data.startswith("availroom:"):
            _, rid_s, d_in_s, d_out_s, ad_s, pidx_s = data.split(":")
            await show_avail_room_detail(
                update,
                room_id=int(rid_s),
                check_in=date.fromisoformat(d_in_s),
                check_out=date.fromisoformat(d_out_s),
                adults=max(1, min(6, int(ad_s))),
                photo_idx=int(pidx_s),
            )
            return

        # ---- Промокоды ----
        if data == "promo:menu":
            await show_promo_menu(update)
            return

        if data.startswith("promo:set:"):
            code = data.split(":", 2)[2]
            if resolve_promo(code):
                s["promo_code"] = code
                clear_input_mode(uid)
            await show_live_availability(update, s["check_in"], s["check_out"], s["adults"])
            return

        if data.startswith("promo:clear:"):
            target = data.split(":")[2]
            s["promo_code"] = ""
            clear_input_mode(uid)
            if target == "menu":
                await show_avail_menu(update)
            else:
                await show_live_availability(update, s["check_in"], s["check_out"], s["adults"])
            return

        # ---- Гид по номерам, залам, ресторану ----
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

        # ---- Отзывы ----
        if data == "rev:menu":
            await show_review_menu(update)
            return

        if data == "rev:cancel":
            clear_input_mode(uid)
            await send_or_edit_text(update, "Отправка отзыва отменена. Выберите раздел в меню 👇")
            return

        if data.startswith("rev:rate:"):
            await ask_review_text(update, data.split(":")[2])
            return

        # ---- Заявки ----
        if data == "lead:menu":
            await show_lead_menu(update)
            return

        if data == "lead:cancel":
            clear_input_mode(uid)
            await send_or_edit_text(update, "Заявка отменена. Выберите нужный раздел в меню 👇")
            return

        if data == "lead:usedates":
            s["lead_dates"] = f"{fmt_date(s['check_in'])} – {fmt_date(s['check_out'])}, {s['adults']} взр."
            await ask_lead_contact(update)
            return

        if data.startswith("lead:start:"):
            await start_lead_flow(update, data.split(":")[2])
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

        # ---- Админ-панель (строго RBAC) ----
        if data == "adm:home":
            await show_admin_panel(update)
            return

        if data.startswith("adm:users:"):
            await show_admin_users(update, int(data.split(":")[2]))
            return

        if data.startswith("adm:user:"):
            _, _, tid_s, page_s = data.split(":")
            await show_admin_user_card(update, int(tid_s), int(page_s))
            return

        if data == "adm:admins":
            await show_admin_admins(update)
            return

        if data == "adm:reviews":
            await show_admin_reviews(update)
            return

        if data == "adm:addadmin":
            s["input_mode"] = "adm_add_admin"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="adm:admins")]])
            await send_or_edit_text(
                update,
                "👑 <b>Добавление администратора (руководителя)</b>\n\n"
                "Отправьте числовой <b>Telegram ID</b> человека (он может узнать его командой <code>/myid</code> в этом боте):",
                kb,
            )
            return

        if data == "adm:finduser":
            s["input_mode"] = "adm_find_user"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Отмена", callback_data="adm:home")]])
            await send_or_edit_text(
                update,
                "🔍 <b>Поиск пользователя по ID</b>\n\nОтправьте числовой <b>Telegram ID</b> пользователя:",
                kb,
            )
            return

        if data.startswith("adm:warn:"):
            _, _, tid_s, page_s = data.split(":")
            tid = int(tid_s)
            ok, count = storage.warn_user(tid)
            if ok:
                with suppress(Exception):
                    await context.bot.send_message(
                        chat_id=tid,
                        text=(
                            f"⚠️ <b>Предупреждение от администрации отеля «Рэдди» (#{count})</b>\n\n"
                            "Пожалуйста, соблюдайте правила корректного общения в боте. "
                            "При повторных нарушениях доступ к боту может быть ограничен."
                        ),
                        parse_mode=ParseMode.HTML,
                    )
            await show_admin_user_card(update, tid, int(page_s))
            return

        if data.startswith("adm:ban7:"):
            _, _, tid_s, page_s = data.split(":")
            tid = int(tid_s)
            ok, desc = storage.ban_user(tid, "week")
            if ok:
                with suppress(Exception):
                    await context.bot.send_message(
                        chat_id=tid,
                        text=f"⏳ <b>Ваш доступ к боту ограничен: {desc}.</b>",
                        parse_mode=ParseMode.HTML,
                    )
            await show_admin_user_card(update, tid, int(page_s))
            return

        if data.startswith("adm:baninf:"):
            _, _, tid_s, page_s = data.split(":")
            tid = int(tid_s)
            ok, _ = storage.ban_user(tid, "forever")
            if ok:
                with suppress(Exception):
                    await context.bot.send_message(
                        chat_id=tid,
                        text="⛔ <b>Ваш доступ к боту заблокирован навсегда администрацией отеля.</b>",
                        parse_mode=ParseMode.HTML,
                    )
            await show_admin_user_card(update, tid, int(page_s))
            return

        if data.startswith("adm:unban:"):
            _, _, tid_s, page_s = data.split(":")
            tid = int(tid_s)
            if storage.unban_user(tid):
                with suppress(Exception):
                    await context.bot.send_message(
                        chat_id=tid,
                        text="✅ <b>Ваш доступ к боту отеля «Рэдди» восстановлен.</b>",
                        parse_mode=ParseMode.HTML,
                    )
            await show_admin_user_card(update, tid, int(page_s))
            return

        if data.startswith("adm:mkadm:"):
            _, _, tid_s, page_s = data.split(":")
            tid = int(tid_s)
            if storage.add_admin(tid):
                with suppress(Exception):
                    await context.bot.send_message(
                        chat_id=tid,
                        text="👑 <b>Вам выданы права администратора бота «Рэдди»!</b> Нажмите /start, чтобы открыть кнопку «🛡 Админ-панель».",
                        parse_mode=ParseMode.HTML,
                    )
            await show_admin_user_card(update, tid, int(page_s))
            return

        if data.startswith("adm:rmadm:"):
            _, _, tid_s, page_s = data.split(":")
            tid = int(tid_s)
            storage.remove_admin(tid)
            await show_admin_admins(update)
            return

    except (ValueError, IndexError):
        logger.warning("Некорректный callback_data от %s: %r", uid, data)


# ---------- Обработка текстовых сообщений ----------


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    if not await check_access(update):
        return

    text = update.message.text.strip()[:MAX_TEXT_LEN]
    uid = update.effective_user.id if update.effective_user else 0
    s = get_session(uid)

    # Кнопки главного меню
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
        BTN_REVIEW: show_review_menu,
        BTN_CONTACTS: show_contacts,
        BTN_ADMIN: show_admin_panel,
    }
    if text in menu_handlers:
        clear_input_mode(uid)
        await menu_handlers[text](update)
        return

    mode = s.get("input_mode")

    if mode == "promo_input":
        promo = resolve_promo(text)
        if promo:
            s["promo_code"] = promo.code
            clear_input_mode(uid)
            await show_live_availability(update, s["check_in"], s["check_out"], s["adults"])
        else:
            kb = InlineKeyboardMarkup(
                [
                    [InlineKeyboardButton("👨‍👩‍👧 Применить «Семья» (−25%)", callback_data="promo:set:СЕМЬЯ")],
                    [InlineKeyboardButton("🏒 Применить «ИГРА» (−25%)", callback_data="promo:set:ИГРА")],
                    [InlineKeyboardButton("⬅️ Назад к номерам", callback_data=f"search:{s['check_in'].isoformat()}:{s['check_out'].isoformat()}")],
                ]
            )
            await update.message.reply_text(
                f"❌ Промокод <code>{html.escape(text)}</code> не найден.\n\n"
                "Действующие промокоды отеля «Рэдди»: <code>Семья</code> и <code>ИГРА</code>.",
                parse_mode=ParseMode.HTML,
                reply_markup=kb,
            )
        return

    if mode == "lead_dates":
        s["lead_dates"] = text
        await ask_lead_contact(update)
        return

    if mode == "lead_contact":
        await finish_lead(update, context, text)
        return

    if mode == "review_text":
        await finish_review(update, context, text)
        return

    if mode == "adm_add_admin" and storage.is_admin(uid):
        clear_input_mode(uid)
        if not text.isdigit():
            await update.message.reply_text("❌ Введите числовой Telegram ID (только цифры).")
            return
        new_id = int(text)
        if storage.add_admin(new_id):
            await update.message.reply_text(
                f"✅ Пользователь <code>{new_id}</code> добавлен в администраторы!\n"
                f"Для сохранения после редеплоя: <code>ADMIN_IDS={storage.format_admin_ids_env()}</code>",
                parse_mode=ParseMode.HTML,
            )
            with suppress(Exception):
                await context.bot.send_message(
                    chat_id=new_id,
                    text="👑 <b>Вам выданы права администратора бота «Рэдди»!</b> Нажмите /start для доступа к «🛡 Админ-панель».",
                    parse_mode=ParseMode.HTML,
                )
        else:
            await update.message.reply_text("ℹ️ Этот пользователь уже является администратором (или некорректный ID).")
        return

    if mode == "adm_find_user" and storage.is_admin(uid):
        clear_input_mode(uid)
        if not text.isdigit():
            await update.message.reply_text("❌ Введите числовой Telegram ID (только цифры).")
            return
        await show_admin_user_card(update, int(text), 0)
        return

    # Обычный текст вне форм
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
        BotCommand("review", "Оставить отзыв"),
        BotCommand("contacts", "Контакты и карта"),
        BotCommand("myid", "Узнать свой Telegram ID"),
    ]
    with suppress(Exception):
        await app.bot.set_my_commands(commands)
    me = await app.bot.get_me()
    logger.info(
        "Бот %s (@%s) запущен (admins=%d, leads_chat=%s, reviews_chat=%s)",
        HOTEL_NAME,
        me.username,
        len(storage.all_admins),
        storage.leads_chat_id,
        storage.reviews_chat_id,
    )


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
            if not hmac.compare_digest(incoming, self.secret_token):
                self.set_status(403)
                self.write("Forbidden")
                return
            if len(self.request.body) > MAX_WEBHOOK_BYTES:
                self.set_status(413)
                self.write("Payload Too Large")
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
    app.add_handler(CommandHandler("review", lambda u, c: show_review_menu(u)))
    app.add_handler(CommandHandler("contacts", lambda u, c: show_contacts(u)))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("myid", cmd_myid))
    app.add_handler(CommandHandler("setleads", cmd_setleads))
    app.add_handler(CommandHandler("setreviews", cmd_setreviews))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    if WEBHOOK_URL:
        asyncio.run(run_webhook_with_health(app))
    else:
        logger.info("Запуск Reddy Hotel Bot в режиме Polling")
        app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
