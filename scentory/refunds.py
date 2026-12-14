"""Full test refunds: durable intent before network, recover by ID/list or same key."""

import asyncio
import logging
import sqlite3
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from scentory.database.refunds import RefundError, public_refund
from scentory.yookassa import ProviderError, ProviderMismatch, matches_amount

logger = logging.getLogger("scentory")


def validate_payment(payment, row, shop_id):
    if (not isinstance(payment, dict) or payment.get("id") != row["provider_payment_id"]
            or payment.get("test") is not True or payment.get("status") != "succeeded"
            or not isinstance(payment.get("recipient"), dict)
            or payment["recipient"].get("account_id") != shop_id
            or not matches_amount(payment.get("amount"), row["amount_kopecks"])):
        raise ProviderMismatch()


def validate_refund(value, row, expected_id=None):
    if (not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]
            or (expected_id is not None and value["id"] != expected_id)
            or value.get("payment_id") != row["provider_payment_id"]
            or not matches_amount(value.get("amount"), row["amount_kopecks"])
            or value.get("status") not in ("pending", "succeeded", "canceled")):
        raise ProviderMismatch()


class RefundService:
    def __init__(self, repository, provider, *, clock=None):
        self.repository = repository
        self.provider = provider
        self.clock = clock or (lambda: datetime.now(UTC))

    async def start(self, manager_id, order_id, data):
        self.repository._require_admin(manager_id)
        if (not isinstance(data, dict) or data.get("confirmed") is not True
                or set(data) - {"confirmed", "retry_of"}):
            raise RefundError("Подтвердите полный возврат всех товаров. Сумма задаётся сервером.")
        row = await self.repository.prepare_refund(
            manager_id, order_id, self.provider.shop_id, self.clock(), data.get("retry_of"))
        # A repeated click after cancellation only reads the old result. A new explicit
        # attempt carries the ID of the canceled request the manager actually saw.
        if row["state"] not in ("canceled", "succeeded"):
            await self.reconcile(order_id)
        return public_refund(await self.repository.refund_for_order(order_id))

    async def refresh(self, manager_id, order_id):
        self.repository._require_admin(manager_id)
        await self.reconcile(order_id)
        return public_refund(await self.repository.refund_for_order(order_id))

    async def reconcile(self, order_id):
        row = await self.repository.refund_for_order(order_id)
        if row is None or row["state"] in ("succeeded", "canceled"):
            return
        token = await self.repository.claim_refund(row["id"], self.clock(), self.provider.shop_id)
        if token is None:
            return
        row = await self.repository.refund_for_order(order_id)
        try:
            # Bounds every sequence below the durable lease; no SQLite transaction
            # spans any provider call, including pagination and timeouts.
            async with asyncio.timeout(45):
                value = await self._resolve(row, token)
            if value is not None:
                await self.repository.apply_refund(
                    row["id"], token, value["status"], self.clock(), refund_id=value["id"])
        except ProviderMismatch:
            current = await self.repository.refund_for_order(order_id)
            await self.repository.apply_refund(
                row["id"], token, "unknown" if current["first_post_at"] else "error",
                self.clock(), code="mismatch")
        except (ProviderError, TimeoutError):
            # POST may have committed at the provider; never turn a timeout into canceled.
            current = await self.repository.refund_for_order(order_id)
            await self.repository.apply_refund(
                row["id"], token, "unknown" if current["first_post_at"] else "error",
                self.clock(), code="provider")

    async def _resolve(self, row, token):
        if row["shop_id"] != self.provider.shop_id:
            raise ProviderMismatch()
        payment = await self.provider.get_payment(row["provider_payment_id"])
        validate_payment(payment, row, self.provider.shop_id)
        if row["provider_refund_id"]:
            value = await self.provider.get_refund(row["provider_refund_id"])
            validate_refund(value, row, row["provider_refund_id"])
            return value
        refunds = await self.provider.list_refunds(row["provider_payment_id"])
        live = []
        for value in refunds:
            validate_refund(value, row)
            if value["status"] != "canceled":
                live.append(value)
        if len(live) > 1:
            raise ProviderMismatch()
        if live:
            # Lost POST response, restart, or a refund made in the provider cabinet:
            # adopt the verified full refund, never send another request.
            value = await self.provider.get_refund(live[0]["id"])
            validate_refund(value, row, live[0]["id"])
            return value
        if row["first_post_at"]:
            first = datetime.fromisoformat(row["first_post_at"].replace("Z", "+00:00"))
            # Leave a minute for transport/clock boundaries inside the provider's 24h.
            if self.clock() - first >= timedelta(hours=24, minutes=-1):
                await self.repository.apply_refund(
                    row["id"], token, "unknown", self.clock(), code="manual")
                return None
        elif (payment.get("refundable") is not True or ("refunded_amount" in payment
                and not matches_amount(payment["refunded_amount"], 0))):
            await self.repository.apply_refund(
                row["id"], token, "error", self.clock(), code="not_refundable")
            return None
        if not await self.repository.mark_refund_post(row["id"], token, self.clock()):
            return None
        value = await self.provider.create_refund(
            row["provider_payment_id"], row["amount_kopecks"], row["idempotency_key"])
        validate_refund(value, row)
        return value

    async def reconcile_pending(self):
        for order_id in await self.repository.unfinished_refunds(self.clock()):
            try:
                await self.reconcile(order_id)
            except Exception as error:
                logger.error("Ошибка сверки возврата (%s).", type(error).__name__)


async def refund_worker(service):
    while True:
        try:
            await service.reconcile_pending()
        except (sqlite3.Error, OSError):
            logger.warning("Не удалось прочитать очередь возвратов; будет повтор.")
        await asyncio.sleep(30)


def refund_lifecycle(service):
    async def lifecycle(app):
        task = asyncio.create_task(refund_worker(service))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    return lifecycle
