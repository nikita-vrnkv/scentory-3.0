"""Inventory through real HTTP and SQLite; no store database or external services."""

import asyncio
import sqlite3

from aiohttp.test_utils import TestClient, TestServer
from test_web import NOW, WebTestCase, signed_data

from scentory.database.connection import connect, initialize_database
from scentory.database.repository import Repository
from scentory.web import create_web_app


class InventoryTests(WebTestCase):
    def receipt(self, **changes):
        return {"product_id": 1, "quantity": 10,
                "idempotency_key": "receipt-test-key-0001", **changes}

    async def post(self, data, signature=None, client=None):
        return await (client or self.client).post(
            "/api/inventory/receipts", json=data,
            headers={"Authorization": "tma " + (signature or signed_data())})

    async def inventory(self):
        response = await self.get("/api/inventory")
        self.assertEqual(response.status, 200)
        return await response.json()

    async def test_zero_receipt_journal_retry_and_new_operation(self):
        initial = await self.inventory()
        self.assertEqual(len(initial["items"]), 10)
        self.assertTrue(all((p["on_hand"], p["reserved"], p["available"]) == (0, 0, 0)
                            for p in initial["items"]))
        self.assertEqual(initial["movements"], [])
        response = await self.post(self.receipt())
        self.assertEqual(response.status, 201)
        saved = await response.json()
        self.assertEqual((saved["type"], saved["delta_on_hand"], saved["delta_reserved"],
                          saved["author_id"], saved["operation_key"]),
                         ("receipt", 10, 0, 202, "receipt-test-key-0001"))
        self.assertEqual(saved["occurred_at"], NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.assertEqual((await self.post(self.receipt())).status, 200)
        found = await self.get("/api/inventory/receipts/receipt-test-key-0001")
        self.assertEqual(await found.json(), saved)
        state = await self.inventory()
        self.assertEqual((state["items"][0]["on_hand"], state["items"][0]["reserved"],
                          state["items"][0]["available"]), (10, 0, 10))
        self.assertEqual(state["movements"], [saved])
        self.assertEqual((await self.post(self.receipt(quantity=2))).status, 409)
        self.assertEqual((await self.post(self.receipt(product_id=2))).status, 409)
        self.assertEqual((await self.post(self.receipt(
            quantity=3, idempotency_key="receipt-test-key-0002"))).status, 201)
        await initialize_database(self.path)
        await initialize_database(self.path)
        state = await self.inventory()
        self.assertEqual(state["items"][0]["on_hand"], 13)
        self.assertEqual(len(state["movements"]), 2)

    async def test_roles_ttl_and_forged_fields_on_every_inventory_endpoint(self):
        for path in ("/api/inventory", "/api/inventory/receipts/receipt-test-key-0001"):
            self.assertEqual((await self.client.get(path)).status, 401)
            self.assertEqual((await self.get(path, signed_data(user=101))).status, 403)
            self.assertEqual((await self.get(path, signed_data(age=3601))).status, 401)
        self.assertEqual((await self.client.post(
            "/api/inventory/receipts", json=self.receipt())).status, 401)
        self.assertEqual((await self.post(self.receipt(), signed_data(user=101))).status, 403)
        self.assertEqual((await self.post(self.receipt(), signed_data(age=3601))).status, 401)
        for data in (self.receipt(author_id=101), self.receipt(on_hand=99),
                     self.receipt(reserved=0), self.receipt(occurred_at="2000-01-01")):
            self.assertEqual((await self.post(data)).status, 400)
        private = Repository(self.path)
        for operation in (private.inventory(202), private.find_inventory_receipt(202, "x" * 16),
                          private.receive_inventory(202, self.receipt(), NOW)):
            with self.assertRaises(PermissionError):
                await operation
        self.assertEqual((await self.inventory())["movements"], [])

    async def test_validation_and_database_constraints(self):
        for quantity in (0, -1, 1.5, True, "10", None, 2**63):
            with self.subTest(quantity=quantity):
                self.assertEqual((await self.post(self.receipt(quantity=quantity))).status, 400)
        for product_id in (0, -1, 1.5, True, "1", None, 2**63, 9999):
            self.assertEqual((await self.post(self.receipt(product_id=product_id))).status, 400)
        for key in ("", "short", None, "x" * 129, "bad!" * 5):
            self.assertEqual((await self.post(self.receipt(idempotency_key=key))).status, 400)
        self.assertEqual((await self.post([])).status, 400)
        self.assertEqual((await self.post({})).status, 400)
        async with connect(self.path) as db:
            for on_hand, reserved in ((-1, 0), (0, -1), (1.5, 0), (1, 0.5), (0, 1)):
                with self.subTest(on_hand=on_hand, reserved=reserved):
                    with self.assertRaises(sqlite3.IntegrityError):
                        await db.execute(
                            "UPDATE inventory_balances SET on_hand=?, reserved=? WHERE product_id=1",
                            (on_hand, reserved))

    async def test_failed_journal_rolls_back_quantity(self):
        async with connect(self.path) as db:
            await db.execute("CREATE TRIGGER reject_movement BEFORE INSERT ON inventory_movements "
                             "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
            await db.commit()
        self.assertEqual((await self.post(self.receipt())).status, 503)
        state = await self.inventory()
        self.assertEqual(state["items"][0]["on_hand"], 0)
        self.assertEqual(state["movements"], [])
        async with connect(self.path) as db:
            await db.execute("DROP TRIGGER reject_movement")
            await db.commit()
        self.assertEqual((await self.post(self.receipt())).status, 201)

    async def test_concurrent_lost_response_repeats_across_independent_clients(self):
        other = TestClient(TestServer(create_web_app(self.settings, self.repository)))
        await other.start_server()
        self.addAsyncCleanup(other.close)
        for attempt in range(5):
            # Every trial starts with fresh balances and journal data.
            async with connect(self.path) as db:
                await db.execute("DELETE FROM inventory_movements")
                await db.execute("UPDATE inventory_balances SET on_hand=0, reserved=0")
                await db.commit()
            start = asyncio.Event()

            async def send(client):
                await start.wait()
                return await self.post(self.receipt(
                    idempotency_key=f"concurrent-receipt-{attempt:04}"), client=client)

            tasks = [asyncio.create_task(send(self.client if i % 2 else other)) for i in range(12)]
            start.set()
            responses = await asyncio.gather(*tasks)
            self.assertEqual(sorted(r.status for r in responses), [200] * 11 + [201])
            bodies = [await r.json() for r in responses]
            self.assertTrue(all(body == bodies[0] for body in bodies))
            state = await self.inventory()
            self.assertEqual(state["items"][0]["on_hand"], 10)
            self.assertEqual(len(state["movements"]), 1)
