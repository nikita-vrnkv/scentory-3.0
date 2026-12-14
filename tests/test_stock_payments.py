"""Payment decisions through signed HTTP, Telegram dispatcher and real SQLite.

Only Telegram and YooKassa HTTP transports are replaced; application rules run normally.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from aiogram.types import Update
from test_web import NOW, WebTestCase, signed_data
from test_yookassa import Response

from scentory.database.connection import connect, initialize_database
from scentory.database.payments import PaymentSuccess
from scentory.refunds import RefundService
from scentory.yookassa import YooKassaClient


class StockPaymentCase(WebTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = datetime.now(UTC)
        self.server_clock = patch("scentory.database.payments.utc_now", side_effect=lambda: self.now)
        self.server_clock.start()
        self.addCleanup(self.server_clock.stop)
        release_clock = patch("scentory.database.cancellations.utc_now", side_effect=lambda: self.now)
        release_clock.start()
        self.addCleanup(release_clock.stop)
        # An extra training product keeps the ten real catalog prices/costs intact.
        async with connect(self.path) as db:
            await db.execute("INSERT INTO products (id,seed_key,name,description,volume_ml,"
                             "price_kopecks,unit_cost_kopecks) VALUES "
                             "(11,'TRAINING-1200','Учебный аромат','Только проверка',10,120000,70000)")
            await db.execute("INSERT INTO inventory_balances (product_id) VALUES (11)")
            await db.commit()
        self.wire_refunds, self.posts = {}, []
        self.wire_status, self.wire_error = "pending", False
        self.wire_amount = 120000
        self.wire_changes = {}
        self.wire_payment_changes = {}
        self.wire_lose_post = False
        self.wire_started, self.wire_release = None, None
        case = self

        class PostResponse(Response):
            async def __aenter__(self):
                if case.wire_started:
                    case.wire_started.set()
                    await case.wire_release.wait()
                if case.wire_lose_post:
                    raise TimeoutError()
                return self

        class Transport:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def request(self, method, url, **kwargs):
                path = unquote(urlsplit(url).path).removeprefix("/v3/")
                if case.wire_error:
                    return Response({}, 503)
                if path.startswith("payments/"):
                    return Response({"id": path.split("/")[1], "test": True,
                                     "status": "succeeded", "refundable": True,
                                     "recipient": {"account_id": "100500"},
                                     "amount": {"value": f"{case.wire_amount // 100}.00",
                                                "currency": "RUB"}, **case.wire_payment_changes})
                if method == "POST":
                    key = kwargs["headers"]["Idempotence-Key"]
                    case.posts.append(key)
                    case.wire_refunds.setdefault(key, {"id": key, **kwargs["json"],
                                                       "status": case.wire_status})
                    return PostResponse({**case.wire_refunds[key], **case.wire_changes})
                if path == "refunds":
                    payment = kwargs["params"]["payment_id"]
                    return Response({"type": "list", "items": [r for r in
                                     case.wire_refunds.values() if r["payment_id"] == payment]})
                return Response({**case.wire_refunds[path.split("/")[1]], **case.wire_changes})

        self.transport = patch("scentory.yookassa.aiohttp.ClientSession", Transport)
        # Patch only during provider reconciliation, since HTTP clients share aiohttp.
        self.service = RefundService(self.repository, YooKassaClient("100500", "test_synthetic"),
                                     clock=lambda: self.now)

    async def stock(self, quantity=1):
        response = await self.client.post("/api/inventory/receipts", headers={
            "Authorization": "tma " + signed_data()}, json={"product_id": 11,
            "quantity": quantity, "idempotency_key": f"training-stock-{quantity:04}"})
        self.assertEqual(response.status, 201)

    async def reserve(self, user=101, quantity=1):
        await self.repository.register_user(user)
        for _ in range(quantity):
            await self.repository.add_to_cart(user, 11)
        headers = {"Authorization": "tma " + signed_data(user=user)}
        review = await (await self.client.post("/api/customer/checkout/prepare", headers=headers,
                        json={"recipient_name": "Учебный покупатель"})).json()
        response = await self.client.post("/api/customer/checkout", headers=headers, json={
            "checkout_key": review["checkout_key"], "intent": review["intent"]})
        self.assertEqual(response.status, 200)
        result = await response.json()
        payment = await self.repository.prepare_payment(user, result["order_id"])
        return {**result, "payment": payment, "user": user}

    def expiry(self, order):
        return datetime.fromisoformat(order["expires_at"].replace("Z", "+00:00"))

    async def pay(self, order, when=NOW):
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": 100,
            "message": {"message_id": 100, "date": when,
                "from": {"id": order["user"], "first_name": "Учебный", "is_bot": False},
                "chat": {"id": order["user"], "type": "private"}, "successful_payment": {
                    "invoice_payload": order["payment"]["payload"],
                    "total_amount": order["payment"]["expected_amount"],
                    "currency": "RUB", "telegram_payment_charge_id": f"tg-{order['order_id']}",
                    "provider_payment_charge_id": f"provider-{order['order_id']}"}}}))

    async def detail(self, order):
        response = await self.client.get(f"/api/customer/orders/{order['order_id']}",
            headers={"Authorization": "tma " + signed_data(user=order["user"])})
        self.assertEqual(response.status, 200)
        return await response.json()

    async def balance(self):
        data = await (await self.get("/api/inventory")).json()
        item = next(i for i in data["items"] if i["product_id"] == 11)
        return item["on_hand"], item["reserved"], item["available"]

    async def reconcile(self, order):
        with self.transport:
            await self.service.reconcile(order["order_id"])


class StockPaymentTests(StockPaymentCase):
    async def test_five_successes_consume_once_and_keep_sale_after_later_non_success(self):
        await self.stock()
        order = await self.reserve()
        self.now = self.expiry(order) - timedelta(microseconds=1)
        for _ in range(5):
            await self.pay(order)
        self.assertEqual(await self.balance(), (0, 0, 0))
        detail = await self.detail(order)
        self.assertEqual((detail["sale_state"], detail["payment_status"],
                          detail["reservation"]["state"]), ("accepted", "paid", "consumed"))
        self.assertTrue(detail["accepted_sale"])
        await self.repository.admin_set_status(202, order["order_id"], "В обработке", "Новый")
        await self.repository.admin_set_status(202, order["order_id"], "Выдан", "В обработке")
        self.assertEqual(await self.balance(), (0, 0, 0))
        # Telegram supplies successful_payment only; unrelated/canceled provider events
        # have no public write route and cannot downgrade its durable success.
        for status in ("pending", "canceled"):
            response = await self.client.post(f"/api/customer/orders/{order['order_id']}",
                headers={"Authorization": "tma " + signed_data(user=101)}, json={"state": status})
            self.assertEqual(response.status, 405)
        await initialize_database(self.path)
        summary = await self.repository.financial_summary(202, date(2026, 10, 1), date(2026, 10, 31))
        self.assertEqual((summary.receipts, summary.cost_of_sales), (120000, 70000))
        async with connect(self.path) as db:
            for table in ("financial_operations", "notification_jobs"):
                self.assertEqual((await (await db.execute(f"SELECT COUNT(*) FROM {table}")).fetchone())[0], 1)
        self.assertEqual((await self.detail(order))["sale_state"], "accepted")

    async def test_boundary_and_after_use_server_time_not_event_date(self):
        await self.stock(2)
        for offset, user in ((0, 101), (1, 303)):
            order = await self.reserve(user)
            self.now = self.expiry(order) + timedelta(seconds=offset)
            await self.pay(order, when=NOW - timedelta(days=10))
            detail = await self.detail(order)
            self.assertEqual(detail["sale_state"], "payment_conflict")
            self.assertFalse(detail["accepted_sale"])
            self.assertEqual(detail["reservation"]["state"], "released")
            self.assertEqual(detail["refund"]["kind"], "late_payment")
            self.assertIsNone(detail["refund"]["author_id"])
            self.assertIn("настройки API", detail["refund"]["message"])
            self.assertIn("Резерв закончился", (await self.send(f"order:{order['order_id']}",
                                                               user_id=user))[-1].text)
        self.assertEqual(await self.balance(), (2, 0, 2))

    async def test_release_a_sale_b_late_a_and_next_period_refund(self):
        await self.stock()
        a = await self.reserve()
        self.now = self.expiry(a)
        await self.repository.release_expired_reservation(a["order_id"])
        b = await self.reserve(303)
        self.now = self.expiry(b) - timedelta(seconds=1)
        await self.pay(b)
        await self.pay(a)
        before = await self.repository.financial_summary(202, date(2026, 10, 1), date(2026, 10, 31))
        self.assertEqual((before.receipts, before.refunds, before.cost_of_sales,
                          before.result), (240000, 0, 70000, 170000))
        await self.reconcile(a)
        self.assertEqual((await self.detail(a))["refund"]["state"], "pending")
        self.now = datetime(2026, 11, 1, tzinfo=UTC)
        for value in self.wire_refunds.values():
            value["status"] = "succeeded"
        for _ in range(5):
            await self.reconcile(a)
            await self.pay(a)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(await self.balance(), (0, 0, 0))
        after = await self.repository.financial_summary(202, date(2026, 10, 1), date(2026, 11, 30))
        november = await self.repository.financial_summary(202, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual((after.receipts, after.refunds, after.cash_flow, after.cost_of_sales,
                          after.restored_cost, after.result), (240000, 120000, 120000, 70000, 0, 50000))
        self.assertEqual((november.refunds, november.cost_of_sales, november.restored_cost,
                          november.result), (120000, 0, 0, -120000))
        self.assertEqual((await self.detail(a))["sale_state"], "payment_conflict")
        self.assertEqual((await self.detail(b))["sale_state"], "accepted")

    async def test_payment_reads_clock_after_obtaining_write_lock(self):
        await self.stock()
        order = await self.reserve()
        self.now = self.expiry(order) - timedelta(seconds=1)
        async with connect(self.path) as lock:
            await lock.execute("BEGIN IMMEDIATE")
            task = asyncio.create_task(self.pay(order))
            await asyncio.sleep(.05)
            self.assertFalse(task.done())
            self.now = self.expiry(order)
            await lock.commit()
        await task
        self.assertEqual((await self.detail(order))["sale_state"], "payment_conflict")

    async def test_refund_error_and_mismatch_do_not_change_stock_or_finances(self):
        await self.stock()
        order = await self.reserve()
        self.now = self.expiry(order)
        await self.pay(order)
        self.wire_error = True
        await self.reconcile(order)
        self.assertEqual((await self.detail(order))["refund"]["state"], "error")
        self.wire_error = False
        for changes in ({"payment_id": "foreign"}, {"amount": {"value": "1.00", "currency": "RUB"}},
                        {"amount": {"value": "1200.00", "currency": "USD"}}):
            self.now += timedelta(minutes=30)
            self.wire_changes = changes
            await self.reconcile(order)
            self.assertEqual((await self.detail(order))["refund"]["state"], "unknown")
        self.assertEqual(await self.balance(), (1, 0, 1))
        summary = await self.repository.financial_summary(202, date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual((summary.receipts, summary.refunds, summary.cost_of_sales,
                          summary.restored_cost), (120000, 0, 0, 0))

    async def test_legacy_pending_cannot_pay_but_genuine_success_is_refunded(self):
        await self.repository.register_user(101)
        async with connect(self.path) as db:
            await db.execute("INSERT INTO orders (id,user_id,recipient_name,total_kopecks,checkout_key) "
                             "VALUES (81,(SELECT id FROM users WHERE telegram_id=101),'Старый',120000,'legacy')")
            await db.execute("INSERT INTO order_items (order_id,product_id,product_name,volume_ml,"
                             "price_kopecks,unit_cost_kopecks,quantity) VALUES (81,11,'Старый',10,120000,70000,1)")
            await db.execute("INSERT INTO payments (id,payload,order_id,user_id,expected_amount,currency) "
                             "VALUES ('old','payment:old',81,(SELECT id FROM users WHERE telegram_id=101),120000,'RUB')")
            await db.commit()
        await initialize_database(self.path)
        await initialize_database(self.path)
        from scentory.database.payments import PaymentError
        with self.assertRaises(PaymentError):
            await self.repository.prepare_payment(101, 81)
        with self.assertRaises(PaymentError):
            await self.repository.check_precheckout('payment:old', 101, 120000, 'RUB')
        event = PaymentSuccess('payment:old', 101, 120000, 'RUB', 'tg-old', 'provider-old', NOW)
        await self.repository.record_payment_success(event)
        order = await self.detail({"order_id": 81, "user": 101})
        self.assertEqual(order["sale_state"], "payment_conflict")
        self.assertFalse(order["accepted_sale"])
        self.wire_status = "succeeded"
        await self.reconcile({"order_id": 81})
        self.assertEqual((await self.detail({"order_id": 81, "user": 101}))["refund"]["state"],
                         "succeeded")
        self.assertEqual(await self.balance(), (0, 0, 0))

    async def test_final_write_failure_rolls_back_sale_or_conflict_and_system_job(self):
        await self.stock(2)
        for late, user in ((False, 101), (True, 303)):
            order = await self.reserve(user)
            self.now = self.expiry(order) - timedelta(microseconds=0 if late else 1)
            before = await self.balance()
            async with connect(self.path) as db:
                await db.execute("CREATE TRIGGER payment_fault BEFORE INSERT ON notification_jobs "
                                 "BEGIN SELECT RAISE(ABORT,'training fault'); END")
                await db.commit()
            await self.pay(order)
            self.assertEqual(await self.balance(), before)
            detail = await self.detail(order)
            self.assertEqual((detail["sale_state"], detail["payment_status"],
                              detail["reservation"]["state"]),
                             ("awaiting_payment", "pending", "active"))
            self.assertIsNone(detail["refund"])
            async with connect(self.path) as db:
                self.assertEqual((await (await db.execute(
                    "SELECT COUNT(*) FROM financial_operations WHERE order_id=?",
                    (order['order_id'],))).fetchone())[0], 0)
                self.assertEqual((await (await db.execute(
                    "SELECT COUNT(*) FROM inventory_movements WHERE order_id=? AND type!='reserve'",
                    (order['order_id'],))).fetchone())[0], 0)
                await db.execute("DROP TRIGGER payment_fault")
                await db.commit()
            await self.pay(order)
            self.assertEqual((await self.detail(order))["sale_state"],
                             "payment_conflict" if late else "accepted")
