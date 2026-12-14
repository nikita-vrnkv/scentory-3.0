"""Expense audit and optimistic mutations through the public HTTP boundary."""

import asyncio
from unittest.mock import patch

import test_expenses
import test_web

from scentory.database.connection import connect, initialize_database


class ExpenseHistoryTests(test_web.WebTestCase):
    payload = test_expenses.ExpenseTests.payload
    post_expense = test_expenses.ExpenseTests.post_expense
    async def change(self, expense_id=1, *, cancel=False, auth=None, **changes):
        data = {"idempotency_key": "expense-change-0001", "expected_revision": 1, **changes}
        if not cancel:
            data = {**self.payload(), **data}
        path = f"/api/expenses/id/{expense_id}" + ("/cancel" if cancel else "")
        method = self.client.post if cancel else self.client.put
        return await method(path, json=data, headers={
            "Authorization": "tma " + (test_web.signed_data() if auth is None else auth)})

    async def test_edit_move_cancel_history_and_restart(self):
        await self.order(paid=True)
        initial = await (await self.post_expense()).json()
        response = await self.change(amount="150.01", date="2026-09-30", description="Перенос")
        self.assertEqual(response.status, 200)
        edited = await response.json()
        self.assertEqual((edited["revision"], edited["amount_kopecks"]), (2, 15001))
        self.assertEqual((await (await self.get("/api/summary")).json())["expenses"], 0)
        past = "?start=2026-09-01&end=2026-09-30"
        self.assertEqual((await (await self.get("/api/summary" + past)).json())["expenses"], 15001)
        self.assertEqual((await (await self.get("/api/operations" + past)).json())["items"][0]
                         ["amount_kopecks"], 15001)
        self.assertEqual((await (await self.get("/api/operations?type=expense")).json())["items"], [])
        # Creation retries and reconciliation must still return their original response.
        self.assertEqual(await (await self.post_expense()).json(), initial)
        response = await self.change(cancel=True, expected_revision=2,
                                     idempotency_key="expense-cancel-0001")
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["state"], "cancelled")
        await initialize_database(self.path)
        detail = await (await self.get("/api/expenses/id/1")).json()
        self.assertEqual([r["status"] for r in detail["history"]],
                         ["replaced", "replaced", "cancelled"])
        self.assertEqual([r["amount_kopecks"] for r in detail["history"]], [10000, 15001, 15001])
        self.assertTrue(all(r["author_id"] == 202 and r["recorded_at"] for r in detail["history"]))
        self.assertEqual((await (await self.get("/api/summary" + past)).json())["expenses"], 0)
        self.assertEqual((await (await self.get("/api/operations" + past)).json())["items"], [])
        summary = await (await self.get("/api/summary")).json()
        with patch("scentory.handlers.payments.current_month", return_value=(
                test_web.NOW.date().replace(day=1), test_web.NOW.date())):
            self.assertEqual((await self.send(text="/summary", user_id=202))[-1].text, summary["text"])

    async def test_competing_versions_retries_and_key_conflicts(self):
        await self.post_expense()
        responses = await asyncio.gather(self.change(amount="150"), self.change(
            amount="200", idempotency_key="expense-change-0002"))
        self.assertEqual(sorted(r.status for r in responses), [200, 409])
        winner = (await [r for r in responses if r.status == 200][0].json())
        amount = "150" if winner["amount_kopecks"] == 15000 else "200"
        key = "expense-change-0001" if amount == "150" else "expense-change-0002"
        self.assertEqual(await (await self.change(amount=amount, idempotency_key=key)).json(), winner)
        self.assertEqual((await self.change(amount="300", idempotency_key=key)).status, 409)
        self.assertEqual((await self.change(cancel=True, idempotency_key=key)).status, 409)
        found = await self.get(f"/api/expenses/id/1/changes/{key}")
        self.assertEqual(await found.json(), winner)
        self.assertEqual((await self.get("/api/expenses/id/1/changes/expense-missing-00")).status, 404)
        self.assertEqual(len((await (await self.get("/api/expenses/id/1")).json())["history"]), 2)

    async def test_change_permissions_validation_missing_and_rollback(self):
        await self.post_expense()
        for auth, status in (("", 401), (test_web.signed_data(user=101), 403),
                             (test_web.signed_data(age=3601), 401)):
            self.assertEqual((await self.change(auth=auth)).status, status)
            self.assertEqual((await self.change(cancel=True, auth=auth)).status, status)
            for path in ("/api/expenses/id/1", "/api/expenses/id/1/changes/expense-change-0001"):
                self.assertEqual((await self.get(path, auth)).status, status)
        for changes in ({"amount": "1.001"}, {"date": "2026-10-17"}, {"category": "bad"},
                        {"description": " "}, {"expected_revision": True},
                        {"expected_revision": 0}, {"expected_revision": "1"}):
            self.assertEqual((await self.change(**changes)).status, 400)
        self.assertEqual((await self.change(expense_id=999)).status, 404)
        await self.order(paid=True)
        self.assertEqual((await self.change(expense_id=2)).status, 404)  # receipt has no expense
        async with connect(self.path) as db:
            await db.execute("CREATE TRIGGER reject_change BEFORE INSERT ON expense_revisions "
                             "WHEN NEW.revision > 1 BEGIN SELECT RAISE(ABORT, 'test'); END")
            await db.commit()
        self.assertEqual((await self.change(amount="150")).status, 503)
        self.assertEqual((await self.change(cancel=True)).status, 503)
        self.assertEqual((await (await self.get("/api/summary")).json())["expenses"], 10000)
        async with connect(self.path) as db:
            self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM financial_operations"))
                              .fetchone())[0], 2)
            await db.execute("DROP TRIGGER reject_change")
            await db.commit()
        self.assertEqual((await self.change(amount="150")).status, 200)
        self.assertEqual((await self.change(cancel=True, expected_revision=2,
                                            idempotency_key="expense-cancel-0001")).status, 200)
        self.assertEqual((await self.change(expected_revision=3,
                                            idempotency_key="expense-change-0003")).status, 409)

    async def test_current_amount_repeat_after_later_edit_and_cancel_repeat(self):
        await self.order(paid=True)
        await self.post_expense()
        responses = await asyncio.gather(*(self.change(amount="150") for _ in range(4)))
        self.assertEqual([r.status for r in responses], [200] * 4)
        first = await responses[0].json()
        self.assertTrue(all(value == first for value in [await r.json() for r in responses]))
        summary = await (await self.get("/api/summary")).json()
        self.assertEqual((summary["cash_flow"], summary["result"]), (1535000, 505000))
        self.assertEqual((await self.change(amount="175", expected_revision=2,
                                            idempotency_key="expense-change-0002")).status, 200)
        # Returning an old successful intent must not revert a newer value.
        self.assertEqual(await (await self.change(amount="150")).json(), first)
        self.assertEqual((await (await self.get("/api/summary")).json())["expenses"], 17500)
        cancel = {"cancel": True, "expected_revision": 3,
                  "idempotency_key": "expense-cancel-0001"}
        cancelled = await (await self.change(**cancel)).json()
        await initialize_database(self.path)
        self.assertEqual(await (await self.change(**cancel)).json(), cancelled)
        summary = await (await self.get("/api/summary")).json()
        self.assertEqual((summary["cash_flow"], summary["result"]), (1550000, 520000))
        self.assertEqual(len((await (await self.get("/api/expenses/id/1")).json())["history"]), 4)

    async def test_upgrade_initial_revision_schema_preserves_original_and_links(self):
        original = await (await self.post_expense()).json()
        async with connect(self.path) as db:
            await db.execute("DROP INDEX idx_expense_request")
            await db.execute("ALTER TABLE expense_revisions DROP COLUMN request_key")
            await db.execute("ALTER TABLE expense_revisions DROP COLUMN state")
            await db.commit()
        await initialize_database(self.path)
        self.assertEqual(await (await self.get("/api/expenses/expense-test-0001")).json(), original)
        self.assertEqual((await self.change(amount="150")).status, 200)
        await initialize_database(self.path)
        detail = await (await self.get("/api/expenses/id/1")).json()
        self.assertEqual(detail["history"][0]["status"], "replaced")
        self.assertEqual(detail["history"][1]["status"], "active")
        async with connect(self.path) as db:
            self.assertEqual(await (await db.execute("PRAGMA foreign_key_check")).fetchall(), [])

    async def test_changed_expense_cursor_returns_only_current_versions(self):
        for index in range(3):
            await self.post_expense(self.payload(idempotency_key=f"expense-page-000{index}"))
        first = await (await self.get("/api/operations?type=expense&limit=1")).json()
        self.assertEqual(first["items"][0]["expense_id"], 3)
        self.assertEqual((await self.change(expense_id=3, amount="150")).status, 200)
        second = await (await self.get("/api/operations?type=expense&limit=1&cursor="
                                        + first["next_cursor"])).json()
        self.assertEqual(second["items"][0]["expense_id"], 2)
        current = await (await self.get("/api/operations?type=expense")).json()
        self.assertEqual(len(current["items"]), 3)
        self.assertEqual(current["items"][0]["revision"], 2)
        self.assertEqual(sum(r["amount_kopecks"] for r in current["items"]), 35000)

    async def test_repository_roles_and_cross_expense_keys(self):
        await self.post_expense()
        await self.post_expense(self.payload(idempotency_key="expense-test-0002"))
        data = {**self.payload(), "expected_revision": 1}
        for action in (
            self.repository.expense_detail(101, 1),
            self.repository.find_expense_change(101, 1, "expense-change-0001"),
            self.repository.change_expense(101, 1, data, test_web.NOW),
        ):
            with self.assertRaises(PermissionError):
                await action
        self.assertEqual((await self.change()).status, 200)
        self.assertEqual((await self.change(expense_id=2)).status, 409)
        self.assertEqual((await self.get("/api/expenses/id/2/changes/expense-change-0001")).status, 404)
