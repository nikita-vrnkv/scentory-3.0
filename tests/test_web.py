"""Real HTTP boundary, isolated database and synthetic Telegram signatures only."""

import hashlib
import hmac
import json
from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import urlencode

import support
from aiogram.types import Update
from aiohttp.test_utils import TestClient, TestServer

from scentory.config import Settings
from scentory.formatting import format_summary
from scentory.web import create_web_app

NOW = datetime(2026, 10, 16, 12, tzinfo=UTC)


def signed_data(user=202, age=0, token=support.TEST_TOKEN, **changes):
    fields = {
        "auth_date": str(int(NOW.timestamp()) - age),
        "user": json.dumps({"id": user, "first_name": "Тест"}, ensure_ascii=False),
        "query_id": "synthetic-query",
        **changes,
    }
    secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
    check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    return urlencode(
        {**fields, "hash": hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()}
    )


class WebTestCase(support.BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.settings = Settings(support.TEST_TOKEN, frozenset({202}), self.path)
        self.client = TestClient(TestServer(create_web_app(self.settings, self.repository)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.clock = patch("scentory.web.utc_now", return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    async def get(self, path, data=None):
        headers = {"Authorization": "tma " + (signed_data() if data is None else data)}
        return await self.client.get(path, headers=headers)

    async def order(self, paid=False, when=NOW):
        await self.receive_stock(2, 1)
        await self.send()
        await self.repository.add_to_cart(101, 2)
        key = await self.repository.begin_checkout(101)
        await self.repository.prepare_checkout(101, "Тестовый покупатель")
        order_id = await self.repository.confirm_checkout(101, key)
        if paid:
            payment = await self.repository.prepare_payment(101, order_id)
            await self.dispatcher.feed_update(
                self.bot,
                Update.model_validate(
                    {
                        "update_id": order_id + 100,
                        "message": {
                            "message_id": order_id,
                            "date": when,
                            "from": {"id": 101, "first_name": "Тест", "is_bot": False},
                            "chat": {"id": 101, "type": "private"},
                            "successful_payment": {
                                "currency": "RUB",
                                "total_amount": 1550000,
                                "invoice_payload": payment["payload"],
                                "telegram_payment_charge_id": f"telegram-{order_id}",
                                "provider_payment_charge_id": f"provider-{order_id}",
                            },
                        },
                    }
                ),
            )
        return order_id


class WebTests(WebTestCase):
    async def test_authentication_on_every_endpoint_and_public_shell(self):
        shell = await self.client.get("/")
        self.assertEqual(shell.status, 200)
        self.assertIn("Сводка", await shell.text())
        for path in ("/api/summary", "/api/orders", "/api/orders/1", "/api/operations"):
            self.assertEqual((await self.client.get(path)).status, 401)
            self.assertEqual((await self.get(path, signed_data(user=101))).status, 403)
            self.assertEqual((await self.get(path, signed_data(age=3601))).status, 401)
            self.assertEqual((await self.get(path, signed_data(age=-31))).status, 401)
        self.assertEqual((await self.get("/api/summary", signed_data(age=3600))).status, 200)
        self.assertEqual((await self.get("/api/summary", signed_data(age=-30))).status, 200)

    async def test_invalid_signatures_fields_duplicates_and_query_credentials(self):
        invalid = [
            "",
            "hash=bad",
            signed_data(token="wrong-token"),
            signed_data().replace("202", "303"),
            signed_data(user="202"),
            signed_data(user=True),
            signed_data(user=0),
            signed_data(auth_date="NaN"),
            signed_data(user="broken"),
            signed_data(user=2**63),
            signed_data(auth_date=""),
            signed_data(user=None),
            signed_data().replace("hash=", "hash=00"),
        ]
        for name in ("hash", "auth_date", "user"):
            invalid.append(signed_data() + "&" + name + "=duplicate")
        for data in invalid:
            response = await self.get("/api/summary", data)
            self.assertEqual(response.status, 401, data)
            body = await response.text()
            self.assertNotIn(support.TEST_TOKEN, body)
            self.assertNotIn("synthetic-query", body)
        response = await self.client.get("/api/summary", params={"initData": signed_data()})
        self.assertEqual(response.status, 401)

    async def test_signed_malformed_user_and_missing_required_fields(self):
        def sign_fields(fields):
            check = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
            key = hmac.digest(b"WebAppData", support.TEST_TOKEN.encode(), "sha256")
            return urlencode({**fields, "hash": hmac.digest(key, check.encode(), "sha256").hex()})

        for fields in (
            {"auth_date": str(int(NOW.timestamp()))},
            {"user": '{"id":202}'},
            {"auth_date": str(int(NOW.timestamp())), "user": '{"id":202,"id":101}'},
            {"auth_date": str(int(NOW.timestamp())), "user": "not-json"},
            {"auth_date": str(int(NOW.timestamp())), "user": "[]"},
        ):
            self.assertEqual((await self.get("/api/orders", sign_fields(fields))).status, 401)

    async def test_unavailable_api_has_no_fake_data_and_no_secret_in_response(self):
        import sqlite3

        with patch.object(
            self.repository, "financial_summary", side_effect=sqlite3.OperationalError("sensitive")
        ):
            response = await self.get("/api/summary")
        self.assertEqual(response.status, 503)
        self.assertEqual(await response.json(), {"error": "unavailable"})
        for asset in ("style.css", "app.js"):
            self.assertEqual((await self.client.get("/static/" + asset)).status, 200)
        response = await self.client.get("/static/missing")
        self.assertEqual(response.status, 404)

    async def test_shared_paid_order_detail_and_summary_match_bot(self):
        order_id = await self.order(paid=True)
        response = await self.get(f"/api/orders/{order_id}")
        order = await response.json()
        self.assertEqual(order["payment_status"], "paid")
        self.assertEqual(order["items"][0]["unit_cost_kopecks"], 1030000)
        self.assertEqual(order["payment"]["provider_charge_id"], f"provider-{order_id}")
        self.assertNotIn("payload", order["payment"])
        summary = await (await self.get("/api/summary")).json()
        self.assertEqual(
            (summary["receipts"], summary["cash_flow"], summary["result"]),
            (1550000, 1550000, 520000),
        )
        self.assertEqual(
            (summary["refunds"], summary["expenses"], summary["restored_cost"]), (0, 0, 0)
        )
        with patch(
            "scentory.handlers.payments.current_month",
            return_value=(NOW.date().replace(day=1), NOW.date()),
        ):
            bot_text = (await self.send(text="/summary", user_id=202))[-1].text
        self.assertEqual(bot_text, summary["text"])
        self.assertEqual(
            summary["text"],
            format_summary(
                await self.repository.financial_summary(202, NOW.date().replace(day=1), NOW.date())
            ),
        )

    async def test_periods_moscow_boundaries_and_invalid_ranges(self):
        await self.order(paid=True, when=datetime(2026, 9, 30, 20, 59, 59, tzinfo=UTC))
        await self.order(paid=True, when=datetime(2026, 9, 30, 21, tzinfo=UTC))
        for period, receipts in (
            ("2026-09-30", 1550000),
            ("2026-10-01", 1550000),
            ("2026-10-02", 0),
        ):
            query = f"?start={period}&end={period}"
            summary = await (await self.get("/api/summary" + query)).json()
            self.assertEqual(summary["receipts"], receipts)
            operations = await (await self.get("/api/operations" + query)).json()
            self.assertEqual(len(operations["items"]), int(receipts > 0))
        for query in (
            "?start=x&end=y",
            "?start=2026-10-02&end=2026-10-01",
            "?start=2026-10-01",
            "?start=9999-12-31&end=9999-12-31",
            "?start=20261001&end=20261002",
        ):
            self.assertEqual((await self.get("/api/summary" + query)).status, 400)
            self.assertEqual((await self.get("/api/operations" + query)).status, 400)

    async def test_filters_cursor_pages_and_invalid_inputs(self):
        first = await self.order(paid=True)
        second = await self.order(paid=True)
        pending = await self.order()
        page = await (await self.get("/api/orders?limit=1")).json()
        self.assertEqual([o["id"] for o in page["items"]], [pending])
        await self.order()  # New rows must not shift the next page.
        page = await (await self.get("/api/orders?limit=1&cursor=" + page["next_cursor"])).json()
        self.assertEqual(page["items"][0]["id"], second)
        paid = await (await self.get("/api/orders?payment_status=paid")).json()
        self.assertEqual([o["id"] for o in paid["items"]], [second, first])
        page = await (await self.get("/api/operations?limit=1&type=receipt")).json()
        self.assertEqual(page["items"][0]["order_id"], second)
        page = await (
            await self.get("/api/operations?limit=1&cursor=" + page["next_cursor"])
        ).json()
        self.assertEqual(page["items"][0]["order_id"], first)
        self.assertIsNone(page["next_cursor"])
        for kind in ("expense", "refund"):
            self.assertEqual(
                (await (await self.get("/api/operations?type=" + kind)).json())["items"], []
            )
        for path in (
            "/api/orders?limit=0",
            "/api/orders?limit=51",
            "/api/orders?cursor=bad",
            "/api/orders?payment_status=bad",
            "/api/operations?type=bad",
            "/api/operations?cursor=bad",
            "/api/orders?limit=1&limit=2",
        ):
            self.assertEqual((await self.get(path)).status, 400)
        self.assertEqual((await self.get("/api/orders/99999")).status, 404)
        self.assertEqual((await self.get("/api/orders/-1")).status, 400)

    async def test_finance_application_layer_denies_non_manager(self):
        for call in (
            self.repository.finance_orders(101),
            self.repository.finance_order(101, 1),
            self.repository.finance_operations(101, NOW.date(), NOW.date()),
        ):
            with self.assertRaises(PermissionError):
                await call

    async def test_manager_mini_app_button_only_in_private_manager_menu(self):
        self.dispatcher.workflow_data["settings"] = Settings(
            support.TEST_TOKEN,
            frozenset({202}),
            self.path,
            mini_app_url="https://example.org/",
        )
        for user_id in (101, 202):
            calls = await self.send(user_id=user_id)
            buttons = [b for row in calls[-1].reply_markup.inline_keyboard for b in row]
            apps = [b.web_app.url for b in buttons if b.web_app]
            self.assertEqual(apps, ["https://example.org/"] if user_id == 202 else [])
