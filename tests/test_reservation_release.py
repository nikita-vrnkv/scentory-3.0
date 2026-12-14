"""Cancellation and expiry at the signed HTTP/dispatcher and SQLite boundaries."""

import asyncio
import time
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from test_web import WebTestCase, signed_data

from scentory.database.connection import connect, initialize_database
from scentory.web import create_web_app


class ReservationReleaseTests(WebTestCase):
    async def cancel(self, order_id, user=101, body=None):
        return await self.client.post(f"/api/customer/orders/{order_id}/cancel",
            headers={"Authorization": "tma " + signed_data(user=user)},
            json={} if body is None else body)

    async def test_customer_double_cancel_releases_once_without_money(self):
        order_id = await self.order()
        for _ in range(2):
            response = await self.cancel(order_id)
            self.assertEqual(response.status, 200)
            value = await response.json()
            self.assertEqual(value["sale_state"], "cancelled")
            self.assertEqual(value["reservation"]["release_reason"], "customer_cancelled")
        await initialize_database(self.path)
        await initialize_database(self.path)
        async with connect(self.path) as db:
            balance = await (await db.execute(
                "SELECT on_hand,reserved FROM inventory_balances WHERE product_id=2")).fetchone()
            self.assertEqual(tuple(balance), (1, 0))
            moves = await (await db.execute(
                "SELECT delta_on_hand,delta_reserved,reason FROM inventory_movements "
                "WHERE order_id=? AND type='release'", (order_id,))).fetchall()
            self.assertEqual([tuple(row) for row in moves], [(0, -1, "customer_cancelled")])
        summary = await self.repository.financial_summary(202, date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual((summary.receipts, summary.refunds, summary.cost_of_sales), (0, 0, 0))

    async def test_foreign_cancel_and_deadline_override_are_rejected(self):
        order_id = await self.order()
        self.assertEqual((await self.cancel(order_id, user=303)).status, 404)
        for body in ({"expires_at": "2099-01-01T00:00:00Z"}, {"owner_id": 101}, {"state": "released"}):
            self.assertEqual((await self.cancel(order_id, body=body)).status, 400)
        self.assertEqual((await self.client.post(
            f"/api/customer/orders/{order_id}/cancel", json={})).status, 401)
        value = await self.repository.get_order(101, order_id)
        self.assertEqual(value["reservation"]["state"], "active")
        summary = await self.repository.financial_summary(202, date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual((summary.receipts, summary.refunds, summary.cost_of_sales), (0, 0, 0))

    async def test_manager_stage_cancellation_releases_and_cannot_reopen_stock(self):
        order_id = await self.order()
        await self.repository.admin_set_status(202, order_id, "Отменён", "Новый")
        value = await self.repository.get_order(101, order_id)
        self.assertEqual(value["sale_state"], "cancelled")
        self.assertEqual(value["reservation"]["release_reason"], "manager_cancelled")
        await self.repository.admin_set_status(202, order_id, "Новый", "Отменён")
        self.assertEqual((await self.repository.get_order(101, order_id))["reservation"]["state"],
                         "released")
        await self.repository.admin_set_status(202, order_id, "Отменён", "Новый")
        self.assertEqual((await self.repository.get_order(101, order_id))["status"], "Отменён")
        async with connect(self.path) as db:
            move = await (await db.execute("SELECT author_id,reason FROM inventory_movements "
                "WHERE order_id=? AND type='release'", (order_id,))).fetchone()
            self.assertEqual(tuple(move), (202, "manager_cancelled"))

    async def test_paid_order_requires_refund_and_bot_button_cancels_own_only(self):
        paid = await self.order(paid=True)
        self.assertEqual((await self.cancel(paid)).status, 409)
        order_id = await self.order()
        card = (await self.send(f"order:{order_id}"))[-1]
        buttons = [b for row in card.reply_markup.inline_keyboard for b in row]
        cancel = next(b for b in buttons if "Отменить" in b.text)
        self.assertIn("недоступен", (await self.send(cancel.callback_data, user_id=303))[-1].text)
        for _ in range(2):
            messages = await self.send(cancel.callback_data)
            self.assertIn("отменён", messages[-1].text)
        self.assertEqual((await self.repository.get_order(101, paid))["reservation"]["state"],
                         "consumed")

    async def test_expiry_keeps_server_reason_and_bot_explains_it(self):
        order_id = await self.order()
        await self.overdue(order_id)
        self.assertEqual((await self.cancel(order_id)).status, 200)
        value = await self.repository.get_order(101, order_id)
        self.assertEqual((value["sale_state"], value["reservation"]["release_reason"]),
                         ("expired", "expired"))
        self.assertLessEqual(datetime.fromisoformat(value["reservation"]["released_at"].replace(
            "Z", "+00:00")), datetime.now(UTC))
        self.assertIn("Резерв закончился", (await self.send(f"order:{order_id}"))[-1].text)

    async def test_manager_http_cancel_auth_and_repeat(self):
        order_id = await self.order()
        route = f"/api/orders/{order_id}/cancel"
        self.assertEqual((await self.client.post(route, json={})).status, 401)
        self.assertEqual((await self.client.post(route, json={}, headers={
            "Authorization": "tma " + signed_data(user=101)})).status, 403)
        for _ in range(2):
            response = await self.client.post(route, json={}, headers={
                "Authorization": "tma " + signed_data()})
            self.assertEqual(response.status, 200)
            self.assertEqual((await response.json())["reservation"]["release_reason"],
                             "manager_cancelled")

    async def test_cancel_clock_is_read_after_waiting_for_write_lock(self):
        order_id = await self.order()
        value = await self.repository.get_order(101, order_id)
        deadline = datetime.fromisoformat(value["reservation"]["expires_at"].replace("Z", "+00:00"))
        current = deadline - timedelta(seconds=1)
        with patch("scentory.database.cancellations.utc_now", side_effect=lambda: current):
            async with connect(self.path) as lock:
                await lock.execute("BEGIN IMMEDIATE")
                task = asyncio.create_task(self.cancel(order_id))
                await asyncio.sleep(.05)
                self.assertFalse(task.done())
                current = deadline
                await lock.commit()
            response = await task
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["reservation"]["release_reason"], "expired")

    async def test_last_write_failure_rolls_back_entire_release(self):
        order_id = await self.order()
        async with connect(self.path) as db:
            await db.execute("CREATE TRIGGER fail_cancel BEFORE UPDATE ON orders "
                             "BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
            await db.commit()
        self.assertEqual((await self.cancel(order_id)).status, 503)
        value = await self.repository.get_order(101, order_id)
        self.assertEqual((value["sale_state"], value["reservation"]["state"]),
                         ("awaiting_payment", "active"))
        async with connect(self.path) as db:
            count = await (await db.execute("SELECT COUNT(*) FROM inventory_movements "
                "WHERE order_id=? AND type='release'", (order_id,))).fetchone()
            self.assertEqual(count[0], 0)
            await db.execute("DROP TRIGGER fail_cancel")
            await db.commit()
        self.assertEqual((await self.cancel(order_id)).status, 200)

    async def overdue(self, order_id):
        async with connect(self.path) as db:
            await db.execute("UPDATE reservations SET created_at='2020-01-01T00:00:00Z',"
                             "expires_at='2020-01-01T00:02:00Z' WHERE order_id=?", (order_id,))
            await db.commit()

    async def start_worker_app(self):
        client = TestClient(TestServer(create_web_app(
            replace(self.settings, reservation_check_seconds=1), self.repository)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_startup_overdue_release_is_timely_and_repeatable(self):
        order_id = await self.order()
        await self.client.close()
        await self.overdue(order_id)
        start = time.monotonic()
        for _ in range(2):
            client = await self.start_worker_app()
            response = await client.get(f"/api/customer/orders/{order_id}", headers={
                "Authorization": "tma " + signed_data(user=101)})
            value = await response.json()
            self.assertEqual((value["sale_state"], value["reservation"]["state"]),
                             ("expired", "released"))
            await client.close()
        self.assertLess(time.monotonic() - start, 2)
        async with connect(self.path) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM inventory_movements "
                "WHERE type='release' AND order_id=?", (order_id,))).fetchone())[0], 1)
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM financial_operations")).fetchone())[0], 0)

    async def test_regular_worker_recovers_after_actual_sqlite_queue_failure(self):
        order_id = await self.order()
        await self.client.close()
        async with connect(self.path) as db:
            await db.execute("ALTER TABLE reservations RENAME TO unavailable_reservations")
            await db.commit()
        # The startup scan really fails in SQLite; the next scheduled pass must recover.
        with self.assertLogs("scentory", level="ERROR"):
            client = await self.start_worker_app()
        async with connect(self.path) as db:
            await db.execute("ALTER TABLE unavailable_reservations RENAME TO reservations")
            await db.commit()
        await self.overdue(order_id)
        start = time.monotonic()
        while True:
            response = await client.get(f"/api/customer/orders/{order_id}", headers={
                "Authorization": "tma " + signed_data(user=101)})
            value = await response.json()
            if value["reservation"]["state"] == "released":
                break
            self.assertLess(time.monotonic() - start, 2)
            await asyncio.sleep(.02)
        self.assertLess(time.monotonic() - start, 2)
        await client.close()
        self.assertEqual((await self.repository.get_order(101, order_id))["sale_state"], "expired")
