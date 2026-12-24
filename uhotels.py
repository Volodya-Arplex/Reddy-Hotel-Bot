"""
Клиент живой проверки занятости и актуальных цен отеля «Рэдди»
через официальный публичный модуль бронирования сайта reddyhotel.ru (uHotels / ArtDG).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlencode

import httpx

logger = logging.getLogger("reddy-bot.uhotels")

UHOTELS_API_BASE = "https://api.uhotels.app/api/widget/v1/booking"
REDDY_HOTEL_TOKEN = "292:466d868360c086a71fa9eff2db20a7a9"
REDDY_BOOKING_SITE_URL = "https://reddyhotel.ru/booking"

CACHE_TTL_SECONDS = 60
_cache: dict[tuple[str, str, int], tuple[float, list["RoomAvailability"]]] = {}


@dataclass
class TariffOption:
    tariff_id: str
    name: str
    price: int
    meals: str
    cancellation: str
    check_in_time: str
    check_out_time: str


@dataclass
class RoomAvailability:
    room_id: int
    code: str
    name: str
    area: str
    places: int
    available: bool
    free_count: int
    min_price: int
    tariffs: list[TariffOption]
    photos: list[str]
    booking_url: str


def build_site_booking_url(
    check_in: date | None = None,
    check_out: date | None = None,
    adults: int = 2,
    room_id: int | None = None,
    promo: str | None = None,
) -> str:
    """Формирует прямую ссылку на страницу бронирования reddyhotel.ru/booking."""
    params: dict[str, Any] = {}
    if check_in:
        params["dateIn"] = check_in.isoformat()
    if check_out:
        params["dateOut"] = check_out.isoformat()
    if adults:
        params["adults"] = adults
    if room_id:
        params["room"] = room_id
    if promo:
        params["promo"] = promo
    if not params:
        return REDDY_BOOKING_SITE_URL
    return f"{REDDY_BOOKING_SITE_URL}?{urlencode(params)}"


def _extract_photos(raw_room: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for pic in raw_room.get("pics") or []:
        if isinstance(pic, dict):
            url = pic.get("s") or pic.get("b") or ""
            if url.startswith(("https://", "http://")):
                urls.append(url)
    if not urls:
        pic = raw_room.get("pic") or ""
        if isinstance(pic, str) and pic.startswith(("https://", "http://")):
            urls.append(pic)
    return urls


def _parse_tariffs(raw_tariffs: Any) -> list[TariffOption]:
    if isinstance(raw_tariffs, dict):
        items = list(raw_tariffs.values())
    elif isinstance(raw_tariffs, list):
        items = raw_tariffs
    else:
        items = []

    parsed: list[TariffOption] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_price = item.get("price")
        try:
            price = int(round(float(raw_price)))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue

        time_io = item.get("timeInOut") if isinstance(item.get("timeInOut"), dict) else {}
        parsed.append(
            TariffOption(
                tariff_id=str(item.get("id", "")),
                name=str(item.get("name") or "Тариф отеля").strip(),
                price=price,
                meals=str(item.get("foodName") or "").strip(),
                cancellation=str(item.get("cancelName") or item.get("cancelDesc") or "").strip(),
                check_in_time=str(time_io.get("in") or "15:00"),
                check_out_time=str(time_io.get("out") or "12:00"),
            )
        )

    parsed.sort(key=lambda t: t.price)
    return parsed


async def fetch_availability(
    check_in: date,
    check_out: date,
    adults: int = 2,
    use_cache: bool = True,
) -> list[RoomAvailability]:
    """
    Запрашивает актуальную занятость и цены номеров с модуля бронирования reddyhotel.ru.
    Возвращает все категории (как свободные, так и занятые на выбранные даты).
    """
    key = (check_in.isoformat(), check_out.isoformat(), adults)
    now = time.monotonic()
    if use_cache and key in _cache:
        ts, cached = _cache[key]
        if now - ts < CACHE_TTL_SECONDS:
            return cached

    payload = {
        "hotel": REDDY_HOTEL_TOKEN,
        "lang": "ru",
        "currency": "RUB",
        "dateIn": check_in.isoformat(),
        "dateOut": check_out.isoformat(),
        "roomType": "",
        "bookingSource": "widget",
        "rooms[0][adults]": str(adults),
    }

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.post(f"{UHOTELS_API_BASE}/rooms", data=payload)
        resp.raise_for_status()
        data = resp.json()

    if not isinstance(data, list):
        raise ValueError("Некорректный ответ от модуля бронирования")

    results: list[RoomAvailability] = []
    for raw in data:
        if not isinstance(raw, dict):
            continue
        room_id = int(raw.get("id") or 0)
        code = str(raw.get("code") or "").upper().strip()
        name = str(raw.get("name") or "Номер").strip()
        area = str(raw.get("area") or "").strip()
        places = int(raw.get("places") or 2)
        free_count = int(raw.get("max") or 0)
        no_has = bool(raw.get("noHasVariants", False))
        tariffs = _parse_tariffs(raw.get("tariffs"))

        available = (not no_has) and free_count > 0 and len(tariffs) > 0
        min_price = tariffs[0].price if tariffs else int(raw.get("price") or 0)

        results.append(
            RoomAvailability(
                room_id=room_id,
                code=code,
                name=name,
                area=area,
                places=places,
                available=available,
                free_count=free_count if available else 0,
                min_price=min_price if available else 0,
                tariffs=tariffs,
                photos=_extract_photos(raw),
                booking_url=build_site_booking_url(
                    check_in=check_in,
                    check_out=check_out,
                    adults=adults,
                    room_id=room_id if room_id else None,
                ),
            )
        )

    _cache[key] = (now, results)
    return results
