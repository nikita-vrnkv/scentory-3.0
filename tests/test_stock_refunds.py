"""Sale returns through signed HTTP/dispatcher, SQLite and YooKassa transport."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import test_stock_payments
from aiohttp.test_utils import TestClient, TestServer
from test_inventory_migration import historical_fixture
from test_web import NOW, signed_data

from scentory.database.admin import AdminError
from scentory.database.connection import connect, initialize_database
from scentory.database.repository import Repository
from scentory.refunds import RefundService
from scentory.web import create_web_app


class StockRefundTests(test_stock_payments.StockPaymentCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = NOW
        reservation_clock = patch("scentory.database.reservations.datetime", wraps=datetime)
        reservation_clock.start().now.side_effect = lambda tz: self.now.astimezone(tz)
        self.addCleanup(reservation_clock.stop)
        await self.client.close()
        self.client = TestClient(TestServer(create_web_app(
            self.settings, self.repository, self.service, run_refund_worker=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def refund(self, order, **data):
        return await self.client.post(f"/api/orders/{order['order_id']}/refund",
            headers={"Authorization": "tma " + signed_data()},
            json={"confirmed": True, **data})

    async def summary(self, start="2026-10-01", end="2026-10-31"):
        response = await self.get(f"/api/summary?start={start}&end={end}")
        self.assertEqual(response.status, 200)
        result = await response.json()
        return tuple(result[key] for key in ("receipts", "refunds", "cash_flow",
                                             "cost_of_sales", "restored_cost", "result"))

    async def movements(self, order):
        response = await self.get("/api/inventory")
        return [m for m in (await response.json())["movements"]
                if m["type"] == "refund" and m["order_id"] == order["order_id"]]

    async def sale(self, quantity=1):
        await self.stock(10)
        order = await self.reserve(quantity=quantity)
        self.wire_amount = order["payment"]["expected_amount"]
        self.now = self.expiry(order) - timedelta(seconds=1)
        await self.pay(order)
        return order

    async def test_three_unit_sale_return_restores_stock_once_and_preserves_snapshots(self):
        await self.stock(10)
        self.assertEqual(await self.balance(), (10, 0, 10))
        order = await self.reserve(quantity=3)
        self.assertEqual(await self.balance(), (10, 3, 7))
        self.wire_amount = 360000
        self.now = self.expiry(order) - timedelta(seconds=1)
        await self.pay(order)
        self.assertEqual(await self.balance(), (7, 0, 7))
        async with connect(self.path) as db:
            await db.execute("UPDATE products SET price_kopecks=990000,unit_cost_kopecks=1 WHERE id=11")
            await db.commit()
        self.wire_status = "succeeded"
        with self.transport:
            response = await self.refund(order)
            self.assertEqual(response.status, 200)
            result = await response.json()
            for _ in range(5):
                self.assertEqual((await self.refund(order)).status, 200)
        self.assertEqual(await self.balance(), (10, 0, 10))
        self.assertEqual(await self.summary(), (360000, 360000, 0, 210000, 210000, 0))
        detail = await self.detail(order)
        self.assertTrue(detail["refund"]["stock_restored"])
        self.assertEqual((detail["payment_status"], detail["sale_state"],
                          detail["reservation"]["state"]), ("refunded", "accepted", "consumed"))
        rows = await self.movements(order)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["delta_on_hand"], rows[0]["delta_reserved"],
                          rows[0]["payment_id"], rows[0]["refund_request_id"], rows[0]["author_id"]),
                         (3, 0, order["payment"]["id"], result["id"], 202))
        self.assertEqual(len(self.posts), 1)
        text = (await self.send(f"order:{order['order_id']}"))[-1].text
        self.assertIn("Возврат принятой продажи", text)
        self.assertIn("товар восстановлен", text)

    async def test_error_pending_unknown_and_canceled_have_no_effect_and_block_delivery(self):
        order = await self.sale()
        baseline = await self.summary()
        self.wire_error = True
        with self.transport:
            first = await (await self.refund(order)).json()
        self.assertEqual(first["state"], "error")
        self.wire_error = False
        self.wire_lose_post = True
        self.now += timedelta(seconds=30)
        with self.transport:
            unknown = await (await self.refund(order)).json()
        self.assertEqual(unknown["state"], "unknown")
        self.wire_lose_post = False
        for state in ("pending", "canceled"):
            self.now += timedelta(seconds=60)
            for value in self.wire_refunds.values():
                value["status"] = state
            with self.transport:
                result = await (await self.get(f"/api/orders/{order['order_id']}")).json()
            self.assertEqual(result["refund"]["state"], state)
            self.assertEqual(await self.balance(), (9, 0, 9))
            self.assertEqual(await self.summary(), baseline)
            self.assertEqual(await self.movements(order), [])
            with self.assertRaises(AdminError):
                await self.repository.admin_set_status(202, order["order_id"], "Выдан", "Новый")
        self.wire_status = "succeeded"
        with self.transport:
            retried = await (await self.refund(order, retry_of=first["id"])).json()
        self.assertEqual(retried["state"], "succeeded")
        self.assertNotEqual(retried["id"], first["id"])
        self.assertEqual(await self.balance(), (10, 0, 10))
        self.assertEqual(len(await self.movements(order)), 1)

    async def test_concurrent_services_and_restart_complete_one_sale_return(self):
        order = await self.sale()
        self.wire_status = "succeeded"
        self.wire_started, self.wire_release = asyncio.Event(), asyncio.Event()
        restarted = Repository(self.path, frozenset({202}))
        service = RefundService(restarted, self.service.provider, clock=lambda: self.now)
        other = TestClient(TestServer(create_web_app(
            self.settings, restarted, service, run_refund_worker=False)))
        await other.start_server()
        self.addAsyncCleanup(other.close)
        with self.transport:
            first = asyncio.create_task(self.refund(order))
            await asyncio.wait_for(self.wire_started.wait(), timeout=5)
            try:
                responses = await asyncio.gather(*(other.post(
                    f"/api/orders/{order['order_id']}/refund",
                    headers={"Authorization": "tma " + signed_data()},
                    json={"confirmed": True}) for _ in range(5)))
                self.assertTrue(all(response.status == 200 for response in responses))
                ids = [(await response.json())["id"] for response in responses]
                self.assertEqual(len(set(ids)), 1)
                self.assertEqual(await self.balance(), (9, 0, 9))
                self.assertEqual((await self.summary())[1], 0)
            finally:
                self.wire_release.set()
            self.assertEqual((await first).status, 200)
            await initialize_database(self.path)
            await service.reconcile_pending()
        self.assertEqual(await self.balance(), (10, 0, 10))
        self.assertEqual(await self.summary(), (120000, 120000, 0, 70000, 70000, 0))
        self.assertEqual(len(await self.movements(order)), 1)
        self.assertEqual(len(self.posts), 1)

    async def test_lost_success_then_reconstruction_adopts_it_without_second_post(self):
        order = await self.sale()
        self.wire_status, self.wire_lose_post = "succeeded", True
        with self.transport:
            result = await (await self.refund(order)).json()
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(await self.balance(), (9, 0, 9))
        self.assertEqual(await self.summary(), (120000, 0, 120000, 70000, 0, 50000))
        key = (await self.repository.refund_for_order(order["order_id"]))["idempotency_key"]
        await initialize_database(self.path)
        service = RefundService(Repository(self.path, frozenset({202})), self.service.provider,
                                clock=lambda: self.now + timedelta(seconds=30))
        with self.transport:
            await service.reconcile_pending()
        self.assertEqual(self.posts, [key])
        self.assertEqual(await self.balance(), (10, 0, 10))
        self.assertEqual(len(await self.movements(order)), 1)

    async def test_journal_failure_rolls_back_every_effect_then_recovers_together(self):
        order = await self.sale()
        baseline = await self.summary()
        self.wire_status = "succeeded"
        async with connect(self.path) as db:
            await db.execute("CREATE TRIGGER refund_fault BEFORE INSERT ON inventory_movements "
                             "WHEN NEW.type='refund' BEGIN SELECT RAISE(ABORT,'training fault'); END")
            await db.commit()
        with self.transport:
            response = await self.refund(order)
        self.assertEqual(response.status, 503)
        row = await self.repository.refund_for_order(order["order_id"])
        self.assertIsNone(row["succeeded_at"])
        self.assertEqual((await self.detail(order))["payment_status"], "refund_pending")
        self.assertEqual(await self.balance(), (9, 0, 9))
        self.assertEqual(await self.summary(), baseline)
        self.assertEqual(await self.movements(order), [])
        async with connect(self.path) as db:
            await db.execute("DROP TRIGGER refund_fault")
            await db.commit()
        self.now += timedelta(minutes=3)
        with self.transport:
            await self.service.reconcile_pending()
        self.assertEqual(await self.balance(), (10, 0, 10))
        self.assertEqual(await self.summary(), (120000, 120000, 0, 70000, 70000, 0))
        self.assertEqual(len(self.posts), 1)

    async def test_return_next_month_preserves_both_financial_components_and_other_reserve(self):
        order = await self.sale()
        other = await self.reserve(303, quantity=2)
        self.assertEqual(await self.balance(), (9, 2, 7))
        # Freeze the unrelated reservation beyond the report-period boundary.
        async with connect(self.path) as db:
            await db.execute("UPDATE reservations SET expires_at='2026-12-01T00:00:00Z' "
                             "WHERE order_id=?", (other["order_id"],))
            await db.execute("UPDATE products SET unit_cost_kopecks=1 WHERE id=11")
            await db.commit()
        self.now = datetime(2026, 11, 1, tzinfo=UTC)
        self.wire_status = "succeeded"
        with self.transport:
            self.assertEqual((await self.refund(order)).status, 200)
        self.assertEqual(await self.balance(), (10, 2, 8))
        self.assertEqual(await self.summary(), (120000, 0, 120000, 70000, 0, 50000))
        self.assertEqual(await self.summary("2026-11-01", "2026-11-30"),
                         (0, 120000, -120000, 0, 70000, -50000))
        operations = await (await self.get("/api/operations?start=2026-11-01&end=2026-11-30")).json()
        self.assertIn("принятой продажи", operations["items"][0]["description"])

    async def test_server_kind_amount_identity_and_shop_cannot_be_changed_by_customer(self):
        order = await self.sale()
        for body in ({"confirmed": True, "kind": "late_payment"},
                     {"confirmed": True, "amount": 1}, {"confirmed": False}):
            response = await self.client.post(f"/api/orders/{order['order_id']}/refund",
                headers={"Authorization": "tma " + signed_data()}, json=body)
            self.assertEqual(response.status, 409)
        response = await self.client.post(f"/api/orders/{order['order_id']}/refund",
            headers={"Authorization": "tma " + signed_data(user=101)}, json={"confirmed": True})
        self.assertEqual(response.status, 403)
        for change in ({"id": "foreign"}, {"recipient": {"account_id": "foreign"}},
                       {"amount": {"value": "1.00", "currency": "RUB"}}):
            self.wire_payment_changes = change
            with self.transport:
                result = await (await self.refund(order)).json()
            self.assertEqual(result["state"], "error")
            self.assertEqual(await self.balance(), (9, 0, 9))
            self.assertEqual((await self.summary())[1], 0)
        self.assertEqual(self.posts, [])

    async def test_historical_paid_can_return_later_but_old_refunded_never_replays_stock(self):
        historical_fixture(self.path)
        for _ in range(2):
            await initialize_database(self.path)
        data = await (await self.get("/api/inventory")).json()
        self.assertTrue(all(item["on_hand"] == item["reserved"] == 0 for item in data["items"]))
        self.assertEqual(data["movements"], [])
        self.wire_amount, self.wire_status = 1550000, "succeeded"
        with self.transport:
            old = await (await self.get("/api/orders/52")).json()
            self.assertEqual(old["refund"]["state"], "succeeded")
            self.assertFalse(old["refund"]["stock_restored"])
            old_text = (await self.send("order:52"))[-1].text
            self.assertIn("без нового складского движения", old_text)
            self.assertNotIn("товар восстановлен", old_text)
            history = await (await self.get("/api/operations?start=2026-03-01&end=2026-03-31")).json()
            historic_refund = next(item for item in history["items"] if item["type"] == "refund")
            self.assertIn("без нового складского движения", historic_refund["description"])
            result = await (await self.refund({"order_id": 51})).json()
        self.assertEqual(result["state"], "succeeded")
        for _ in range(2):
            await initialize_database(self.path)
        data = await (await self.get("/api/inventory")).json()
        item = next(item for item in data["items"] if item["product_id"] == 2)
        self.assertEqual((item["on_hand"], item["reserved"], item["available"]), (1, 0, 1))
        self.assertEqual(len(data["movements"]), 1)
        self.assertIsNone(data["movements"][0]["reservation_id"])
        self.assertEqual(await self.summary(), (0, 1550000, -1550000, 0, 999000, -551000))
        self.assertEqual(len(self.posts), 1)

    async def test_late_refund_never_restores_goods_or_cost(self):
        await self.stock()
        order = await self.reserve()
        self.now = self.expiry(order)
        await self.pay(order)
        self.wire_status = "succeeded"
        await self.reconcile(order)
        self.assertEqual(await self.balance(), (1, 0, 1))
        self.assertEqual(await self.summary(), (120000, 120000, 0, 0, 0, 0))
        self.assertEqual(await self.movements(order), [])
        self.assertEqual((await self.detail(order))["refund"]["kind"], "late_payment")
        self.assertFalse((await self.detail(order))["refund"]["stock_restored"])

