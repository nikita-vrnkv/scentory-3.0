import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support

from scentory.config import ConfigurationError, load_settings

# Синтетическое значение только для локальных тестов; запросы в Telegram запрещены mock.
TEST_TOKEN = support.TEST_TOKEN


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "settings.txt"
        self.environment = patch.dict(os.environ, {}, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_missing_token(self):
        with self.assertRaises(ConfigurationError):
            load_settings(self.path)

    def test_invalid_token_does_not_leak(self):
        os.environ["BOT_TOKEN"] = "synthetic-secret"
        with self.assertRaises(ConfigurationError) as caught:
            load_settings(self.path)
        self.assertNotIn("synthetic-secret", str(caught.exception))

    def test_load_file_and_environment_priority(self):
        self.path.write_text(f"BOT_TOKEN={TEST_TOKEN}\nADMIN_IDS=101, 202,101\n", encoding="utf-8")
        os.environ["ADMIN_IDS"] = "303"
        settings = load_settings(self.path)
        self.assertEqual(settings.admin_ids, frozenset({303}))
        self.assertEqual(settings.bot_token, TEST_TOKEN)
        self.assertNotIn(TEST_TOKEN, repr(settings))
        self.assertTrue(settings.database_path.is_absolute())

    def test_admin_ids_validation(self):
        os.environ["BOT_TOKEN"] = TEST_TOKEN
        for value in ("-1", "0", "name", "101,", "1.5", "101,202"):
            with self.subTest(value=value):
                os.environ["ADMIN_IDS"] = value
                with self.assertRaises(ConfigurationError):
                    load_settings(self.path)

    def test_no_managers_by_default(self):
        os.environ["BOT_TOKEN"] = TEST_TOKEN
        self.assertEqual(load_settings(self.path).admin_ids, frozenset())

    def test_server_reservation_duration(self):
        os.environ["BOT_TOKEN"] = TEST_TOKEN
        self.assertEqual(load_settings(self.path).reservation_seconds, 120)
        os.environ["RESERVATION_SECONDS"] = "45"
        self.assertEqual(load_settings(self.path).reservation_seconds, 45)
        for value in ("0", "-1", "1.5", "86401", "invalid"):
            with self.subTest(value=value), patch.dict(os.environ, {"RESERVATION_SECONDS": value}):
                with self.assertRaises(ConfigurationError):
                    load_settings(self.path)

    def test_server_reservation_check_interval(self):
        os.environ["BOT_TOKEN"] = TEST_TOKEN
        self.assertEqual(load_settings(self.path).reservation_check_seconds, 5)
        os.environ["RESERVATION_CHECK_SECONDS"] = "2"
        self.assertEqual(load_settings(self.path).reservation_check_seconds, 2)
        for value in ("0", "-1", "1.5", "3601", "invalid"):
            with self.subTest(value=value), patch.dict(os.environ, {"RESERVATION_CHECK_SECONDS": value}):
                with self.assertRaises(ConfigurationError):
                    load_settings(self.path)

    def test_http_settings_and_https_url(self):
        os.environ.update(
            BOT_TOKEN=TEST_TOKEN,
            MINI_APP_URL="https://example.org/",
            HTTP_PORT="8090",
            MINI_APP_AUTH_TTL="3600",
        )
        settings = load_settings(self.path)
        self.assertEqual((settings.http_port, settings.mini_app_auth_ttl), (8090, 3600))
        self.assertEqual(settings.mini_app_url, "https://example.org/")
        for key, value in (
            ("MINI_APP_URL", "http://example.org"),
            ("MINI_APP_URL", "https://user:secret@example.org"),
            ("MINI_APP_URL", "https://example.org/?secret=value"),
            ("HTTP_PORT", "invalid"),
            ("HTTP_PORT", "65536"),
            ("MINI_APP_AUTH_TTL", "3601"),
        ):
            with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                with self.assertRaises(ConfigurationError):
                    load_settings(self.path)


class RoutingTests(support.BotTestCase):
    async def send(self, text="/start", user_id=101, callback=None):
        return (await super().send(data=callback, user_id=user_id, text=text))[-1]

    async def test_start_customer(self):
        response = await self.send()
        self.assertIn("Scentory", response.text)
        self.assertEqual(
            [row[0].text for row in response.reply_markup.inline_keyboard],
            ["Каталог", "Корзина", "Мои заказы"],
        )

    async def test_start_manager(self):
        response = await self.send(user_id=202)
        self.assertEqual(response.reply_markup.inline_keyboard[-1][0].callback_data, "menu:admin")

    async def test_myid(self):
        self.assertEqual((await self.send("/myid")).text, "Ваш Telegram ID: 101")

    async def test_admin_command_denied(self):
        self.assertIn("только менеджеру", (await self.send("/admin")).text)

    async def test_forged_admin_callback_denied(self):
        response = await self.send(callback="menu:admin")
        self.assertIn("только менеджеру", response.text)
        self.assertTrue(response.show_alert)

    async def test_manager_callback(self):
        self.assertIn("Новые заказы", (await self.send(user_id=202, callback="menu:admin")).text)

    async def test_stale_buttons(self):
        self.assertIn("устарела", (await self.send(callback="old:button")).text)

    async def test_unrelated_text_uses_common_help(self):
        self.assertIn("/myid", (await self.send("Привет")).text)


if __name__ == "__main__":
    unittest.main()
