"""Checkout through real HTTP, independent clients and isolated SQLite."""

import asyncio
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import patch

import support
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
from test_web import NOW, signed_data

from scentory.config import Settings
from scentory.database.connection import connect, initialize_database
from scentory.database.repository import Repository
from scentory.web import create_web_app


class ReservationTests(support.DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.repository = Repository(self.path, frozenset({202}))
        self.clock = patch("scentory.web.utc_now", return_value=NOW)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.urls = await self.servers(self.repository)

    async def servers(self, repository):
        settings = Settings(support.TEST_TOKEN, frozenset({202}), repository.path)
        urls = []
        for _ in range(2):
            server = TestServer(create_web_app(
                settings, Repository(repository.path, settings.admin_ids)))
            await server.start_server()
            self.addAsyncCleanup(server.close)
            urls.append(str(server.make_url("")))
        return urls

    @asynccontextmanager
    async def process_servers(self, path):
        processes, urls = [], []
        try:
            for _ in range(2):
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "tests/reservation_server.py", str(path),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                processes.append(process)
                line = await asyncio.wait_for(process.stdout.readline(), 20)
                self.assertTrue(line.startswith(b"http://127.0.0.1:"), line)
                urls.append(line.decode().strip())
            yield urls
        finally:
            for process in processes:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                self.assertEqual(process.returncode, 0, (await process.stderr.read()).decode())

    async def request(self, path, data=None, user=101, url=None, barrier=None):
        async with ClientSession() as client:
            if barrier is not None:
                await barrier.wait()
            async with client.request(
                "POST" if data is not None else "GET", (url or self.urls[0]) + path,
                json=data, headers={"Authorization": "tma " + signed_data(user=user)}
            ) as response:
                return response.status, await response.json()

    async def receipt(self, product=1, quantity=1, repository=None):
        repository = repository or self.repository
        await repository.receive_inventory(202, {
            "product_id": product, "quantity": quantity,
            "idempotency_key": f"synthetic-receipt-{product}-{quantity}"}, datetime.now(UTC))

    async def draft(self, user=101, items=((1, 1),), repository=None):
        repository = repository or self.repository
        await repository.register_user(user)
        for product, quantity in items:
            await repository.add_to_cart(user, product, quantity)
        key = await repository.begin_checkout(user)
        review = await repository.prepare_checkout(user, "Покупатель")
        return {"checkout_key": key, "intent": {
            "recipient_name": review["recipient_name"],
            "items": [{"product_id": i["product_id"], "quantity": i["quantity"]}
                      for i in review["items"]]}}

    async def assert_counts(self, repository, stock, reserved, orders):
        state = await repository.inventory(202)
        self.assertEqual(tuple(state["items"][0][k] for k in
                               ("on_hand", "reserved", "available")),
                         (stock, reserved, stock - reserved))
        async with connect(repository.path) as db:
            for table in ("orders", "reservations", "reservation_items"):
                async with db.execute(f"SELECT count(*) FROM {table}") as cursor:
                    self.assertEqual((await cursor.fetchone())[0], orders, table)
            async with db.execute("SELECT count(*) FROM inventory_movements WHERE type='reserve'") as c:
                self.assertEqual((await c.fetchone())[0], orders)

    async def test_multiline_refusal_is_durable_and_cart_survives(self):
        await self.receipt(quantity=3)
        data = await self.draft(items=((1, 1), (2, 1)))
        status, result = await self.request("/api/customer/checkout", data)
        self.assertEqual(status, 409)
        self.assertEqual(result["error"], "insufficient_stock")
        await self.assert_counts(self.repository, 3, 0, 0)
        self.assertEqual(len((await self.repository.get_cart(101)).items), 2)
        await self.receipt(product=2)
        self.assertEqual(await self.request("/api/customer/checkout", data), (status, result))
        replacement = await self.draft(items=())
        self.assertEqual((await self.request("/api/customer/checkout", replacement))[0], 200)

    async def test_concurrent_replay_conflict_stale_button_and_server_snapshots(self):
        await self.receipt(quantity=2)
        data = await self.draft()
        barrier = asyncio.Barrier(12)

        async def send(index):
            return await self.request("/api/customer/checkout", data, url=self.urls[index % 2],
                                      barrier=barrier)

        tasks = [asyncio.create_task(send(i)) for i in range(12)]
        results = await asyncio.gather(*tasks)
        self.assertTrue(all(r == results[0] for r in results), results)
        status, result = results[0]
        self.assertEqual(status, 200)
        self.assertEqual(result["state"], "active")
        created, expires = (datetime.fromisoformat(result[k].replace("Z", "+00:00"))
                            for k in ("created_at", "expires_at"))
        self.assertEqual((expires - created).total_seconds(), 120)
        self.assertEqual(result["total_kopecks"], 3650000)
        await self.repository.add_to_cart(101, 2)
        await self.repository.cancel_checkout(101)
        await initialize_database(self.path)
        self.assertEqual(await self.repository.confirm_checkout(101, data["checkout_key"]),
                         result["order_id"])
        self.assertEqual(await self.request("/api/customer/checkout", data), (status, result))
        changed = {**data, "intent": {**data["intent"], "items": [
            {"product_id": 1, "quantity": 2}]}}
        self.assertEqual((await self.request("/api/customer/checkout", changed))[0], 409)
        await self.assert_counts(self.repository, 2, 1, 1)
        state = await self.repository.inventory(202)
        self.assertEqual(state["reservations"][0]["order_id"], result["order_id"])
        self.assertEqual(state["reservations"][0]["items"][0]["quantity"], 1)
        self.assertEqual((await self.repository.get_cart(101)).items[0].product_id, 2)

    async def test_auth_ownership_and_no_trusted_client_amount_or_deadline(self):
        await self.receipt()
        data = await self.draft()
        for field, value in (("total_kopecks", 1), ("expires_at", "2099-01-01"),
                             ("user_id", 202), ("state", "active")):
            self.assertEqual((await self.request("/api/customer/checkout",
                                                {**data, field: value}))[0], 400)
        self.assertEqual((await self.request("/api/customer/checkout", data, user=303))[0], 400)
        async with ClientSession() as client:
            async with client.post(self.urls[0] + "/api/customer/checkout", json=data) as r:
                self.assertEqual(r.status, 401)
            async with client.post(self.urls[0] + "/api/customer/checkout", json=data,
                                   headers={"Authorization": "tma " + signed_data(age=3601)}) as r:
                self.assertEqual(r.status, 401)
        self.assertEqual((await self.request("/api/inventory", user=101))[0], 403)
        self.assertEqual((await self.request("/api/summary", user=101))[0], 403)
        status, result = await self.request("/api/customer/checkout", data)
        self.assertEqual(status, 200)
        self.assertEqual((await self.request(f"/api/customer/orders/{result['order_id']}",
                                            user=303))[0], 404)
        status, detail = await self.request(f"/api/customer/orders/{result['order_id']}")
        self.assertEqual(status, 200)
        self.assertIn("expires_at", detail["reservation"])
        self.assertNotIn("unit_cost_kopecks", detail["items"][0])

    async def test_http_review_uses_server_cart_and_normalizes_repeat(self):
        await self.receipt(quantity=2)
        await self.repository.register_user(101)
        await self.repository.add_to_cart(101, 1, 2)
        status, review = await self.request("/api/customer/checkout/prepare",
                                            {"recipient_name": "  Покупатель   А "})
        self.assertEqual(status, 200)
        self.assertEqual(review["total_kopecks"], 7300000)
        self.assertNotIn("unit_cost_kopecks", review["items"][0])
        data = {"checkout_key": review["checkout_key"], "intent": review["intent"]}
        saved = await self.request("/api/customer/checkout", data)
        equivalent = {**data, "intent": {"recipient_name": "Покупатель   А", "items": [
            {"product_id": 1, "quantity": 1}, {"product_id": 1, "quantity": 1}]}}
        self.assertEqual(await self.request("/api/customer/checkout", equivalent), saved)
        forged = {**data, "intent": {**data["intent"], "items": [
            {"product_id": 1, "quantity": 2, "price_kopecks": 1}]}}
        self.assertEqual((await self.request("/api/customer/checkout", forged))[0], 400)

    async def test_external_receipt_key_cannot_collide_with_system_reservation(self):
        status, _ = await self.request("/api/inventory/receipts", {
            "product_id": 1, "quantity": 1,
            "idempotency_key": "reserve-0000000000000001-1"}, user=202)
        self.assertEqual(status, 201)
        data = await self.draft()
        saved = await self.request("/api/customer/checkout", data)
        self.assertEqual(saved[0], 200)
        self.assertEqual(await self.request("/api/customer/checkout", data), saved)
        await self.assert_counts(self.repository, 1, 1, 1)

    async def test_faults_rollback_every_new_write_and_retry_same_intent(self):
        await self.receipt()
        data = await self.draft()
        for table, operation in (("inventory_balances", "UPDATE"), ("orders", "INSERT"),
                                 ("order_items", "INSERT"), ("reservations", "INSERT"),
                                 ("reservation_items", "INSERT"), ("inventory_movements", "INSERT"),
                                 ("checkout_requests", "INSERT"), ("cart_items", "DELETE"),
                                 ("checkout_drafts", "DELETE")):
            async with connect(self.path) as db:
                await db.execute(f"CREATE TRIGGER fail BEFORE {operation} ON {table} "
                                 "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END")
                await db.commit()
            with self.subTest(table=table):
                self.assertEqual((await self.request("/api/customer/checkout", data))[0], 503)
                await self.assert_counts(self.repository, 1, 0, 0)
                self.assertEqual(len((await self.repository.get_cart(101)).items), 1)
                async with connect(self.path) as db:
                    async with db.execute("SELECT count(*) FROM checkout_requests") as c:
                        self.assertEqual((await c.fetchone())[0], 0)
            async with connect(self.path) as db:
                await db.execute("DROP TRIGGER fail")
                await db.commit()
        self.assertEqual((await self.request("/api/customer/checkout", data))[0], 200)

    async def test_busy_budget_is_technical_error_and_retriable(self):
        await self.receipt()
        data = await self.draft()
        async with connect(self.path) as lock:
            await lock.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            status, result = await self.request("/api/customer/checkout", data)
            elapsed = time.monotonic() - start
            self.assertEqual((status, result), (503, {"error": "unavailable"}))
            self.assertLess(elapsed, 7)
            await lock.rollback()
        await self.assert_counts(self.repository, 1, 0, 0)
        self.assertEqual((await self.request("/api/customer/checkout", data))[0], 200)

    async def test_five_fresh_http_races_one_twenty_and_ten_fifty(self):
        for stock, buyers in ((1, 20), (10, 50)):
            for trial in range(5):
                path = self.path.with_name(f"race-{stock}-{trial}.sqlite3")
                await initialize_database(path)
                repository = Repository(path, frozenset({202}))
                await self.receipt(quantity=stock, repository=repository)
                drafts = [await self.draft(user=1000 + i, repository=repository)
                          for i in range(buyers)]
                async with self.process_servers(path) as urls:
                    barrier = asyncio.Barrier(buyers)

                    async def send(index):
                        return await self.request("/api/customer/checkout", drafts[index],
                                                  user=1000 + index, url=urls[index % 2],
                                                  barrier=barrier)

                    tasks = [asyncio.create_task(send(i)) for i in range(buyers)]
                    results = await asyncio.gather(*tasks)
                self.assertEqual(sum(status == 200 for status, _ in results), stock, results)
                self.assertEqual(sum(status == 409 and body.get("error") == "insufficient_stock"
                                     for status, body in results), buyers - stock, results)
                await self.assert_counts(repository, stock, stock, stock)
                print(f"Two-process HTTP race {stock}/{buyers} fresh trial {trial + 1}: "
                      f"{stock} reserved, {buyers - stock} insufficient, 0 technical errors")


class ReservationBotTests(support.BotTestCase):
    async def test_catalog_cart_and_order_show_quantity_and_server_time(self):
        await self.send()
        self.assertIn("Нет в наличии", (await self.send("product:1"))[-1].text)
        await self.receive_stock(1, 1)
        self.assertIn("Доступно: 1 шт.", (await self.send("product:1"))[-1].text)
        await self.send("cart:add:1")
        self.assertEqual((await self.repository.get_product(1)).available, 1)
        await self.send("cart:checkout")
        review = (await self.send(text="Покупатель"))[-1]
        self.assertEqual((await self.repository.get_product(1)).available, 1)
        success = (await self.send(review.reply_markup.inline_keyboard[0][0].callback_data))[-1]
        self.assertIn("Срок резерва (UTC):", success.text)
        self.assertIn("Осталось:", success.text)
        self.assertEqual((await self.repository.get_product(1)).available, 0)
        self.assertIn("Нет в наличии", (await self.send("product:1"))[-1].text)
        detail = (await self.send(success.reply_markup.inline_keyboard[0][0].callback_data))[-1]
        self.assertIn("Резерв: Активен", detail.text)
        self.assertIn("Осталось:", detail.text)
