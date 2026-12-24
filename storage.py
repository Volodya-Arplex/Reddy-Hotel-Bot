"""
Хранилище пользователей, прав администраторов, банов, статистики, отзывов,
анти-флуд защиты и расчёта промокодов для Telegram-бота Отеля «Рэдди».
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("reddy-bot.storage")

MSK = timezone(timedelta(hours=3))
DATA_FILE = os.getenv("BOT_DATA_FILE", "bot_data.json").strip() or "bot_data.json"


# ---------- Промокоды отеля «Рэдди» ----------


@dataclass(frozen=True)
class PromoRule:
    code: str
    discount_pct: int
    min_nights: int
    title: str
    note: str


PROMO_CODES: dict[str, PromoRule] = {
    "СЕМЬЯ": PromoRule(
        code="Семья",
        discount_pct=25,
        min_nights=2,
        title="«Всей семьёй в Нижний» (−25%)",
        note="Действует от 2 ночей; дети до 12 лет бесплатно с 2 взрослыми",
    ),
    "ИГРА": PromoRule(
        code="ИГРА",
        discount_pct=25,
        min_nights=1,
        title="Хоккейные матчи ХК «Торпедо» (−25%)",
        note="Действует в даты домашних матчей ХК «Торпедо»",
    ),
}


def resolve_promo(raw_code: str) -> PromoRule | None:
    cleaned = re.sub(r"\s+", "", (raw_code or "")).upper()
    return PROMO_CODES.get(cleaned)


def apply_promo_price(base_price: int, promo: PromoRule | None, nights: int) -> tuple[int, bool]:
    """
    Возвращает (итоговая_цена, применена_ли_скидка).
    Если промокод требует больше ночей — возвращает исходную цену и False.
    """
    if not promo or base_price <= 0:
        return base_price, False
    if nights < promo.min_nights:
        return base_price, False
    discounted = int(round(base_price * (100 - promo.discount_pct) / 100.0))
    return max(1, discounted), True


# ---------- Анти-флуд / Rate Limiter ----------


class RateLimiter:
    def __init__(self, max_events: int = 8, window_sec: float = 5.0):
        self.max_events = max_events
        self.window_sec = window_sec
        self._hits: dict[int, list[float]] = {}
        self._cooldowns: dict[tuple[int, str], float] = {}

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        cutoff = now - self.window_sec
        hits = [t for t in self._hits.get(user_id, []) if t > cutoff]
        if len(hits) >= self.max_events:
            self._hits[user_id] = hits
            return False
        hits.append(now)
        self._hits[user_id] = hits
        return True

    def check_cooldown(self, user_id: int, action: str, seconds: float) -> int:
        """Возвращает 0, если действие разрешено, иначе оставшиеся секунды."""
        now = time.monotonic()
        key = (user_id, action)
        until = self._cooldowns.get(key, 0.0)
        if now < until:
            return max(1, int(until - now))
        self._cooldowns[key] = now + seconds
        return 0


# ---------- Хранилище пользователей, админов, банов и статистики ----------


def _parse_int_list(raw: str) -> list[int]:
    ids: list[int] = []
    for part in re.split(r"[,;\s]+", (raw or "").strip()):
        part = part.strip()
        if part and part.lstrip("-").isdigit():
            val = int(part)
            if val not in ids:
                ids.append(val)
    return ids


class BotStorage:
    def __init__(
        self,
        data_file: str = DATA_FILE,
        env_owner_id: int = 0,
        env_admin_ids_raw: str = "",
        env_admin_chat_id: int = 0,
        env_reviews_chat_id: int = 0,
    ):
        self.data_file = data_file
        self.env_admins: set[int] = set(_parse_int_list(env_admin_ids_raw))
        if env_owner_id > 0:
            self.env_admins.add(env_owner_id)
        if env_admin_chat_id > 0:
            # Личный ID админа автоматически даёт права админа (группы с минусом — нет)
            self.env_admins.add(env_admin_chat_id)

        self.owner_id: int = env_owner_id or (env_admin_chat_id if env_admin_chat_id > 0 else 0)
        if not self.owner_id and self.env_admins:
            self.owner_id = sorted(self.env_admins)[0]

        self.dynamic_admins: set[int] = set()
        self.leads_chat_id: int = env_admin_chat_id
        self.reviews_chat_id: int = env_reviews_chat_id
        self.users: dict[int, dict[str, Any]] = {}
        self.stats: dict[str, int] = {"leads": 0, "reviews": 0, "searches": 0}
        self.recent_reviews: list[dict[str, Any]] = []

        self.load()

    def load(self) -> None:
        if not os.path.exists(self.data_file):
            return
        try:
            with open(self.data_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            for uid in raw.get("dynamic_admins") or []:
                if isinstance(uid, int) and uid > 0:
                    self.dynamic_admins.add(uid)
            if not self.leads_chat_id and isinstance(raw.get("leads_chat_id"), int):
                self.leads_chat_id = raw["leads_chat_id"]
            if not self.reviews_chat_id and isinstance(raw.get("reviews_chat_id"), int):
                self.reviews_chat_id = raw["reviews_chat_id"]
            for k, v in (raw.get("users") or {}).items():
                if str(k).isdigit() and isinstance(v, dict):
                    self.users[int(k)] = v
            if isinstance(raw.get("stats"), dict):
                for key in ("leads", "reviews", "searches"):
                    if isinstance(raw["stats"].get(key), int):
                        self.stats[key] = raw["stats"][key]
            if isinstance(raw.get("recent_reviews"), list):
                self.recent_reviews = raw["recent_reviews"][-30:]
        except Exception as e:
            logger.warning("Не удалось загрузить %s: %s", self.data_file, e)

    def save(self) -> None:
        payload = {
            "dynamic_admins": sorted(self.dynamic_admins),
            "leads_chat_id": self.leads_chat_id,
            "reviews_chat_id": self.reviews_chat_id,
            "users": {str(k): v for k, v in self.users.items()},
            "stats": self.stats,
            "recent_reviews": self.recent_reviews[-30:],
        }
        tmp = f"{self.data_file}.tmp"
        with suppress(Exception):
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.data_file)

    # ---------- Админы (RBAC) ----------

    @property
    def all_admins(self) -> set[int]:
        return self.env_admins | self.dynamic_admins

    def is_admin(self, user_id: int | None) -> bool:
        return bool(user_id and user_id in self.all_admins)

    def is_owner(self, user_id: int | None) -> bool:
        return bool(user_id and self.owner_id and user_id == self.owner_id)

    def add_admin(self, user_id: int) -> bool:
        if user_id <= 0 or user_id in self.all_admins:
            return False
        self.dynamic_admins.add(user_id)
        self.save()
        return True

    def remove_admin(self, user_id: int) -> tuple[bool, str]:
        if user_id == self.owner_id:
            return False, "Нельзя снять права с главного владельца."
        if user_id in self.env_admins and user_id not in self.dynamic_admins:
            return False, "Этот админ задан через Render Environment (ADMIN_IDS) — уберите его там."
        if user_id in self.dynamic_admins:
            self.dynamic_admins.discard(user_id)
            self.save()
            return True, "Права администратора сняты."
        return False, "Пользователь не является администратором."

    def format_admin_ids_env(self) -> str:
        return ",".join(str(i) for i in sorted(self.all_admins))

    # ---------- Учёт пользователей ----------

    def touch_user(self, user_id: int, full_name: str, username: str) -> dict[str, Any]:
        now_ts = int(time.time())
        now_str = datetime.now(MSK).strftime("%d.%m.%Y %H:%M")
        u = self.users.get(user_id)
        if not u:
            u = {
                "id": user_id,
                "name": full_name or f"ID {user_id}",
                "username": username or "",
                "first_seen": now_str,
                "last_seen": now_str,
                "last_seen_ts": now_ts,
                "actions": 1,
                "warnings": 0,
                "ban_mode": None,  # None | "week" | "forever"
                "ban_until": 0,
            }
            self.users[user_id] = u
        else:
            u["name"] = full_name or u.get("name") or f"ID {user_id}"
            u["username"] = username or ""
            u["last_seen"] = now_str
            u["last_seen_ts"] = now_ts
            u["actions"] = int(u.get("actions") or 0) + 1
        self.save()
        return u

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        return self.users.get(user_id)

    def list_users_sorted(self) -> list[dict[str, Any]]:
        return sorted(
            self.users.values(),
            key=lambda u: int(u.get("last_seen_ts") or 0),
            reverse=True,
        )

    # ---------- Баны и предупреждения ----------

    def get_ban_status(self, user_id: int) -> tuple[bool, str]:
        """Возвращает (забанен_ли, человекочитаемое_описание)."""
        if self.is_admin(user_id):
            return False, ""
        u = self.users.get(user_id)
        if not u:
            return False, ""
        mode = u.get("ban_mode")
        if mode == "forever":
            return True, "навсегда"
        if mode == "week":
            until = int(u.get("ban_until") or 0)
            if time.time() < until:
                dt = datetime.fromtimestamp(until, tz=MSK).strftime("%d.%m.%Y %H:%M МСК")
                return True, f"до {dt}"
            # Срок истёк — автоматически разбаниваем
            u["ban_mode"] = None
            u["ban_until"] = 0
            self.save()
        return False, ""

    def warn_user(self, user_id: int) -> tuple[bool, int]:
        if self.is_admin(user_id):
            return False, 0
        u = self.users.setdefault(
            user_id,
            {
                "id": user_id,
                "name": f"ID {user_id}",
                "username": "",
                "first_seen": datetime.now(MSK).strftime("%d.%m.%Y %H:%M"),
                "last_seen": "—",
                "last_seen_ts": 0,
                "actions": 0,
                "warnings": 0,
                "ban_mode": None,
                "ban_until": 0,
            },
        )
        u["warnings"] = int(u.get("warnings") or 0) + 1
        self.save()
        return True, u["warnings"]

    def ban_user(self, user_id: int, mode: str) -> tuple[bool, str]:
        if self.is_admin(user_id):
            return False, "Нельзя забанить администратора."
        u = self.users.setdefault(
            user_id,
            {
                "id": user_id,
                "name": f"ID {user_id}",
                "username": "",
                "first_seen": datetime.now(MSK).strftime("%d.%m.%Y %H:%M"),
                "last_seen": "—",
                "last_seen_ts": 0,
                "actions": 0,
                "warnings": 0,
                "ban_mode": None,
                "ban_until": 0,
            },
        )
        if mode == "week":
            until = int(time.time()) + 7 * 24 * 3600
            u["ban_mode"] = "week"
            u["ban_until"] = until
            self.save()
            dt = datetime.fromtimestamp(until, tz=MSK).strftime("%d.%m.%Y %H:%M МСК")
            return True, f"Бан на 7 дней (до {dt})"
        if mode == "forever":
            u["ban_mode"] = "forever"
            u["ban_until"] = 0
            self.save()
            return True, "Бан навсегда"
        return False, "Неизвестный тип бана."

    def unban_user(self, user_id: int) -> bool:
        u = self.users.get(user_id)
        if not u:
            return False
        u["ban_mode"] = None
        u["ban_until"] = 0
        self.save()
        return True

    # ---------- Статистика и отзывы ----------

    def inc_stat(self, key: str) -> None:
        self.stats[key] = int(self.stats.get(key) or 0) + 1
        self.save()

    def add_review(self, user_id: int, user_name: str, username: str, rating: str, text: str) -> None:
        self.recent_reviews.append(
            {
                "at": datetime.now(MSK).strftime("%d.%m.%Y %H:%M"),
                "user_id": user_id,
                "name": user_name,
                "username": username,
                "rating": rating,
                "text": text[:500],
            }
        )
        self.recent_reviews = self.recent_reviews[-30:]
        self.stats["reviews"] = int(self.stats.get("reviews") or 0) + 1
        self.save()

    def summary_stats(self) -> dict[str, int]:
        now_ts = int(time.time())
        active_24h = 0
        banned_count = 0
        for uid, u in self.users.items():
            if now_ts - int(u.get("last_seen_ts") or 0) <= 24 * 3600:
                active_24h += 1
            is_banned, _ = self.get_ban_status(uid)
            if is_banned:
                banned_count += 1
        return {
            "total_users": len(self.users),
            "active_24h": active_24h,
            "banned": banned_count,
            "admins": len(self.all_admins),
            "leads": int(self.stats.get("leads") or 0),
            "reviews": int(self.stats.get("reviews") or 0),
            "searches": int(self.stats.get("searches") or 0),
        }
