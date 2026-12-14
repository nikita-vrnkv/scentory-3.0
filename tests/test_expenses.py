"""Expense mutations through signed HTTP, never live credentials or services."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import patch

import test_web

from scentory.database.connection import connect, initialize_database
from scentory.database.repository import Repository

NOW = test_web.NOW
signed_data = test_web.signed_data


class ExpenseTests(test_web.WebTestCase):
    async def post_expense(self, data=None, auth=None):
        return await self.client.post(
            "/api/expenses",
            json=data if data is not None else self.payload(),
            headers={"Authorization": "tma " + (signed_data() if auth is None else auth)},
        )

    def payload(self, **changes):
        return {"idempotency_key": "expense-test-0001", "category": "packaging",
                "amount": "100", "date": "2026-10-16", "description": "Упаковка", **changes}

    async def test_expense_paid_summary_journal_bot_and_restart(self):
        await self.order(paid=True)
        response = await self.post_expense()
        self.assertEqual(response.status, 201)
        expense = await response.json()
        self.assertEqual(expense["amount_kopecks"], 10000)
        self.assertEqual(expense["author_id"], 202)
        self.assertEqual(expense["revision"], 1)
        self.assertEqual(expense["recorded_at"], "2026-10-16T12:00:00Z")
        journal = await (await self.get("/api/operations?type=expense")).json()
        self.assertEqual(journal["items"][0]["description"], "Упаковка")
        summary = await (await self.get("/api/summary")).json()
        self.assertEqual((summary["expenses"], summary["cash_flow"], summary["result"]),
                         (10000, 1540000, 510000))
        with patch("scentory.handlers.payments.current_month",
                   return_value=(NOW.date().replace(day=1), NOW.date())):
            self.assertEqual((await self.send(text="/summary", user_id=202))[-1].text,
                             summary["text"])
        await initialize_database(self.path)
        self.repository = Repository(self.path, frozenset({202}))
        persisted = await self.repository.find_expense(202, "expense-test-0001")
        self.assertEqual(persisted, expense)

    async def test_repeat_concurrency_conflict_and_intentional_new_expense(self):
        responses = await asyncio.gather(*(self.post_expense() for _ in range(5)))
        self.assertEqual(sorted(r.status for r in responses), [200, 200, 200, 200, 201])
        values = [await r.json() for r in responses]
        self.assertTrue(all(v == values[0] for v in values))
        for changes in ({"amount": "101"}, {"category": "other"}, {"date": "2026-10-15"},
                        {"description": "Другое"}):
            self.assertEqual((await self.post_expense(self.payload(**changes))).status, 409)
        found = await self.get("/api/expenses/expense-test-0001")
        self.assertEqual(await found.json(), values[0])
        self.assertEqual((await self.get("/api/expenses/missing-key-0001")).status, 404)
        self.assertEqual((await self.post_expense(self.payload(
            idempotency_key="expense-test-0002"))).status, 201)
        self.assertEqual((await (await self.get("/api/summary")).json())["expenses"], 20000)

    async def test_validation_does_not_write(self):
        invalid = [{"amount": v} for v in (
            "0", "-1", "0.00", "1.001", "10000000.01", "1e2", "NaN", "Infinity",
            "abc", "", " 1 ", ".1", "1.", 100, 1.1, True, None, "9" * 500)]
        invalid += [{"date": v} for v in ("2026-10-17", "2026-02-30", "20261016", "x", None)]
        invalid += [{"description": v} for v in ("", "   ", "x" * 301, 123, None)]
        invalid += [{"category": "invalid"}, {"idempotency_key": ""}, {"author_id": 101}]
        for changes in invalid:
            with self.subTest(changes=changes):
                self.assertEqual((await self.post_expense(self.payload(**changes))).status, 400)
        self.assertEqual((await (await self.get("/api/summary")).json())["expenses"], 0)
        async with connect(self.path) as db:
            for table in ("expenses", "expense_revisions", "financial_operations"):
                self.assertEqual((await (await db.execute(f"SELECT COUNT(*) FROM {table}"))
                                  .fetchone())[0], 0)

    async def test_exact_kopecks_limit_categories_and_accounting_period(self):
        for index, (amount, category, cents) in enumerate((
            ("0,01", "packaging", 1), ("100.10", "advertising", 10010),
            ("10000000.00", "transport", 1000000000), ("1.2", "other", 120))):
            response = await self.post_expense(self.payload(
                amount=amount, category=category, date="2026-09-30",
                idempotency_key=f"expense-exact-000{index}"))
            self.assertEqual(response.status, 201)
            value = await response.json()
            self.assertEqual(value["amount_kopecks"], cents)
            self.assertEqual(value["accounting_date"], "2026-09-30")
        self.assertEqual((await (await self.get("/api/summary")).json())["expenses"], 0)
        query = "?start=2026-09-30&end=2026-09-30"
        summary = await (await self.get("/api/summary" + query)).json()
        self.assertEqual(summary["expenses"], 1000010131)
        operations = await (await self.get("/api/operations" + query)).json()
        self.assertEqual(len(operations["items"]), 4)
        self.assertEqual(operations["items"][0]["occurred_at"], "2026-09-29T21:00:00Z")

    async def test_moscow_today_at_utc_boundary(self):
        with patch("scentory.web.utc_now", return_value=datetime(2026, 10, 15, 21, tzinfo=UTC)):
            self.assertEqual((await self.post_expense(auth=signed_data(age=15 * 3600))).status, 201)

    async def test_mutations_and_reconciliation_require_manager(self):
        for auth, status in (("", 401), (signed_data(user=101), 403),
                             (signed_data(age=3601), 401),
                             (signed_data(token="wrong"), 401), (signed_data(age=-31), 401)):
            self.assertEqual((await self.post_expense(auth=auth)).status, status)
            self.assertEqual((await self.get("/api/expenses/expense-test-0001", auth)).status, status)
        with self.assertRaises(PermissionError):
            await self.repository.create_expense(101, self.payload(), NOW)
        with self.assertRaises(PermissionError):
            await self.repository.find_expense(101, "expense-test-0001")

    async def test_partial_failure_rolls_back_and_same_key_can_retry(self):
        async with connect(self.path) as db:
            await db.execute("CREATE TRIGGER reject_revision BEFORE INSERT ON expense_revisions "
                             "BEGIN SELECT RAISE(ABORT, 'isolated failure'); END")
            await db.commit()
        self.assertEqual((await self.post_expense()).status, 503)
        self.assertEqual((await self.get("/api/expenses/expense-test-0001")).status, 404)
        self.assertEqual((await (await self.get("/api/summary")).json())["expenses"], 0)
        async with connect(self.path) as db:
            await db.execute("DROP TRIGGER reject_revision")
            await db.commit()
        self.assertEqual((await self.post_expense()).status, 201)

    async def test_upgrade_receipt_schema_preserves_paid_order_and_ids(self):
        await self.order(paid=True)
        async with connect(self.path) as db:
            await db.execute("PRAGMA foreign_keys = OFF")
            await db.executescript("""
                CREATE TABLE old_operations (
                    id INTEGER PRIMARY KEY, type TEXT NOT NULL CHECK (type = 'receipt'),
                    amount_kopecks INTEGER NOT NULL, occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
                    order_id INTEGER NOT NULL REFERENCES orders(id),
                    payment_id TEXT NOT NULL UNIQUE REFERENCES payments(id),
                    external_event_id TEXT NOT NULL UNIQUE,
                    source TEXT NOT NULL CHECK (source = 'telegram'), UNIQUE(order_id, type));
                INSERT INTO old_operations
                    SELECT id,type,amount_kopecks,occurred_at,recorded_at,order_id,payment_id,
                           external_event_id,source FROM financial_operations;
                DROP TABLE financial_operations;
                ALTER TABLE old_operations RENAME TO financial_operations;
            """)
            await db.commit()
        await initialize_database(self.path)
        self.assertEqual((await self.post_expense()).status, 201)
        summary = await (await self.get("/api/summary")).json()
        self.assertEqual((summary["receipts"], summary["cash_flow"], summary["result"]),
                         (1550000, 1540000, 510000))
        async with connect(self.path) as db:
            self.assertEqual(await (await db.execute("PRAGMA foreign_key_check")).fetchall(), [])

    async def test_expense_cursor_ties_and_new_operation_do_not_shift_next_page(self):
        for index in range(3):
            self.assertEqual((await self.post_expense(self.payload(
                idempotency_key=f"expense-page-000{index}"))).status, 201)
        page = await (await self.get("/api/operations?type=expense&limit=1")).json()
        first_id = page["items"][0]["id"]
        await self.post_expense(self.payload(idempotency_key="expense-page-new0"))
        second = await (await self.get("/api/operations?type=expense&limit=1&cursor="
                                       + page["next_cursor"])).json()
        self.assertEqual(second["items"][0]["id"], first_id - 1)
