"""Manager inventory reads and atomic, idempotent receipts."""

import re
from datetime import UTC

from scentory.database.connection import connect

MAX_INTEGER = 9223372036854775807


class InventoryValidationError(ValueError):
    pass


class InventoryConflict(Exception):
    pass


def receipt_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", value):
        raise InventoryValidationError("Некорректный ключ поступления.")
    return value


async def stored_receipt(db, key):
    async with db.execute(
        "SELECT m.*, p.name AS product_name FROM inventory_movements m "
        "JOIN products p ON p.id=m.product_id WHERE m.operation_key=?", (key,)
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


class InventoryRepository:
    async def inventory(self, telegram_id):
        self._require_admin(telegram_id)
        async with connect(self.path) as db:
            # Both lists describe one committed snapshot even during a receipt.
            await db.execute("BEGIN")
            async with db.execute(
                "SELECT p.id AS product_id, p.name, p.seed_key, p.volume_ml, "
                "b.on_hand, b.reserved, b.on_hand-b.reserved AS available "
                "FROM products p JOIN inventory_balances b ON b.product_id=p.id ORDER BY p.id"
            ) as cursor:
                items = [dict(row) for row in await cursor.fetchall()]
            async with db.execute(
                "SELECT m.*, p.name AS product_name FROM inventory_movements m "
                "JOIN products p ON p.id=m.product_id ORDER BY m.id DESC"
            ) as cursor:
                movements = [dict(row) for row in await cursor.fetchall()]
            async with db.execute(
                "SELECT r.*, o.recipient_name, o.total_kopecks FROM reservations r "
                "JOIN orders o ON o.id=r.order_id WHERE r.state='active' ORDER BY r.expires_at,r.id"
            ) as cursor:
                reservations = [dict(row) for row in await cursor.fetchall()]
            for reservation in reservations:
                async with db.execute(
                    "SELECT i.product_id,p.name,i.quantity FROM reservation_items i "
                    "JOIN products p ON p.id=i.product_id WHERE reservation_id=? ORDER BY i.product_id",
                    (reservation["id"],)
                ) as cursor:
                    reservation["items"] = [dict(row) for row in await cursor.fetchall()]
            return {"items": items, "movements": movements, "reservations": reservations}

    async def find_inventory_receipt(self, telegram_id, key):
        self._require_admin(telegram_id)
        receipt_key(key)
        async with connect(self.path) as db:
            return await stored_receipt(db, key)

    async def receive_inventory(self, telegram_id, data, now):
        self._require_admin(telegram_id)
        if not isinstance(data, dict) or set(data) != {
            "product_id", "quantity", "idempotency_key"
        }:
            raise InventoryValidationError("Выберите товар и положительное целое количество.")
        key = receipt_key(data["idempotency_key"])
        product_id, quantity = data["product_id"], data["quantity"]
        if type(product_id) is not int or not 0 < product_id <= MAX_INTEGER:
            raise InventoryValidationError("Товар не найден.")
        if type(quantity) is not int or not 0 < quantity <= MAX_INTEGER:
            raise InventoryValidationError("Количество должно быть положительным целым числом.")
        async with connect(self.path) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                self._require_admin(telegram_id)
                previous = await stored_receipt(db, key)
                if previous:
                    if (previous["product_id"], previous["delta_on_hand"], previous["author_id"]) != (
                        product_id, quantity, telegram_id
                    ):
                        raise InventoryConflict
                    return previous, False
                async with db.execute(
                    "SELECT on_hand FROM inventory_balances WHERE product_id=?", (product_id,)
                ) as cursor:
                    balance = await cursor.fetchone()
                if balance is None:
                    raise InventoryValidationError("Товар не найден. Обновите склад.")
                if balance["on_hand"] > MAX_INTEGER - quantity:
                    raise InventoryValidationError("Количество превышает допустимый остаток.")
                await db.execute(
                    "UPDATE inventory_balances SET on_hand=on_hand+? WHERE product_id=?",
                    (quantity, product_id))
                await db.execute(
                    "INSERT INTO inventory_movements "
                    "(type, product_id, delta_on_hand, occurred_at, author_id, operation_key) "
                    "VALUES ('receipt', ?, ?, ?, ?, ?)",
                    (product_id, quantity, now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                     telegram_id, key))
                result = await stored_receipt(db, key)
                await db.commit()
                return result, True
            except BaseException:
                await db.rollback()
                raise
