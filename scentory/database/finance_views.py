"""Read models shared with the bot repository; each entry checks manager rights."""

import re

from scentory.database.connection import connect
from scentory.database.reservations import order_reservation, settlement
from scentory.finance import CURRENT_OPERATIONS, utc_boundaries

PAYMENT_STATES = ("pending", "paid", "refund_pending", "refunded")
OPERATION_TYPES = ("receipt", "refund", "expense")


def page_limit(limit):
    if type(limit) is not int or not 1 <= limit <= 50:
        raise ValueError("Размер страницы должен быть от 1 до 50.")


def positive_id(value):
    if type(value) is not int or not 0 < value <= 9223372036854775807:
        raise ValueError("Некорректный номер.")
    return value


def page_result(rows, limit, cursor_for):
    return {
        "items": rows[:limit],
        "next_cursor": cursor_for(rows[limit - 1]) if len(rows) > limit else None,
    }


class FinanceViewsRepository:
    async def finance_orders(self, telegram_id, *, limit=20, cursor=None, payment_status=None):
        self._require_admin(telegram_id)
        page_limit(limit)
        if payment_status is not None and payment_status not in PAYMENT_STATES:
            raise ValueError("Неверный фильтр оплаты.")
        before = positive_id(int(cursor)) if cursor is not None else None
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT o.id, recipient_name, created_at, total_kopecks, status, payment_status, "
                "s.sale_state,s.accepted_sale,s.reason AS sale_reason FROM orders o "
                "LEFT JOIN order_settlements s ON s.order_id=o.id WHERE (? IS NULL OR o.id < ?) "
                "AND (? IS NULL OR payment_status = ?) ORDER BY o.id DESC LIMIT ?",
                (before, before, payment_status, payment_status, limit + 1),
            ) as result:
                rows = [dict(row) for row in await result.fetchall()]
        return page_result(rows, limit, lambda row: str(row["id"]))

    async def finance_order(self, telegram_id, order_id):
        self._require_admin(telegram_id)
        positive_id(order_id)
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT id, recipient_name, created_at, total_kopecks, status, payment_status "
                "FROM orders WHERE id = ?",
                (order_id,),
            ) as result:
                row = await result.fetchone()
            if row is None:
                return None
            order = dict(row)
            order.update(await settlement(db, order_id))
            order["reservation"] = await order_reservation(db, order_id)
            async with db.execute(
                "SELECT product_name, volume_ml, price_kopecks, unit_cost_kopecks, quantity "
                "FROM order_items WHERE order_id = ? ORDER BY id",
                (order_id,),
            ) as result:
                order["items"] = [dict(row) for row in await result.fetchall()]
            async with db.execute(
                "SELECT id, expected_amount, currency, state, created_at, succeeded_at, "
                "telegram_charge_id, provider_charge_id FROM payments WHERE order_id = ?",
                (order_id,),
            ) as result:
                payment = await result.fetchone()
                order["payment"] = dict(payment) if payment else None
            from scentory.database.refunds import latest_refund, public_refund
            order["refund"] = public_refund(await latest_refund(db, order_id))
        return order

    async def finance_operations(
        self, telegram_id, start, end, *, limit=20, cursor=None, operation_type=None
    ):
        self._require_admin(telegram_id)
        page_limit(limit)
        lower, upper = utc_boundaries(start, end)
        if operation_type is not None and operation_type not in OPERATION_TYPES:
            raise ValueError("Неверный тип операции.")
        before_date, before_id = None, None
        if cursor is not None:
            match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z),([0-9]{1,19})", cursor)
            if not match:
                raise ValueError("Некорректная страница.")
            before_date, before_id = match[1], positive_id(int(match[2]))
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT f.id, f.type, f.amount_kopecks, f.occurred_at, f.recorded_at, f.order_id, "
                "f.payment_id, f.source, r.category, r.description, r.expense_id, r.accounting_date, "
                f"r.author_id, r.revision, s.sale_state, s.reason AS sale_reason, "
                "rr.state AS refund_state, EXISTS (SELECT 1 FROM inventory_movements m "
                "WHERE m.refund_request_id=f.refund_request_id AND m.type='refund') AS stock_restored "
                f"FROM {CURRENT_OPERATIONS} f "
                "LEFT JOIN expense_revisions r ON r.operation_id = f.id "
                "LEFT JOIN order_settlements s ON s.order_id=f.order_id "
                "LEFT JOIN refund_requests rr ON rr.id=(SELECT MAX(id) FROM refund_requests "
                "WHERE order_id=f.order_id) "
                "WHERE occurred_at >= ? AND occurred_at < ? AND (? IS NULL OR type = ?) "
                "AND (? IS NULL OR occurred_at < ? OR (occurred_at = ? AND f.id < ?)) "
                "ORDER BY occurred_at DESC, f.id DESC LIMIT ?",
                (
                    lower,
                    upper,
                    operation_type,
                    operation_type,
                    before_date,
                    before_date,
                    before_date,
                    before_id,
                    limit + 1,
                ),
            ) as result:
                rows = [dict(row) for row in await result.fetchall()]
        for row in rows:
            if row["type"] in ("receipt", "refund"):
                action = "Оплата" if row["type"] == "receipt" else "Полный возврат"
                row["description"] = f"{action} заказа №{row['order_id']}"
                if row["sale_state"] == "payment_conflict":
                    row["description"] += ": поздняя оплата, продажа не принята; полный возврат"
                    from scentory.database.refunds import REFUND_LABELS
                    if row["refund_state"]:
                        row["description"] += ". " + REFUND_LABELS[row["refund_state"]]
                elif row["type"] == "refund":
                    row["description"] += ": принятой продажи; сохранённая себестоимость восстановлена"
                    row["description"] += ("; товар восстановлен" if row["stock_restored"]
                                           else "; исторический возврат без нового складского движения")
        return page_result(rows, limit, lambda row: f"{row['occurred_at']},{row['id']}")
