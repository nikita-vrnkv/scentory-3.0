"""Черновики оформления и атомарное создание заказов."""

import json
from uuid import uuid4

from scentory.database.connection import connect
from scentory.database.reservations import CheckoutError as CheckoutError
from scentory.database.reservations import (
    InsufficientStock,
    cart_rows,
    checkout,
    normalize_recipient,
    order_reservation,
    settlement,
    validate_cart,
)


class NoPendingCheckout(CheckoutError):
    """Сообщение не относится к ожидающему ввода имени черновику."""


class OrderRepository:
    """Использует self.path общего репозитория. Права проверяются в SQL."""

    async def begin_checkout(self, telegram_id: int) -> str:
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT id FROM users WHERE telegram_id = ?", (telegram_id,)
            ) as cursor:
                user = await cursor.fetchone()
            if user is None:
                raise CheckoutError("Сначала отправьте /start.")
            validate_cart(await cart_rows(db, user["id"]))
            key = uuid4().hex
            await db.execute("DELETE FROM checkout_drafts WHERE user_id = ?", (user["id"],))
            await db.execute(
                "INSERT INTO checkout_drafts (checkout_key, user_id) VALUES (?, ?)",
                (key, user["id"]),
            )
            await db.commit()
            return key

    async def prepare_checkout(self, telegram_id: int, name: str) -> dict:
        name = normalize_recipient(name)
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT d.* FROM checkout_drafts d JOIN users u ON u.id = d.user_id "
                "WHERE u.telegram_id = ? AND d.recipient_name IS NULL",
                (telegram_id,),
            ) as cursor:
                draft = await cursor.fetchone()
            if draft is None:
                raise NoPendingCheckout(
                    "Для оформления откройте корзину и нажмите «Оформить заказ»."
                )
            items = await cart_rows(db, draft["user_id"])
            validate_cart(items)
            await db.execute(
                "UPDATE checkout_drafts SET recipient_name = ?, snapshot = ? WHERE checkout_key = ?",
                (name, json.dumps(items, ensure_ascii=False), draft["checkout_key"]),
            )
            await db.commit()
            return {
                "checkout_key": draft["checkout_key"],
                "recipient_name": name,
                "items": items,
                "total_kopecks": sum(i["price_kopecks"] * i["quantity"] for i in items),
            }

    async def cancel_checkout(self, telegram_id: int, key: str | None = None) -> None:
        async with connect(self.path) as db:
            await db.execute(
                "DELETE FROM checkout_drafts WHERE user_id = (SELECT id FROM users WHERE telegram_id = ?) "
                "AND (? IS NULL OR checkout_key = ?)",
                (telegram_id, key, key),
            )
            await db.commit()

    async def checkout_result(self, telegram_id: int, key: str, intent=None) -> dict:
        return await checkout(self.path, telegram_id, key, self.reservation_seconds, intent)

    async def confirm_checkout(self, telegram_id: int, key: str) -> int:
        result = await self.checkout_result(telegram_id, key)
        if result.get("error") == "insufficient_stock":
            raise InsufficientStock(result)
        return result["order_id"]

    async def list_orders(self, telegram_id: int, page: int = 0) -> list[dict]:
        if type(page) is not int or not 0 <= page <= 1000000:
            return []
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT o.* FROM orders o JOIN users u ON u.id = o.user_id "
                "WHERE u.telegram_id = ? ORDER BY o.id DESC LIMIT 11 OFFSET ?",
                (telegram_id, page * 10),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def get_order(self, telegram_id: int, order_id: int) -> dict | None:
        if type(order_id) is not int or not 0 < order_id <= 9223372036854775807:
            return None
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT o.*, p.provider_charge_id FROM orders o JOIN users u ON u.id = o.user_id "
                "LEFT JOIN payments p ON p.order_id = o.id WHERE o.id = ? AND u.telegram_id = ?",
                (order_id, telegram_id),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            order = dict(row)
            order.update(await settlement(db, order_id))
            order["reservation"] = await order_reservation(db, order_id)
            from scentory.database.refunds import latest_refund, public_refund
            order["refund"] = public_refund(await latest_refund(db, order_id))
            async with db.execute(
                "SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order_id,)
            ) as cursor:
                order["items"] = [dict(row) for row in await cursor.fetchall()]
            return order
