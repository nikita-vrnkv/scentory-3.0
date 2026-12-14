"""Durable refund intent, database lease and atomic financial confirmation."""

import uuid
from datetime import UTC, datetime, timedelta

from scentory.database.connection import connect
from scentory.database.finance_views import positive_id

REFUND_LABELS = {
    "queued": "Ожидает отправки возврата",
    "sending": "Ожидает ответа ЮKassa",
    "pending": "Возврат обрабатывается ЮKassa",
    "succeeded": "Возврат подтверждён",
    "canceled": "Возврат отменён ЮKassa; деньги не возвращены",
    "unknown": "Исход возврата неизвестен; требуется сверка",
    "error": "Ошибка проверки или запроса возврата; деньги не учтены как возвращённые",
}
REFUND_MESSAGES = {
    "provider": "ЮKassa недоступна или отклонила запрос. Обновите карточку для сверки.",
    "mismatch": "Данные ЮKassa не совпали с заказом. Требуется проверка менеджера.",
    "manual": "Не получен ID возврата, срок безопасного повтора истёк. Проверьте возвраты "
              "в личном кабинете тестового магазина ЮKassa и обратитесь к ответственному "
              "за интеграцию. Новый запрос автоматически не отправляется.",
    "not_refundable": "ЮKassa не разрешает полный возврат. Проверьте платёж и возвраты в её кабинете.",
}


class RefundError(ValueError):
    pass


def timestamp(value):
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def retry_seconds(state, attempts, code):
    if code == 'manual':
        return 86400
    if state in ('error', 'unknown'):
        return min(1800, 30 * 2 ** min(max(attempts - 1, 0), 6))
    return 30


def public_refund(row):
    if row is None:
        return None
    return {**{key: row[key] for key in (
        "id", "order_id", "amount_kopecks", "currency", "author_id", "created_at",
        "state", "provider_refund_id", "succeeded_at", "kind", "reason", "attempts",
        "next_attempt_at")},
        "stock_restored": bool(row["stock_restored"]),
        "label": REFUND_LABELS[row["state"]],
        "message": REFUND_MESSAGES.get(row["message_code"], "") or (
            "Системное задание сохранено. Для отправки нужны настройки API тестового магазина."
            if row["kind"] == "late_payment" and not row["shop_id"] else "")}


async def latest_refund(db, order_id):
    async with db.execute(
        "SELECT r.*, EXISTS (SELECT 1 FROM inventory_movements m "
        "WHERE m.refund_request_id=r.id AND m.type='refund') AS stock_restored "
        "FROM refund_requests r WHERE order_id = ? ORDER BY id DESC LIMIT 1", (order_id,)
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def queue_late_refund(db, payment, shop_id, now, reason):
    """Use the payment transaction, with a stable system key and no network/manager."""
    await db.execute(
        "INSERT INTO refund_requests (order_id,payment_id,provider_payment_id,shop_id,"
        "amount_kopecks,currency,author_id,idempotency_key,created_at,state,kind,reason,next_attempt_at) "
        "VALUES (?,?,?,?,?,'RUB',NULL,?,?,'queued','late_payment',?,?)",
        (payment["order_id"], payment["id"], payment["provider_charge_id"], shop_id,
         payment["expected_amount"], f"late-payment:{payment['id']}", timestamp(now), reason,
         timestamp(now)))


async def restore_sale_stock(db, refund, occurred_at):
    """The caller commits stock, journal, refund state and money together."""
    if refund["kind"] != "sale":
        return
    async with db.execute(
        "SELECT accepted_sale FROM order_settlements WHERE order_id=?", (refund["order_id"],)
    ) as cursor:
        sale = await cursor.fetchone()
    if sale is None or not sale["accepted_sale"]:
        raise RefundError("Восстановление товара требует принятой продажи.")
    async with db.execute(
        "SELECT i.product_id,i.quantity,r.id AS reservation_id FROM order_items i "
        "LEFT JOIN reservations r ON r.order_id=i.order_id "
        "WHERE i.order_id=? ORDER BY i.product_id", (refund["order_id"],)
    ) as cursor:
        items = await cursor.fetchall()
    for item in items:
        await db.execute("UPDATE inventory_balances SET on_hand=on_hand+? WHERE product_id=?",
                         (item["quantity"], item["product_id"]))
        await db.execute(
            "INSERT INTO inventory_movements (type,product_id,delta_on_hand,delta_reserved,"
            "occurred_at,author_id,operation_key,order_id,reservation_id,payment_id,refund_request_id) "
            "VALUES ('refund',?,?,0,?,?,?,?,?,?,?)",
            (item["product_id"], item["quantity"], occurred_at, refund["author_id"],
             f"sale-refund:order:{refund['order_id']}:product:{item['product_id']}",
             refund["order_id"], item["reservation_id"], refund["payment_id"], refund["id"]))


class RefundRepository:
    async def prepare_refund(self, manager_id, order_id, shop_id, now, retry_of=None):
        self._require_admin(manager_id)
        positive_id(order_id)
        if retry_of is not None:
            positive_id(retry_of)
        async with connect(self.path) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                row = await latest_refund(db, order_id)
                if row and (row["state"] != "canceled" or retry_of != row["id"]):
                    return row
                async with db.execute(
                    "SELECT p.*, o.total_kopecks, o.payment_status FROM payments p "
                    "JOIN orders o ON o.id = p.order_id WHERE p.order_id = ?", (order_id,)
                ) as cursor:
                    payment = await cursor.fetchone()
                if (payment is None or payment["state"] != "succeeded"
                        or payment["payment_status"] == "refunded"
                        or payment["expected_amount"] != payment["total_kopecks"]):
                    raise RefundError("Нужен полностью оплаченный заказ без успешного возврата.")
                await db.execute(
                    "INSERT INTO refund_requests (order_id, payment_id, provider_payment_id, shop_id, "
                    "amount_kopecks, currency, author_id, idempotency_key, created_at, state,kind,reason) "
                    "VALUES (?, ?, ?, ?, ?, 'RUB', ?, ?, ?, 'queued',?,?)",
                    (order_id, payment["id"], payment["provider_charge_id"], shop_id,
                     payment["expected_amount"], None if row and row["kind"] == "late_payment"
                     else manager_id, str(uuid.uuid4()), timestamp(now),
                     row["kind"] if row else "sale", row["reason"] if row else None),
                )
                await db.execute("UPDATE orders SET payment_status = 'refund_pending' WHERE id = ?",
                                 (order_id,))
                row = await latest_refund(db, order_id)
                await db.commit()
                return row
            except BaseException:
                await db.rollback()
                raise

    async def claim_refund(self, request_id, now, shop_id=None):
        token = uuid.uuid4().hex
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "UPDATE refund_requests SET lease_token = ?, lease_until = ?, last_checked_at = ?, "
                "attempts=attempts+1,shop_id=CASE WHEN shop_id='' AND kind='late_payment' "
                "THEN COALESCE(?,shop_id) ELSE shop_id END "
                "WHERE id = ? AND state NOT IN ('succeeded', 'canceled') "
                "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                "AND (lease_until IS NULL OR lease_until <= ?)",
                (token, timestamp(now + timedelta(minutes=2)), timestamp(now), shop_id,
                 request_id, timestamp(now), timestamp(now)),
            ) as cursor:
                claimed = cursor.rowcount == 1
            await db.commit()
        return token if claimed else None

    async def mark_refund_post(self, request_id, token, now):
        async with connect(self.path) as db:
            async with db.execute(
                "UPDATE refund_requests SET first_post_at = COALESCE(first_post_at, ?), "
                "state = 'sending' WHERE id = ? AND lease_token = ? "
                "AND state NOT IN ('succeeded', 'canceled')",
                (timestamp(now), request_id, token),
            ) as cursor:
                changed = cursor.rowcount == 1
            await db.commit()
            return changed

    async def apply_refund(self, request_id, token, state, now, *, refund_id=None, code=None):
        async with connect(self.path) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                async with db.execute("SELECT * FROM refund_requests WHERE id = ?", (request_id,)) as c:
                    row = await c.fetchone()
                if row["lease_token"] != token or row["state"] in ("succeeded", "canceled"):
                    return
                await db.execute(
                    "UPDATE refund_requests SET state = ?, provider_refund_id = "
                    "COALESCE(provider_refund_id, ?), succeeded_at = ?, message_code = ?, "
                    "lease_token = NULL, lease_until = NULL,next_attempt_at=? WHERE id = ?",
                    (state, refund_id, timestamp(now) if state == "succeeded" else None,
                     code, None if state in ("succeeded", "canceled") else
                     timestamp(now + timedelta(seconds=retry_seconds(
                         state, row['attempts'], code))), request_id),
                )
                if state == "succeeded":
                    await db.execute(
                        "INSERT INTO financial_operations (type, amount_kopecks, occurred_at, "
                        "order_id, payment_id, refund_request_id, external_event_id, source) "
                        "VALUES ('refund', ?, ?, ?, ?, ?, ?, 'yookassa')",
                        (row["amount_kopecks"], timestamp(now), row["order_id"], row["payment_id"],
                         request_id, refund_id),
                    )
                    await db.execute("UPDATE orders SET payment_status = 'refunded' WHERE id = ?",
                                     (row["order_id"],))
                    await restore_sale_stock(db, row, timestamp(now))
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    async def refund_for_order(self, order_id):
        async with connect(self.path) as db:
            return await latest_refund(db, order_id)

    async def refund_problems(self, manager_id, *, limit=20, cursor=None):
        self._require_admin(manager_id)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Некорректная страница.')
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor.isascii() or not cursor.isdecimal():
                raise ValueError('Некорректная страница.')
            positive_id(int(cursor))
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT r.*,s.sale_state,EXISTS (SELECT 1 FROM inventory_movements m "
                "WHERE m.refund_request_id=r.id AND m.type='refund') AS stock_restored "
                "FROM refund_requests r JOIN order_settlements s ON s.order_id=r.order_id "
                "WHERE r.id=(SELECT MAX(p.id) FROM refund_requests p WHERE p.order_id=r.order_id) "
                "AND (r.state!='succeeded' OR s.sale_state='payment_conflict') "
                "AND (? IS NULL OR r.id < ?) ORDER BY r.id DESC LIMIT ?",
                (cursor, int(cursor) if cursor else None, limit + 1)
            ) as result:
                rows = [dict(row) for row in await result.fetchall()]
        return {'items': [{**public_refund(row), 'sale_state': row['sale_state']}
                          for row in rows[:limit]],
                'next_cursor': str(rows[limit - 1]['id']) if len(rows) > limit else None}

    async def unfinished_refunds(self, now=None):
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT order_id FROM refund_requests WHERE state NOT IN ('succeeded', 'canceled') "
                "AND (next_attempt_at IS NULL OR next_attempt_at <= ?) "
                "ORDER BY last_checked_at IS NOT NULL, last_checked_at, created_at, id LIMIT 50",
                (timestamp(now or datetime.now(UTC)),)
            ) as cursor:
                return [row[0] for row in await cursor.fetchall()]
