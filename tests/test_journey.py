"""One complete journey across dispatcher, signed HTTP and persistent temporary SQLite."""

from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch

import test_payments
import test_refunds
import test_web
from aiogram.methods import SendInvoice, SendMessage
from aiogram.types import Message
from aiohttp.test_utils import TestClient, TestServer

from scentory.__main__ import create_dispatcher
from scentory.database.connection import connect, initialize_database
from scentory.database.repository import Repository
from scentory.notifications import deliver_notifications
from scentory.refunds import RefundService
from scentory.web import create_web_app


class JourneyTests(test_web.WebTestCase):
    payment_event = test_payments.PaymentRoutingTests.payment_event

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.settings = replace(self.settings, yookassa_provider_token="123:TEST:synthetic",
                                mini_app_url="https://example.invalid/")
        self.provider = test_refunds.FakeYooKassa()
        self.provider.status = "pending"
        self.invoices, self.notifications = [], []
        self.fail_notification = False

        async def transport(bot, method, **kwargs):
            if isinstance(method, SendInvoice):
                self.invoices.append(method)
                return Message.model_validate({"message_id": 500, "date": 1,
                    "chat": {"id": method.chat_id, "type": "private"}})
            if isinstance(method, SendMessage) and method.chat_id == 202:
                if self.fail_notification:
                    raise OSError("synthetic network outage")
                self.notifications.append(method)
            return True

        self.bot.session.side_effect = transport
        await self.reopen()

    async def reopen(self):
        """Recreate actual application boundaries against the same temporary file."""
        await self.client.close()
        await initialize_database(self.path)
        self.repository = Repository(self.path, self.settings.admin_ids)
        self.dispatcher = create_dispatcher(self.settings, self.repository)
        self.service = RefundService(self.repository, self.provider, clock=lambda: test_web.NOW)
        self.client = TestClient(TestServer(create_web_app(
            self.settings, self.repository, self.service, run_refund_worker=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def checkout(self, product=2, name="Покупатель А"):
        await self.receive_stock(product, 1)
        await self.send()
        await self.send(f"cart:add:{product}")
        await self.send("cart:checkout")
        review = (await self.send(text=name))[-1]
        confirmation = review.reply_markup.inline_keyboard[0][0].callback_data
        await self.send(confirmation)
        await self.send(confirmation)
        return (await self.repository.list_orders(101))[0]["id"]

    async def mutate(self, path, data, *, method="post", auth=None):
        return await getattr(self.client, method)(path, json=data, headers={
            "Authorization": "tma " + (test_web.signed_data() if auth is None else auth)})

    def expense(self, **changes):
        return {"idempotency_key": "journey-expense-0001", "category": "packaging",
                "amount": "100", "date": "2026-10-16", "description": "Упаковка Dior",
                **changes}

    async def totals(self):
        return await (await self.get("/api/summary")).json()

    async def test_complete_journey_errors_repeats_and_restart(self):
        self.assertEqual((await self.totals())["receipts"], 0)
        order_id = await self.checkout()
        self.assertEqual(len(await self.repository.list_orders(101)), 1)
        await self.send(f"pay:{order_id}")
        invoice = self.invoices[-1]
        self.assertEqual(invoice.prices[0].amount, 1550000)
        await self.send(f"pay:{order_id}")
        self.assertEqual(len(self.invoices), 1)
        self.assertEqual((await self.totals())["cash_flow"], 0)
        detail = await (await self.get(f"/api/orders/{order_id}")).json()
        self.assertEqual(detail["payment_status"], "pending")

        # A second real buyer cannot read or pay A's order; API auth is independent.
        await self.send(user_id=303)
        self.assertIn("недоступен", (await self.send(f"order:{order_id}", user_id=303))[-1].text)
        self.assertIn("недоступен", (await self.send(f"pay:{order_id}", user_id=303))[-1].text)
        for auth, status in ((test_web.signed_data(user=303), 403),
                             (test_web.signed_data(age=3601), 401), ("hash=wrong", 401)):
            for path in ("/api/summary", "/api/orders", f"/api/orders/{order_id}", "/api/operations"):
                self.assertEqual((await self.get(path, auth)).status, status)
            self.assertEqual((await self.mutate("/api/expenses", self.expense(), auth=auth)).status,
                             status)
            self.assertEqual((await self.mutate(f"/api/orders/{order_id}/refund",
                             {"confirmed": True}, auth=auth)).status, status)
        for changes in ({"user_id": 303}, {"total_amount": 1}, {"currency": "USD"}):
            self.assertFalse((await self.payment_event(invoice, checkout=True, **changes))[-1].ok)
        self.assertTrue((await self.payment_event(invoice, checkout=True))[-1].ok)
        self.assertIn("не подтверждена", (await self.payment_event(invoice, total_amount=1))[-1].text)
        self.assertEqual((await self.totals())["receipts"], 0)

        await self.payment_event(invoice, when=test_web.NOW)
        await self.payment_event(invoice, when=test_web.NOW)
        self.assertEqual(((await self.totals())["cash_flow"], (await self.totals())["result"]),
                         (1550000, 520000))
        # Delivery failure leaves the confirmed receipt intact and survives reconstruction.
        # Queue availability is SQLite's wall clock, independent of the signed API clock.
        async with connect(self.path) as db:
            async with db.execute("SELECT next_attempt_at FROM notification_jobs") as cursor:
                notification_time = datetime.fromisoformat((await cursor.fetchone())[0])
        self.fail_notification = True
        await deliver_notifications(self.bot, self.repository, now=notification_time)
        async with connect(self.path) as db:
            async with db.execute("SELECT state, attempts FROM notification_jobs") as cursor:
                self.assertEqual(tuple(await cursor.fetchone()), ("pending", 1))
        await self.reopen()
        self.fail_notification = False
        await deliver_notifications(self.bot, self.repository, now=notification_time + timedelta(hours=1))
        await deliver_notifications(self.bot, self.repository, now=notification_time + timedelta(hours=2))
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("provider-1", self.notifications[0].text)
        menu = (await self.send(user_id=202))[-1]
        self.assertTrue(any(button.web_app for row in menu.reply_markup.inline_keyboard
                            for button in row))

        for amount in ("0", "-100"):
            self.assertEqual((await self.mutate("/api/expenses", self.expense(amount=amount))).status,
                             400)
        self.assertEqual((await self.totals())["expenses"], 0)
        for expected in (201, 200):
            self.assertEqual((await self.mutate("/api/expenses", self.expense())).status, expected)
        summary = await self.totals()
        self.assertEqual((summary["cash_flow"], summary["result"]), (1540000, 510000))
        with patch("scentory.handlers.payments.current_month", return_value=(
                test_web.NOW.date().replace(day=1), test_web.NOW.date())):
            self.assertEqual((await self.send(text="/summary", user_id=202))[-1].text, summary["text"])
        operations = await (await self.get("/api/operations")).json()
        self.assertCountEqual([r["type"] for r in operations["items"]], ["receipt", "expense"])

        # Real HTTP refund POST -> provider pending -> rebuilt app -> confirmed GET.
        refund_path = f"/api/orders/{order_id}/refund"
        first = await (await self.mutate(refund_path, {"confirmed": True})).json()
        repeat = await (await self.mutate(refund_path, {"confirmed": True})).json()
        self.assertEqual((first["id"], first["state"]), (repeat["id"], "pending"))
        self.assertEqual((await self.totals())["refunds"], 0)
        await self.reopen()
        self.provider.refunds[first["provider_refund_id"]]["status"] = "succeeded"
        self.service.clock = lambda: test_web.NOW + timedelta(seconds=30)
        for _ in range(2):
            detail = await (await self.get(f"/api/orders/{order_id}")).json()
            self.assertEqual(detail["payment_status"], "refunded")
        await self.payment_event(invoice, when=test_web.NOW)
        await self.reopen()
        final = await self.totals()
        self.assertEqual((final["cash_flow"], final["result"]), (-10000, -10000))
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual((await (await self.get("/api/expenses/id/1")).json())["revision"], 1)
        operations = await (await self.get("/api/operations")).json()
        self.assertCountEqual([r["type"] for r in operations["items"]],
                              ["receipt", "expense", "refund"])
        async with connect(self.path) as db:
            for table in ("orders", "payments", "refund_requests", "notification_jobs"):
                async with db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                    self.assertEqual((await cursor.fetchone())[0], 1, table)
