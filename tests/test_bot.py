"""Автотесты бизнес-логики, промокодов, админки, банов и безопасности Reddy-Hotel-Bot."""

import os
import sys
import tempfile
import time
import types
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if "httpx" not in sys.modules:
    sys.modules["httpx"] = types.ModuleType("httpx")

from storage import BotStorage, RateLimiter, apply_promo_price, resolve_promo
from uhotels import build_site_booking_url


class TestPromoCodes(unittest.TestCase):
    def test_semya_promo_min_2_nights(self):
        promo = resolve_promo("  семья ")
        self.assertIsNotNone(promo)
        assert promo is not None
        self.assertEqual(promo.discount_pct, 25)

        # 1 ночь — скидка не применяется
        p1, applied1 = apply_promo_price(10000, promo, nights=1)
        self.assertFalse(applied1)
        self.assertEqual(p1, 10000)

        # 2 ночи — скидка 25% применяется
        p2, applied2 = apply_promo_price(10000, promo, nights=2)
        self.assertTrue(applied2)
        self.assertEqual(p2, 7500)

    def test_igra_promo_1_night(self):
        promo = resolve_promo("ИГРА")
        self.assertIsNotNone(promo)
        p, applied = apply_promo_price(8000, promo, nights=1)
        self.assertTrue(applied)
        self.assertEqual(p, 6000)

    def test_unknown_promo(self):
        self.assertIsNone(resolve_promo("FAKE123"))


class TestStorageRBACAndBans(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self.tmp.close()
        os.unlink(self.tmp.name)
        self.st = BotStorage(
            data_file=self.tmp.name,
            env_owner_id=100,
            env_admin_ids_raw="100,200",
            env_admin_chat_id=-100555,
            env_reviews_chat_id=-100777,
        )

    def tearDown(self):
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def test_rbac_and_dynamic_admins(self):
        self.assertTrue(self.st.is_admin(100))
        self.assertTrue(self.st.is_owner(100))
        self.assertTrue(self.st.is_admin(200))
        self.assertFalse(self.st.is_admin(999))

        # Добавление нового руководителя
        self.assertTrue(self.st.add_admin(300))
        self.assertTrue(self.st.is_admin(300))

        # Нельзя снять владельца
        ok, _ = self.st.remove_admin(100)
        self.assertFalse(ok)
        self.assertTrue(self.st.is_admin(100))

        # Можно снять динамического админа
        ok, _ = self.st.remove_admin(300)
        self.assertTrue(ok)
        self.assertFalse(self.st.is_admin(300))

    def test_warnings_and_bans(self):
        self.st.touch_user(555, "Токсик", "toxic")

        # Предупреждение
        ok, cnt = self.st.warn_user(555)
        self.assertTrue(ok)
        self.assertEqual(cnt, 1)

        # Бан на неделю
        ok, desc = self.st.ban_user(555, "week")
        self.assertTrue(ok)
        self.assertIn("7 дней", desc)
        banned, _ = self.st.get_ban_status(555)
        self.assertTrue(banned)

        # Истечение срока бана -> авторазбан
        self.st.users[555]["ban_until"] = int(time.time()) - 10
        banned_after, _ = self.st.get_ban_status(555)
        self.assertFalse(banned_after)

        # Бан навсегда
        ok, _ = self.st.ban_user(555, "forever")
        self.assertTrue(ok)
        banned_inf, desc_inf = self.st.get_ban_status(555)
        self.assertTrue(banned_inf)
        self.assertEqual(desc_inf, "навсегда")

        # Разбан
        self.assertTrue(self.st.unban_user(555))
        banned_un, _ = self.st.get_ban_status(555)
        self.assertFalse(banned_un)

        # Защита от бана админа
        ok_adm, _ = self.st.ban_user(100, "forever")
        self.assertFalse(ok_adm)
        self.assertFalse(self.st.get_ban_status(100)[0])

    def test_reviews_and_persistence(self):
        self.st.add_review(555, "Иван", "@ivan", "⭐⭐⭐⭐⭐ (5/5)", "Отличный отель!")
        st2 = BotStorage(data_file=self.tmp.name, env_owner_id=100)
        self.assertEqual(len(st2.recent_reviews), 1)
        self.assertEqual(st2.summary_stats()["reviews"], 1)


class TestRateLimiterAndUrls(unittest.TestCase):
    def test_rate_limiter(self):
        rl = RateLimiter(max_events=3, window_sec=5.0)
        self.assertTrue(rl.allow(1))
        self.assertTrue(rl.allow(1))
        self.assertTrue(rl.allow(1))
        self.assertFalse(rl.allow(1))
        self.assertTrue(rl.allow(2))

        self.assertEqual(rl.check_cooldown(1, "lead", 30.0), 0)
        self.assertGreater(rl.check_cooldown(1, "lead", 30.0), 0)

    def test_booking_url_with_promo(self):
        d1 = date(2026, 12, 26)
        d2 = d1 + timedelta(days=2)
        url = build_site_booking_url(d1, d2, adults=2, room_id=1937, promo="Семья")
        self.assertIn("dateIn=2026-12-26", url)
        self.assertIn("dateOut=2026-12-28", url)
        self.assertIn("room=1937", url)
        self.assertIn("promo=", url)


if __name__ == "__main__":
    unittest.main()
