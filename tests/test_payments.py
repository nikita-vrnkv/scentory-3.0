import asyncio
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import support
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import AnswerCallbackQuery, AnswerPreCheckoutQuery, SendInvoice
from aiogram.types import Message, Update

from scentory.config import ConfigurationError, Settings
from scentory.database.connection import connect, initialize_database
from scentory.database.repository import Repository
from scentory.finance import current_month


class PaymentRoutingTests(support.BotTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.receive_stock(2, 2)
        self.dispatcher.workflow_data["settings"] = self.dispatcher.workflow_data[
            "settings"
        ].__class__(support.TEST_TOKEN, frozenset({202}), self.path, "123:TEST:synthetic")
        await self.send()
        await self.repository.add_to_cart(101, 2)
        key = await self.repository.begin_checkout(101)
        await self.repository.prepare_checkout(101, "Покупатель")
        self.order_id = await self.repository.confirm_checkout(101, key)
        self.sent_invoices = []

        async def transport(bot, method, **kwargs):
            if isinstance(method, SendInvoice):
                self.sent_invoices.append(method)
                return Message.model_validate(
                    {
                        "message_id": 500,
                        "date": 1,
                        "chat": {"id": method.chat_id, "type": "private"},
                    }
                )
            return True

        self.bot.session.side_effect = transport

    async def invoice(self):
        await self.send(f"pay:{self.order_id}")
        return self.sent_invoices[-1]

    async def payment_event(self, invoice, *, checkout=False, user_id=101, when=None, **changes):
        payment = {
            "currency": "RUB",
            "total_amount": invoice.prices[0].amount,
            "invoice_payload": invoice.payload,
        }
        user = {"id": user_id, "first_name": "Тест", "is_bot": False}
        if checkout:
            payment.update(id="pre", **{"from": user})
            payload = {"pre_checkout_query": payment}
        else:
            payment.update(
                telegram_payment_charge_id="telegram-1", provider_payment_charge_id="provider-1"
            )
            payload = {
                "message": {
                    "message_id": 10,
                    "date": when or datetime.now(UTC),
                    "chat": {"id": user_id, "type": "private"},
                    "from": user,
                    "successful_payment": payment,
                }
            }
        payment.update(changes)
        self.bot.session.reset_mock()
        await self.dispatcher.feed_update(
            self.bot, Update.model_validate({"update_id": 10, **payload})
        )
        return [c.args[1] for c in self.bot.session.call_args_list]

    async def counts(self):
        async with connect(self.path) as db:
            result = []
            for table in ("payments", "financial_operations", "notification_jobs"):
                async with db.execute(f"SELECT COUNT(*) FROM {table}") as cursor:
                    result.append((await cursor.fetchone())[0])
            return result

    async def test_invoice_uses_snapshot_and_reuses_attempt_without_receipt(self):
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE products SET price_kopecks = 1, unit_cost_kopecks = 1 WHERE id = 2"
            )
            await db.commit()
        first, second = await self.invoice(), await self.invoice()
        self.assertEqual(first.payload, second.payload)
        self.assertEqual(first.prices[0].amount, 1550000)
        self.assertEqual(first.currency, "RUB")
        self.assertEqual(first.chat_id, 101)
        self.assertTrue(first.start_parameter)
        self.assertIn("Тестовая ЮKassa", first.description)
        self.assertEqual(await self.counts(), [1, 0, 0])
        self.assertEqual(
            (await self.repository.get_order(101, self.order_id))["payment_status"], "pending"
        )

    async def test_precheckout_checks_payload_owner_amount_currency_and_cancelled_order(self):
        invoice = await self.invoice()
        calls = await self.payment_event(invoice, checkout=True)
        self.assertIsInstance(calls[-1], AnswerPreCheckoutQuery)
        self.assertTrue(calls[-1].ok)
        for changes in (
            {"user_id": 303},
            {"total_amount": 1},
            {"currency": "USD"},
            {"invoice_payload": "fake"},
        ):
            self.assertFalse((await self.payment_event(invoice, checkout=True, **changes))[-1].ok)
        await self.repository.admin_set_status(202, self.order_id, "Отменён", "Новый")
        self.assertFalse((await self.payment_event(invoice, checkout=True))[-1].ok)
        self.assertEqual(await self.counts(), [1, 0, 0])

    async def test_success_is_atomic_idempotent_and_survives_restart(self):
        invoice = await self.invoice()
        calls = await self.payment_event(invoice)
        self.assertIn(f"Заказ №{self.order_id}", calls[-1].text)
        self.assertIn("Оплачен", calls[-1].text)
        await self.payment_event(invoice)
        await initialize_database(self.path)
        self.assertEqual(await self.counts(), [1, 1, 1])
        order = await Repository(self.path).get_order(101, self.order_id)
        self.assertEqual(order["payment_status"], "paid")
        self.assertIn("provider-1", (await self.send(f"order:{self.order_id}"))[-1].text)
        summary = (await self.send(text="/summary", user_id=202))[-1].text
        self.assertIn("15 500 ₽", summary)
        self.assertIn("10 300 ₽", summary)
        self.assertIn("5 200 ₽", summary)
        self.assertIn("только менеджеру", (await self.send(text="/summary"))[-1].text)

    async def test_success_rejects_tampering_and_conflicting_duplicates(self):
        invoice = await self.invoice()
        for changes in (
            {"user_id": 303},
            {"total_amount": 1},
            {"currency": "USD"},
            {"invoice_payload": "fake"},
            {"provider_payment_charge_id": ""},
        ):
            calls = await self.payment_event(invoice, **changes)
            self.assertIn("не подтверждена", calls[-1].text)
            self.assertEqual(await self.counts(), [1, 0, 0])
        await self.payment_event(invoice)
        for changes in (
            {"total_amount": 1},
            {"telegram_payment_charge_id": "different"},
            {"provider_payment_charge_id": "different"},
        ):
            self.assertIn(
                "не подтверждена", (await self.payment_event(invoice, **changes))[-1].text
            )
        self.assertEqual(await self.counts(), [1, 1, 1])

    async def test_concurrent_success_and_invoice_clicks_do_not_duplicate(self):
        await asyncio.gather(self.send(f"pay:{self.order_id}"), self.send(f"pay:{self.order_id}"))
        self.assertEqual(len(self.sent_invoices), 1)
        first = self.sent_invoices[0]
        await asyncio.gather(*(self.payment_event(first) for _ in range(3)))
        self.assertEqual(await self.counts(), [1, 1, 1])

    async def test_write_failure_rolls_back_success_receipt_and_job(self):
        invoice = await self.invoice()
        async with connect(self.path) as db:
            await db.execute(
                "CREATE TRIGGER fail_job BEFORE INSERT ON notification_jobs BEGIN SELECT RAISE(ABORT, 'test'); END"
            )
            await db.commit()
        await self.payment_event(invoice)
        self.assertEqual(await self.counts(), [1, 0, 0])
        self.assertEqual(
            (await self.repository.get_order(101, self.order_id))["payment_status"], "pending"
        )
        async with connect(self.path) as db:
            await db.execute("DROP TRIGGER fail_job")
            await db.commit()
        await self.payment_event(invoice)
        self.assertEqual(await self.counts(), [1, 1, 1])

    async def test_late_success_is_recorded_and_refunded_status_is_not_reset(self):
        invoice = await self.invoice()
        await self.repository.admin_set_status(202, self.order_id, "Отменён", "Новый")
        await self.payment_event(invoice)
        order = await self.repository.get_order(101, self.order_id)
        self.assertEqual((order["status"], order["payment_status"]), ("Отменён", "refund_pending"))
        self.assertEqual(order["sale_state"], "payment_conflict")
        self.assertEqual(order["reservation"]["release_reason"], "manager_cancelled")
        self.assertEqual(order["refund"]["kind"], "late_payment")
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE orders SET payment_status = 'refunded' WHERE id = ?", (self.order_id,)
            )
            await db.commit()
        await self.payment_event(invoice)
        self.assertEqual(
            (await self.repository.get_order(101, self.order_id))["payment_status"], "refunded"
        )
        self.assertEqual(await self.counts(), [1, 1, 1])

    async def test_owner_only_invoice_and_retry_after_definite_send_failure(self):
        self.assertIn("недоступен", (await self.send(f"pay:{self.order_id}", user_id=303))[-1].text)
        self.assertEqual(await self.counts(), [0, 0, 0])
        original = self.bot.session.side_effect

        async def fail_invoice(bot, method, **kwargs):
            if isinstance(method, SendInvoice):
                raise TelegramBadRequest(method=method, message="invalid test configuration")
            return True

        self.bot.session.side_effect = fail_invoice
        calls = await self.send(f"pay:{self.order_id}")
        self.assertIn("Заказ сохранён", calls[-1].text)
        self.bot.session.side_effect = original
        self.assertEqual(await self.counts(), [1, 0, 0])
        await self.invoice()
        self.assertEqual(await self.counts(), [1, 0, 0])

    async def test_repeat_and_restart_reuse_one_physical_invoice(self):
        await self.invoice()
        calls = await self.send(f"pay:{self.order_id}")
        self.assertIn("уже отправлен", calls[-1].text)
        self.assertEqual(calls[-1].reply_parameters.message_id, 500)
        self.dispatcher.workflow_data["repository"] = Repository(self.path, frozenset({202}))
        await self.send(f"pay:{self.order_id}")
        self.assertEqual(len(self.sent_invoices), 1)
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT invoice_state, invoice_message_id FROM payments"
            ) as cursor:
                row = await cursor.fetchone()
        self.assertEqual(tuple(row), ("sent", 500))

    async def test_ambiguous_network_failure_does_not_resend_invoice(self):
        original = self.bot.session.side_effect

        async def ambiguous(bot, method, **kwargs):
            if isinstance(method, SendInvoice):
                await original(bot, method, **kwargs)
                raise TelegramNetworkError(method=method, message="timeout after delivery")
            return True

        self.bot.session.side_effect = ambiguous
        calls = await self.send(f"pay:{self.order_id}")
        self.assertIn("Не удалось установить", calls[-1].text)
        self.bot.session.side_effect = original
        self.dispatcher.workflow_data["repository"] = Repository(self.path, frozenset({202}))
        calls = await self.send(f"pay:{self.order_id}")
        self.assertIn("Не удалось установить", calls[-1].text)
        self.assertEqual(len(self.sent_invoices), 1)
        self.assertEqual(await self.counts(), [1, 0, 0])
        # Если Telegram всё же доставил исходный счёт, он продолжает работать.
        invoice = self.sent_invoices[0]
        self.assertTrue((await self.payment_event(invoice, checkout=True))[-1].ok)
        await self.payment_event(invoice)
        self.assertEqual(await self.counts(), [1, 1, 1])

    async def test_interrupted_invoice_send_stays_reserved_after_restart(self):
        original = self.bot.session.side_effect

        async def interrupted(bot, method, **kwargs):
            result = await original(bot, method, **kwargs)
            if isinstance(method, SendInvoice):
                raise asyncio.CancelledError
            return result

        self.bot.session.side_effect = interrupted
        with self.assertRaises(asyncio.CancelledError):
            await self.send(f"pay:{self.order_id}")
        self.bot.session.side_effect = original
        self.dispatcher.workflow_data["repository"] = Repository(self.path, frozenset({202}))
        calls = await self.send(f"pay:{self.order_id}")
        self.assertIn("Не удалось установить", calls[-1].text)
        self.assertEqual(len(self.sent_invoices), 1)
        self.assertEqual(await self.counts(), [1, 0, 0])

    async def test_failed_callback_answer_does_not_reserve_unsent_invoice(self):
        original = self.bot.session.side_effect

        async def expired_callback(bot, method, **kwargs):
            if isinstance(method, AnswerCallbackQuery):
                raise TelegramBadRequest(method=method, message="query is too old")
            return await original(bot, method, **kwargs)

        self.bot.session.side_effect = expired_callback
        await self.send(f"pay:{self.order_id}")
        self.assertEqual(await self.counts(), [0, 0, 0])
        self.assertEqual(self.sent_invoices, [])
        self.bot.session.side_effect = original
        self.dispatcher.workflow_data["repository"] = Repository(self.path, frozenset({202}))
        await self.invoice()
        self.assertEqual(len(self.sent_invoices), 1)
        self.assertEqual(await self.counts(), [1, 0, 0])

    async def test_external_ids_cannot_be_reused_for_another_order(self):
        await self.receive_stock(3, 1)
        first = await self.invoice()
        await self.payment_event(first)
        await self.repository.add_to_cart(101, 3)
        key = await self.repository.begin_checkout(101)
        await self.repository.prepare_checkout(101, "Другой заказ")
        self.order_id = await self.repository.confirm_checkout(101, key)
        second = await self.invoice()
        for changes in (
            {},
            {"telegram_payment_charge_id": "telegram-2"},
            {"provider_payment_charge_id": "provider-2"},
        ):
            calls = await self.payment_event(second, **changes)
            self.assertIn("не подтверждена", calls[-1].text)
        self.assertEqual(await self.counts(), [2, 1, 1])
        self.assertEqual(
            (await self.repository.get_order(101, self.order_id))["payment_status"], "pending"
        )
        await self.payment_event(
            second, telegram_payment_charge_id="telegram-2", provider_payment_charge_id="provider-2"
        )
        self.assertEqual(await self.counts(), [2, 2, 2])

    async def test_unconfigured_payments_and_private_chats(self):
        self.dispatcher.workflow_data["settings"] = Settings(
            support.TEST_TOKEN, frozenset({202}), self.path
        )
        self.assertIn("не настроена", (await self.send(f"pay:{self.order_id}"))[-1].text)
        self.assertEqual(await self.counts(), [0, 0, 0])
        self.bot.session.reset_mock()
        for text in ("/summary",):
            update = Update.model_validate(
                {
                    "update_id": 200,
                    "message": {
                        "message_id": 1,
                        "date": 1,
                        "from": {"id": 202, "first_name": "Manager", "is_bot": False},
                        "chat": {"id": -10, "type": "group", "title": "Group"},
                        "text": text,
                        "entities": [{"type": "bot_command", "offset": 0, "length": len(text)}],
                    },
                }
            )
            await self.dispatcher.feed_update(self.bot, update)
        self.bot.session.assert_not_called()

    async def test_precheckout_timeout_returns_refusal(self):
        invoice = await self.invoice()
        with patch.object(
            self.repository, "check_precheckout", new_callable=AsyncMock, side_effect=TimeoutError
        ):
            calls = await self.payment_event(invoice, checkout=True)
        self.assertFalse(calls[-1].ok)
        self.assertEqual(await self.counts(), [1, 0, 0])

    async def test_summary_exact_kopecks_and_invalid_period(self):
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE orders SET total_kopecks = 1550001 WHERE id = ?", (self.order_id,)
            )
            await db.execute(
                "UPDATE order_items SET price_kopecks = 1550001, unit_cost_kopecks = 1030002 WHERE order_id = ?",
                (self.order_id,),
            )
            await db.commit()
        invoice = await self.invoice()
        self.assertEqual(invoice.prices[0].amount, 1550001)
        await self.payment_event(invoice)
        text = (await self.send(text="/summary", user_id=202))[-1].text
        self.assertIn("15 500,01 ₽", text)
        self.assertIn("5 199,99 ₽", text)
        for start, end in (
            (date(2026, 10, 2), date(2026, 10, 1)),
            ("2026-10-01", date(2026, 10, 2)),
            (date.max, date.max),
        ):
            with self.assertRaises(ValueError):
                await self.repository.financial_summary(202, start, end)

    async def test_snapshot_cost_survives_catalog_edit_and_uses_payment_date(self):
        invoice = await self.invoice()
        async with connect(self.path) as db:
            await db.execute("UPDATE products SET unit_cost_kopecks = 1 WHERE id = 2")
            await db.commit()
        await self.payment_event(invoice)
        text = (await self.send(text="/summary", user_id=202))[-1].text
        self.assertIn("10 300 ₽", text)
        self.assertIn("5 200 ₽", text)

    async def test_moscow_month_boundaries_and_duplicate_event_date(self):
        invoice = await self.invoice()
        await self.payment_event(invoice, when=datetime(2026, 9, 30, 21, tzinfo=UTC))
        await self.payment_event(invoice, when=datetime(2026, 11, 1, tzinfo=UTC))
        september = await self.repository.financial_summary(
            202, date(2026, 9, 1), date(2026, 9, 30)
        )
        october = await self.repository.financial_summary(
            202, date(2026, 10, 1), date(2026, 10, 31)
        )
        november = await self.repository.financial_summary(
            202, date(2026, 11, 1), date(2026, 11, 30)
        )
        self.assertEqual(september.receipts, 0)
        self.assertEqual(
            (october.receipts, october.cost_of_sales, october.result), (1550000, 1030000, 520000)
        )
        self.assertEqual(november.receipts, 0)
        with self.assertRaises(PermissionError):
            await self.repository.financial_summary(101, date(2026, 10, 1), date(2026, 10, 31))

    async def test_paid_order_requires_refund_for_cancellation_and_unpaid_cannot_be_issued(self):
        calls = await self.send(f"admin:status:{self.order_id}:0:3", user_id=202)
        self.assertIn("оплачен", calls[-1].text)
        invoice = await self.invoice()
        await self.payment_event(invoice)
        calls = await self.send(f"admin:status:{self.order_id}:0:4", user_id=202)
        self.assertIn("возврат", calls[-1].text)
        await self.send(f"admin:status:{self.order_id}:0:3", user_id=202)
        self.assertEqual((await self.repository.get_order(101, self.order_id))["status"], "Выдан")

    async def test_notification_retries_after_restart_without_new_financial_operation(self):
        from scentory.notifications import deliver_notifications

        invoice = await self.invoice()
        await self.payment_event(invoice)
        from aiogram.methods import SendMessage

        self.bot.session.side_effect = TelegramNetworkError(method=SendMessage, message="temporary")
        await deliver_notifications(self.bot, self.repository)
        self.bot.session.side_effect = None
        restarted = Repository(self.path, frozenset({202}))
        await deliver_notifications(self.bot, restarted, now=datetime(2099, 1, 1, tzinfo=UTC))
        call = self.bot.session.call_args.args[1]
        self.assertEqual(call.chat_id, 202)
        self.assertIn("provider-1", call.text)
        self.assertIn("15 500 ₽", call.text)
        self.bot.session.reset_mock()
        await deliver_notifications(self.bot, restarted, now=datetime(2099, 1, 2, tzinfo=UTC))
        self.bot.session.assert_not_called()
        self.assertEqual(await self.counts(), [1, 1, 1])

    async def test_initialization_upgrades_01_database_preserving_order_and_items(self):
        legacy = self.path.parent / "legacy.sqlite3"
        schema = (
            Path(__file__).resolve().parent.parent / "scentory" / "database" / "schema.sql"
        ).read_text(encoding="utf-8")
        schema = schema.replace(
            "CHECK (payment_status IN ('pending', 'paid', 'refund_pending', 'refunded'))",
            "CHECK (payment_status = 'pending')",
        )
        async with connect(legacy) as db:
            await db.executescript(schema)
            await db.execute("INSERT INTO users (id, telegram_id) VALUES (1, 101)")
            await db.execute(
                "INSERT INTO products (id, seed_key, name, description, volume_ml, price_kopecks, unit_cost_kopecks) VALUES (1, 'PRF-0002', 'Dior', 'Test', 100, 1550000, 1030000)"
            )
            await db.execute(
                "INSERT INTO orders (id, user_id, recipient_name, total_kopecks, checkout_key) VALUES (7, 1, 'Test', 1550000, 'legacy-key')"
            )
            await db.execute(
                "INSERT INTO order_items (order_id, product_id, product_name, volume_ml, price_kopecks, unit_cost_kopecks, quantity) VALUES (7, 1, 'Dior', 100, 1550000, 1030000, 1)"
            )
            await db.commit()
        await initialize_database(legacy)
        await initialize_database(legacy)
        self.dispatcher.workflow_data["repository"] = Repository(legacy, frozenset({202}))
        self.order_id = 7
        calls = await self.send(f"pay:{self.order_id}")
        self.assertIn("Старый счёт закрыт", calls[-1].text)
        self.assertEqual(self.sent_invoices, [])
        order = await self.dispatcher.workflow_data["repository"].get_order(101, 7)
        self.assertEqual(order["payment_status"], "pending")
        self.assertEqual(order["sale_state"], "legacy_closed")
        self.assertEqual(order["items"][0]["unit_cost_kopecks"], 1030000)
        self.assertEqual(order["checkout_key"], "legacy-key")


class PaymentConfigurationTests(support.unittest.TestCase):
    def test_only_test_provider_token_is_accepted_and_secret_is_redacted(self):
        for token in ("123:LIVE:synthetic", "synthetic-secret", "123:TEST:"):
            with self.assertRaises(ConfigurationError) as caught:
                Settings(support.TEST_TOKEN, frozenset(), Path("unused"), token)
            self.assertNotIn(token, str(caught.exception))
        settings = Settings(support.TEST_TOKEN, frozenset(), Path("unused"), "123:TEST:synthetic")
        self.assertNotIn("synthetic", repr(settings))

    def test_current_month_uses_moscow_not_utc(self):
        self.assertEqual(
            current_month(datetime(2026, 9, 30, 21, tzinfo=UTC)),
            (date(2026, 10, 1), date(2026, 10, 1)),
        )
