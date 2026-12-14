"""Real HTTP/dispatcher and temporary SQLite, with a fake provider boundary."""

import asyncio
import sqlite3
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from test_web import NOW, WebTestCase, signed_data

from scentory.database.admin import AdminError
from scentory.database.connection import connect, initialize_database
from scentory.database.payments import PaymentSuccess
from scentory.database.repository import Repository
from scentory.refunds import RefundService, refund_worker
from scentory.web import create_web_app
from scentory.yookassa import ProviderError


class FakeYooKassa:
    shop_id = "100500"

    def __init__(self):
        self.payment = {"id": "provider-1", "test": True, "status": "succeeded",
                        "recipient": {"account_id": self.shop_id}, "refundable": True,
                        "amount": {"value": "15500.00", "currency": "RUB"}}
        self.refunds = {}
        self.calls = []
        self.status = "succeeded"

    async def get_payment(self, payment_id):
        return deepcopy(self.payment)

    async def list_refunds(self, payment_id):
        return deepcopy(list(self.refunds.values()))

    async def get_refund(self, refund_id):
        return deepcopy(self.refunds[refund_id])

    async def create_refund(self, payment_id, amount, key):
        self.calls.append((payment_id, amount, key))
        if key not in self.refunds:
            self.refunds[key] = {"id": key, "payment_id": payment_id, "status": self.status,
                                 "amount": {"value": "15500.00", "currency": "RUB"},
                                 "created_at": "2026-09-01T12:00:00Z"}
        return deepcopy(self.refunds[key])


class RefundTests(WebTestCase):
    async def asyncSetUp(self):
        self.provider = FakeYooKassa()
        await super().asyncSetUp()
        self.service = RefundService(self.repository, self.provider, clock=lambda: NOW)
        await self.client.close()
        self.client = TestClient(TestServer(create_web_app(
            self.settings, self.repository, self.service, run_refund_worker=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def refund(self, order_id, **data):
        return await self.client.post(f"/api/orders/{order_id}/refund",
                                      headers={"Authorization": "tma " + signed_data()},
                                      json={"confirmed": True, **data})

    async def due(self, order_id):
        row = await self.repository.refund_for_order(order_id)
        if row and row['next_attempt_at']:
            next_time = datetime.fromisoformat(row['next_attempt_at'].replace('Z', '+00:00'))
            self.service.clock = lambda: next_time

    async def test_confirmed_full_refund_once_and_correct_cost(self):
        order_id = await self.order(paid=True)
        response = await self.refund(order_id)
        self.assertEqual(response.status, 200)
        body = await response.json()
        self.assertEqual(body["state"], "succeeded")
        self.assertEqual((await self.refund(order_id)).status, 200)
        self.assertEqual(len(self.provider.calls), 1)
        summary = await self.repository.financial_summary(202, date(2026, 10, 1), NOW.date())
        self.assertEqual((summary.cash_flow, summary.result), (0, 0))
        self.assertEqual((summary.refunds, summary.restored_cost), (1550000, 1030000))
        order = await (await self.get(f"/api/orders/{order_id}")).json()
        self.assertEqual(order["payment_status"], "refunded")
        self.assertEqual(order["refund"]["succeeded_at"], "2026-10-16T12:00:00Z")
        self.assertEqual(len((await self.repository.finance_operations(
            202, date(2026, 10, 1), NOW.date(), operation_type="refund"))["items"]), 1)

    async def totals(self):
        return await self.repository.financial_summary(202, date(2026, 10, 1), NOW.date())

    async def test_pending_does_not_reduce_totals_and_refresh_confirms(self):
        order_id = await self.order(paid=True)
        self.provider.status = "pending"
        body = await (await self.refund(order_id)).json()
        self.assertEqual(body["state"], "pending")
        self.assertEqual((await self.totals()).refunds, 0)
        calls = await self.send(f"order:{order_id}")
        self.assertTrue(any("Возврат обрабатывается" in (getattr(c, "text", "") or "")
                            for c in calls))
        self.provider.refunds[body["provider_refund_id"]]["status"] = "succeeded"
        await self.due(order_id)
        order = await (await self.get(f"/api/orders/{order_id}")).json()
        self.assertEqual(order["refund"]["state"], "succeeded")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual((await self.totals()).refunds, 1550000)

    async def test_canceled_needs_explicit_attempt_and_checks_provider_before_new_post(self):
        order_id = await self.order(paid=True)
        self.provider.status = "canceled"
        first = await (await self.refund(order_id)).json()
        self.assertEqual(first["state"], "canceled")
        self.assertEqual((await self.totals()).refunds, 0)
        await self.refund(order_id)
        self.assertEqual(len(self.provider.calls), 1)
        self.provider.status = "succeeded"
        second = await (await self.refund(order_id, retry_of=first["id"])).json()
        self.assertEqual(second["state"], "succeeded")
        self.assertNotEqual(first["id"], second["id"])
        self.assertNotEqual(self.provider.calls[0][2], self.provider.calls[1][2])
        await self.refund(order_id, retry_of=first["id"])
        self.assertEqual(len(self.provider.calls), 2)

    async def test_canceled_retry_adopts_external_success_without_second_post(self):
        order_id = await self.order(paid=True)
        self.provider.status = "canceled"
        first = await (await self.refund(order_id)).json()
        self.provider.refunds["external"] = {
            **self.provider.refunds[first["provider_refund_id"]], "id": "external",
            "status": "succeeded"}
        result = await (await self.refund(order_id, retry_of=first["id"])).json()
        self.assertEqual(result["state"], "succeeded")
        self.assertEqual(result["provider_refund_id"], "external")
        self.assertEqual(len(self.provider.calls), 1)

    async def test_concurrent_clicks_reserve_one_intent_before_network_without_db_lock(self):
        order_id = await self.order(paid=True)
        started, release = asyncio.Event(), asyncio.Event()
        original = self.provider.create_refund

        async def blocked(payment_id, amount, key):
            row = await self.repository.refund_for_order(order_id)
            self.assertEqual(row["idempotency_key"], key)
            self.assertEqual(row["state"], "sending")
            self.assertEqual(row["author_id"], 202)
            self.assertIsNotNone(row["first_post_at"])
            # A separate write while the provider is blocked proves no DB transaction spans it.
            await self.repository.register_user(999)
            started.set()
            await release.wait()
            return await original(payment_id, amount, key)

        self.provider.create_refund = blocked
        first = asyncio.create_task(self.refund(order_id))
        await started.wait()
        responses = await asyncio.gather(*(self.refund(order_id) for _ in range(4)))
        self.assertTrue(all(r.status == 200 for r in responses))
        ids = [(await r.json())["id"] for r in responses]
        self.assertEqual(len(set(ids)), 1)
        release.set()
        self.assertEqual((await first).status, 200)
        self.assertEqual(len(self.provider.calls), 1)
        self.assertEqual((await self.totals()).refunds, 1550000)

    async def test_payment_identity_test_currency_amount_and_shop_are_verified(self):
        order_id = await self.order(paid=True)
        correct = deepcopy(self.provider.payment)
        invalid = ({"id": "foreign"}, {"test": False}, {"test": "true"},
                   {"status": "pending"}, {"recipient": {"account_id": "wrong"}},
                   {"amount": {"value": "15500.01", "currency": "RUB"}},
                   {"amount": {"value": "15500.00", "currency": "USD"}},
                   {"amount": {"value": 15500, "currency": "RUB"}})
        for change in invalid:
            await self.due(order_id)
            self.provider.payment = {**correct, **change}
            body = await (await self.refund(order_id)).json()
            self.assertEqual(body["state"], "error", change)
            self.assertEqual((await self.totals()).refunds, 0)
        self.assertEqual(self.provider.calls, [])
        self.provider.payment = correct
        await self.due(order_id)
        self.assertEqual((await (await self.refund(order_id)).json())["state"], "succeeded")

    async def test_wrong_refund_fields_and_unknown_status_never_count(self):
        order_id = await self.order(paid=True)
        self.provider.status = "pending"
        initial = await (await self.refund(order_id)).json()
        refund_id = initial["provider_refund_id"]
        valid = deepcopy(self.provider.refunds[refund_id])
        for change in ({"id": "wrong"}, {"payment_id": "foreign"},
                       {"amount": {"value": "15499.00", "currency": "RUB"}},
                       {"amount": {"value": "15500.00", "currency": "USD"}},
                       {"status": "successful"}):
            await self.due(order_id)
            self.provider.refunds[refund_id] = {**valid, "status": "succeeded", **change}
            order = await (await self.get(f"/api/orders/{order_id}")).json()
            self.assertEqual(order["refund"]["state"], "unknown", change)
            self.assertEqual((await self.totals()).refunds, 0)
        self.provider.refunds[refund_id] = {**valid, "status": "succeeded"}
        await self.due(order_id)
        self.assertEqual((await (await self.get(f"/api/orders/{order_id}")).json())
                         ["refund"]["state"], "succeeded")

    async def test_timeout_before_post_reuses_key_and_timeout_after_post_finds_id(self):
        order_id = await self.order(paid=True)
        original = self.provider.create_refund
        self.provider.create_refund = AsyncMock(side_effect=TimeoutError)
        response = await (await self.refund(order_id)).json()
        self.assertEqual(response["state"], "unknown")
        row = await self.repository.refund_for_order(order_id)
        key = row["idempotency_key"]
        self.assertEqual((await self.totals()).refunds, 0)

        async def committed_then_timeout(*args):
            await original(*args)
            raise TimeoutError()

        self.provider.create_refund = committed_then_timeout
        await self.due(order_id)
        response = await (await self.refund(order_id)).json()
        self.assertEqual(response["state"], "unknown")
        self.assertEqual(self.provider.calls[0][2], key)
        # Even with POST now broken, GET list + GET ID recovers the committed success.
        self.provider.create_refund = AsyncMock(side_effect=AssertionError("must not POST"))
        await self.due(order_id)
        result = await (await self.get(f"/api/orders/{order_id}")).json()
        self.assertEqual(result["refund"]["state"], "succeeded")
        self.assertEqual((await self.totals()).refunds, 1550000)

    async def test_provider_error_is_safe_and_never_reports_cancellation(self):
        order_id = await self.order(paid=True)
        self.provider.get_payment = AsyncMock(side_effect=ProviderError("sensitive-key"))
        result = await self.refund(order_id)
        self.assertNotIn("sensitive-key", await result.text())
        self.assertEqual((await result.json())["state"], "error")
        self.assertEqual(self.provider.calls, [])
        self.assertEqual((await self.totals()).refunds, 0)

    async def test_restart_and_background_reconciliation_with_persisted_pending_id(self):
        order_id = await self.order(paid=True)
        self.provider.status = "pending"
        first = await (await self.refund(order_id)).json()
        self.provider.refunds[first["provider_refund_id"]]["status"] = "succeeded"
        await initialize_database(self.path)
        restarted = Repository(self.path, frozenset({202}))
        # The persisted schedule remains due after restart, rather than polling early.
        await RefundService(restarted, self.provider,
                            clock=lambda: NOW + timedelta(seconds=30)).reconcile_pending()
        result = await restarted.finance_order(202, order_id)
        self.assertEqual(result["refund"]["state"], "succeeded")
        self.assertEqual(result["refund"]["id"], first["id"])
        self.assertEqual(len(self.provider.calls), 1)

    async def test_unknown_without_id_after_24h_requires_manual_check_and_no_post(self):
        order_id = await self.order(paid=True)
        self.provider.create_refund = AsyncMock(side_effect=TimeoutError)
        first = await (await self.refund(order_id)).json()
        key = (await self.repository.refund_for_order(order_id))["idempotency_key"]
        self.service.clock = lambda: NOW + timedelta(days=2)
        self.provider.create_refund.reset_mock()
        await self.service.reconcile_pending()
        row = await self.repository.refund_for_order(order_id)
        self.assertEqual(row["state"], "unknown")
        self.assertEqual(row["message_code"], "manual")
        self.assertEqual(row["idempotency_key"], key)
        self.provider.create_refund.assert_not_awaited()
        result = await (await self.refund(order_id, retry_of=first["id"])).json()
        self.assertIn("личном кабинете", result["message"])
        self.provider.create_refund.assert_not_awaited()

    async def test_known_id_and_lost_id_can_recover_success_after_24h(self):
        order_id = await self.order(paid=True)
        original = self.provider.create_refund

        async def lose(*args):
            await original(*args)
            raise TimeoutError()

        self.provider.create_refund = lose
        await self.refund(order_id)
        self.service.clock = lambda: NOW + timedelta(days=2)
        result = await (await self.get(f"/api/orders/{order_id}")).json()
        self.assertEqual(result["refund"]["state"], "succeeded")
        self.assertEqual(result["refund"]["succeeded_at"], "2026-10-18T12:00:00Z")
        self.assertEqual(len(self.provider.calls), 1)

    async def test_stale_inflight_lease_recovers_after_restart_without_new_key(self):
        order_id = await self.order(paid=True)
        row = await self.repository.prepare_refund(202, order_id, self.provider.shop_id, NOW)
        token = await self.repository.claim_refund(row["id"], NOW)
        await self.repository.mark_refund_post(row["id"], token, NOW)
        self.service.clock = lambda: NOW + timedelta(minutes=3)
        await self.service.reconcile_pending()
        self.assertEqual(self.provider.calls[0][2], row["idempotency_key"])
        self.assertEqual((await self.totals()).refunds, 1550000)

    async def test_atomic_rollback_and_retry_preserve_single_financial_result(self):
        order_id = await self.order(paid=True)
        async with connect(self.path) as db:
            await db.execute("CREATE TRIGGER reject_refund BEFORE INSERT ON financial_operations "
                             "WHEN NEW.type = 'refund' BEGIN SELECT RAISE(ABORT, 'test failure'); END")
            await db.commit()
        self.assertEqual((await self.refund(order_id)).status, 503)
        row = await self.repository.refund_for_order(order_id)
        self.assertIsNone(row["succeeded_at"])
        self.assertEqual((await self.totals()).refunds, 0)
        self.assertEqual((await self.repository.finance_order(202, order_id))
                         ["payment_status"], "refund_pending")
        async with connect(self.path) as db:
            await db.execute("DROP TRIGGER reject_refund")
            await db.commit()
        self.service.clock = lambda: NOW + timedelta(minutes=3)
        await self.service.reconcile_pending()
        self.assertEqual((await self.totals()).refunds, 1550000)
        self.assertEqual(len(self.provider.calls), 1)

    async def test_permissions_confirmation_amount_and_unpaid_order_are_rejected(self):
        order_id = await self.order()
        for auth, status in ((None, 401), (signed_data(user=101), 403),
                             (signed_data(age=3601), 401)):
            headers = {"Authorization": "tma " + auth} if auth else {}
            response = await self.client.post(f"/api/orders/{order_id}/refund",
                                              headers=headers, json={"confirmed": True})
            self.assertEqual(response.status, status)
        self.assertEqual((await self.refund(order_id)).status, 409)
        with self.assertRaises(PermissionError):
            await self.service.start(101, order_id, {"confirmed": True})
        for body in ({}, {"confirmed": False}, {"confirmed": 1},
                     {"confirmed": True, "amount": 1}, {"confirmed": True, "retry_of": True}):
            response = await self.client.post(f"/api/orders/{order_id}/refund",
                                              headers={"Authorization": "tma " + signed_data()},
                                              json=body)
            self.assertIn(response.status, (400, 409))
        self.assertIsNone(await self.repository.refund_for_order(order_id))
        self.assertEqual(self.provider.calls, [])

    async def test_delivery_is_blocked_by_started_refund_and_success_is_visible_to_owner(self):
        order_id = await self.order(paid=True)
        self.provider.status = "canceled"
        await self.refund(order_id)
        with self.assertRaises(AdminError):
            await self.repository.admin_set_status(202, order_id, "Выдан", "Новый")
        self.assertIsNone(await self.repository.get_order(303, order_id))
        owner = await self.repository.get_order(101, order_id)
        self.assertEqual(owner["refund"]["state"], "canceled")

    async def test_next_period_cost_restoration_late_payment_and_immutable_success_date(self):
        order_id = await self.order(paid=True, when=datetime(2026, 9, 30, 20, tzinfo=UTC))
        await self.refund(order_id)
        september = await self.repository.financial_summary(202, date(2026, 9, 1), date(2026, 9, 30))
        october = await self.totals()
        self.assertEqual((september.cash_flow, september.result), (1550000, 520000))
        self.assertEqual((october.cash_flow, october.result), (-1550000, -520000))
        payment = (await self.repository.finance_order(202, order_id))["payment"]
        await self.repository.record_payment_success(PaymentSuccess(
            payload="payment:" + payment["id"], owner_id=101, amount=1550000, currency="RUB",
            telegram_charge_id=payment["telegram_charge_id"],
            provider_charge_id=payment["provider_charge_id"], occurred_at=NOW + timedelta(days=20)))
        self.service.clock = lambda: NOW + timedelta(days=20)
        result = await (await self.get(f"/api/orders/{order_id}")).json()
        self.assertEqual(result["payment_status"], "refunded")
        self.assertEqual(result["refund"]["succeeded_at"], "2026-10-16T12:00:00Z")
        self.assertEqual((await self.totals()).refunds, 1550000)

    async def test_same_period_expense_and_refund_leave_minus_100(self):
        order_id = await self.order(paid=True)
        await self.repository.create_expense(202, {
            "idempotency_key": "refund-expense-0001", "category": "packaging", "amount": "100",
            "date": "2026-10-16", "description": "Упаковка"}, NOW)
        await self.refund(order_id)
        summary = await self.totals()
        self.assertEqual((summary.cash_flow, summary.result), (-10000, -10000))

    async def test_migration_preserves_receipts_expense_revisions_and_invoice_state(self):
        order_id = await self.order(paid=True)
        expense, _ = await self.repository.create_expense(202, {
            "idempotency_key": "migration-expense-01", "category": "packaging", "amount": "100",
            "date": "2026-10-16", "description": "Сохраняемый расход"}, NOW)
        async with connect(self.path) as db:
            await db.execute("PRAGMA foreign_keys = OFF")
            await db.executescript("""
                CREATE TABLE financial_operations_old (
                    id INTEGER PRIMARY KEY, type TEXT NOT NULL CHECK(type IN ('receipt','expense')),
                    amount_kopecks INTEGER NOT NULL, occurred_at TEXT NOT NULL, recorded_at TEXT,
                    order_id INTEGER REFERENCES orders(id), payment_id TEXT UNIQUE REFERENCES payments(id),
                    external_event_id TEXT UNIQUE, source TEXT NOT NULL, UNIQUE(order_id,type)
                );
                INSERT INTO financial_operations_old
                    SELECT id,type,amount_kopecks,occurred_at,recorded_at,order_id,payment_id,
                           external_event_id,source FROM financial_operations;
                DROP TABLE financial_operations;
                ALTER TABLE financial_operations_old RENAME TO financial_operations;
            """)
            await db.commit()
        await initialize_database(self.path)
        await initialize_database(self.path)
        persisted = await self.repository.expense_detail(202, expense["id"])
        self.assertEqual(persisted["description"], "Сохраняемый расход")
        self.assertEqual(persisted["revision"], 1)
        self.assertEqual((await self.totals()).cash_flow, 1540000)
        await self.refund(order_id)
        self.assertEqual((await self.totals()).result, -10000)

    async def test_provider_refund_id_uniqueness_rejects_another_order_atomically(self):
        order_id = await self.order(paid=True)
        await self.refund(order_id)
        other = await self.order(paid=True)
        # A malicious/corrupt provider response reuses the first refund ID for another payment.
        self.provider.payment["id"] = f"provider-{other}"
        original = deepcopy(next(iter(self.provider.refunds.values())))
        self.provider.list_refunds = AsyncMock(return_value=[])
        self.provider.create_refund = AsyncMock(return_value={
            **original, "payment_id": f"provider-{other}"})
        self.assertEqual((await self.refund(other)).status, 503)
        self.assertEqual((await self.repository.finance_order(202, other))
                         ["payment_status"], "refund_pending")
        self.assertEqual((await self.totals()).refunds, 1550000)

    async def test_source_shop_change_and_incomplete_list_do_not_send_post(self):
        order_id = await self.order(paid=True)
        with patch.object(self.provider, "list_refunds", side_effect=ProviderError):
            body = await (await self.refund(order_id)).json()
            self.assertEqual(body["state"], "error")
        self.provider.shop_id = "new-shop"
        body = await (await self.refund(order_id)).json()
        self.assertEqual(body["state"], "error")
        self.assertEqual(self.provider.calls, [])

    async def test_unresolved_first_page_does_not_starve_later_refunds(self):
        first = await self.order(paid=True)
        # A realistic persisted queue larger than one worker batch, without 51 Telegram roundtrips.
        async with connect(self.path) as db:
            for index in range(2, 52):
                await db.execute(
                    "INSERT INTO orders (user_id, recipient_name, total_kopecks, checkout_key, payment_status) "
                    "SELECT user_id, recipient_name, total_kopecks, ?, 'paid' FROM orders WHERE id = ?",
                    (f"queue-checkout-{index}", first))
                await db.execute(
                    "INSERT INTO payments (id, payload, order_id, user_id, expected_amount, currency, "
                    "state, succeeded_at, telegram_charge_id, provider_charge_id) "
                    "SELECT ?, ?, ?, user_id, expected_amount, currency, state, succeeded_at, ?, ? "
                    "FROM payments WHERE order_id = ?",
                    (f"queue-{index}", f"queue-payload-{index}", index,
                     f"queue-telegram-{index}", f"queue-provider-{index}", first))
                await db.execute(
                    "INSERT INTO order_items (order_id, product_id, product_name, unit_cost_kopecks, "
                    "volume_ml, price_kopecks, quantity) SELECT ?, product_id, product_name, "
                    "unit_cost_kopecks, volume_ml, price_kopecks, quantity FROM order_items WHERE order_id = ?",
                    (index, first))
                await db.execute(
                    "INSERT INTO financial_operations (type, amount_kopecks, occurred_at, order_id, "
                    "payment_id, external_event_id, source) SELECT 'receipt', expected_amount, succeeded_at, "
                    "order_id, id, telegram_charge_id, 'telegram' FROM payments WHERE order_id = ?", (index,))
            await db.commit()
        for order_id in range(1, 52):
            await self.repository.prepare_refund(202, order_id, self.provider.shop_id, NOW)
        first_batch = await self.repository.unfinished_refunds()
        self.assertEqual(len(first_batch), 50)
        for order_id in first_batch:
            row = await self.repository.refund_for_order(order_id)
            token = await self.repository.claim_refund(row["id"], NOW)
            await self.repository.apply_refund(row["id"], token, "error", NOW, code="provider")
        self.assertEqual((await self.repository.unfinished_refunds())[0], 51)

    async def test_background_worker_retries_transient_queue_read_failure(self):
        service = AsyncMock()
        service.reconcile_pending.side_effect = [sqlite3.OperationalError("sensitive"), None]
        pause = AsyncMock(side_effect=[None, asyncio.CancelledError])
        with patch("scentory.refunds.asyncio.sleep", pause):
            with self.assertLogs("scentory", level="WARNING") as logs:
                with self.assertRaises(asyncio.CancelledError):
                    await refund_worker(service)
        self.assertEqual(service.reconcile_pending.await_count, 2)
        self.assertNotIn("sensitive", " ".join(logs.output))
