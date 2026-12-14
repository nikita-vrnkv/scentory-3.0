"""Atomic checkout and durable outcomes, shared by HTTP and Telegram."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

from scentory.database.connection import connect


class CheckoutError(ValueError):
    pass


class CheckoutConflict(CheckoutError):
    pass


class InsufficientStock(CheckoutError):
    def __init__(self, result):
        self.result = result
        super().__init__(result["message"])


async def cart_rows(db, user_id):
    async with db.execute(
        "SELECT p.id AS product_id, p.name, p.volume_ml, p.price_kopecks, "
        "p.unit_cost_kopecks, c.quantity, p.is_available FROM cart_items c "
        "JOIN products p ON p.id=c.product_id WHERE c.user_id=? ORDER BY p.id", (user_id,)
    ) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


def validate_cart(items):
    if not items:
        raise CheckoutError("Корзина пуста. Сначала добавьте товары.")
    if any(not item["is_available"] for item in items):
        raise CheckoutError("Удалите недоступные товары перед оформлением.")


def normalize_recipient(name):
    if not isinstance(name, str):
        raise CheckoutError("Введите имя или псевдоним текстом.")
    name = " ".join(name.split())
    if not 1 <= len(name) <= 60 or not name.isprintable():
        raise CheckoutError("Введите имя или псевдоним от 1 до 60 символов.")
    return name


def normalized_intent(data):
    if not isinstance(data, dict) or set(data) != {"recipient_name", "items"}:
        raise CheckoutError("Передайте подтверждённый состав заказа и имя.")
    name, items = normalize_recipient(data["recipient_name"]), data["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise CheckoutError("Передайте непустой состав заказа.")
    quantities = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"product_id", "quantity"}:
            raise CheckoutError("В позиции нужны только товар и количество.")
        product, quantity = item["product_id"], item["quantity"]
        if (type(product) is not int or not 0 < product <= 9223372036854775807
                or type(quantity) is not int or not 1 <= quantity <= 999):
            raise CheckoutError("Проверьте товар и целое количество от 1 до 999.")
        quantities[product] = quantities.get(product, 0) + quantity
        if quantities[product] > 999:
            raise CheckoutError("Не более 999 штук одного аромата.")
    return {"recipient_name": name, "items": [
        {"product_id": product, "quantity": quantity}
        for product, quantity in sorted(quantities.items())]}


def fingerprint(intent):
    return hashlib.sha256(json.dumps(
        normalized_intent(intent), ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode()).hexdigest()


async def save_result(db, user_id, key, digest, result):
    await db.execute(
        "INSERT INTO checkout_requests (user_id, checkout_key, fingerprint, result) VALUES (?,?,?,?)",
        (user_id, key, digest, json.dumps(result, ensure_ascii=False)))


async def checkout(path, telegram_id, key, duration, intent=None):
    if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key):
        raise CheckoutError("Подтверждение устарело. Начните оформление из корзины заново.")
    supplied_digest = fingerprint(intent) if intent is not None else None
    async with connect(path) as db:
        try:
            # SQLite owns serialization across connections and server processes.
            # busy_timeout bounds the wait at five seconds; exhaustion stays a DB error.
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT id FROM users WHERE telegram_id=?", (telegram_id,)
            ) as cursor:
                user = await cursor.fetchone()
            if user is None:
                raise CheckoutError("Подтверждение устарело. Начните оформление из корзины заново.")
            user_id = user["id"]
            async with db.execute(
                "SELECT fingerprint, result FROM checkout_requests WHERE user_id=? AND checkout_key=?",
                (user_id, key)
            ) as cursor:
                previous = await cursor.fetchone()
            if previous:
                if supplied_digest is not None and supplied_digest != previous["fingerprint"]:
                    raise CheckoutConflict("Этот ключ уже связан с другим составом заказа.")
                return json.loads(previous["result"])
            async with db.execute(
                "SELECT * FROM checkout_drafts WHERE user_id=? AND checkout_key=?", (user_id, key)
            ) as cursor:
                draft = await cursor.fetchone()
            if draft is None or draft["recipient_name"] is None:
                raise CheckoutError("Подтверждение устарело. Начните оформление из корзины заново.")
            snapshot = json.loads(draft["snapshot"])
            digest = fingerprint({"recipient_name": draft["recipient_name"], "items": [
                {"product_id": i["product_id"], "quantity": i["quantity"]} for i in snapshot]})
            if supplied_digest is not None and supplied_digest != digest:
                raise CheckoutConflict("Состав отличается от подтверждённого. Начните оформление заново.")
            items = await cart_rows(db, user_id)
            validate_cart(items)
            if items != snapshot:
                raise CheckoutError("Состав или цены изменились. Начните оформление заново и проверьте итог.")
            # Check the complete, stable product order before any order/stock writes.
            for item in items:
                async with db.execute(
                    "SELECT on_hand-reserved AS available FROM inventory_balances WHERE product_id=?",
                    (item["product_id"],)
                ) as cursor:
                    balance = await cursor.fetchone()
                if balance is None or balance["available"] < item["quantity"]:
                    result = {"error": "insufficient_stock", "message":
                              "Недостаточно товара. Корзина сохранена. Начните новое оформление для новой попытки."}
                    await save_result(db, user_id, key, digest, result)
                    await db.commit()
                    return result
            now = datetime.now(UTC)
            created = now.isoformat(timespec="microseconds").replace("+00:00", "Z")
            expires = (now + timedelta(seconds=duration)).isoformat(
                timespec="microseconds").replace("+00:00", "Z")
            total = sum(i["price_kopecks"] * i["quantity"] for i in items)
            async with db.execute(
                "INSERT INTO orders (user_id,recipient_name,total_kopecks,checkout_key) VALUES (?,?,?,?)",
                (user_id, draft["recipient_name"], total, key)
            ) as cursor:
                order_id = cursor.lastrowid
            await db.execute("INSERT INTO order_settlements (order_id,sale_state) "
                             "VALUES (?,'awaiting_payment')", (order_id,))
            await db.executemany(
                "INSERT INTO order_items (order_id,product_id,product_name,volume_ml,price_kopecks,"
                "unit_cost_kopecks,quantity) VALUES (?,?,?,?,?,?,?)",
                [(order_id, i["product_id"], i["name"], i["volume_ml"], i["price_kopecks"],
                  i["unit_cost_kopecks"], i["quantity"]) for i in items])
            async with db.execute(
                "INSERT INTO reservations (order_id,created_at,expires_at) VALUES (?,?,?)",
                (order_id, created, expires)
            ) as cursor:
                reservation_id = cursor.lastrowid
            for item in items:
                product_id, quantity = item["product_id"], item["quantity"]
                await db.execute(
                    "UPDATE inventory_balances SET reserved=reserved+? WHERE product_id=?",
                    (quantity, product_id))
                await db.execute(
                    "INSERT INTO reservation_items (reservation_id,product_id,quantity) VALUES (?,?,?)",
                    (reservation_id, product_id, quantity))
                await db.execute(
                    "INSERT INTO inventory_movements (type,product_id,delta_on_hand,delta_reserved,"
                    "occurred_at,operation_key,order_id,reservation_id) VALUES ('reserve',?,0,?,?,?,?,?)",
                    # ':' is forbidden in external receipt keys, so a manager's
                    # legitimate idempotency key cannot occupy this namespace.
                    (product_id, quantity, created, f"reserve:{reservation_id:016}:{product_id}",
                     order_id, reservation_id))
            result = {"order_id": order_id, "reservation_id": reservation_id, "state": "active",
                      "created_at": created, "expires_at": expires, "total_kopecks": total}
            await save_result(db, user_id, key, digest, result)
            await db.execute("DELETE FROM cart_items WHERE user_id=?", (user_id,))
            await db.execute("DELETE FROM checkout_drafts WHERE checkout_key=?", (key,))
            await db.commit()
            return result
        except BaseException:
            await db.rollback()
            raise


async def order_reservation(db, order_id):
    async with db.execute("SELECT * FROM reservations WHERE order_id=?", (order_id,)) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    value = dict(row)
    value["remaining_seconds"] = max(0, int((datetime.fromisoformat(
        value["expires_at"].replace("Z", "+00:00")) - datetime.now(UTC)).total_seconds()))
    return value


def is_live_reservation(reservation, now):
    """The caller supplies its protected server clock; equality is already expired."""
    return (reservation is not None and reservation["state"] == "active"
            and now < datetime.fromisoformat(reservation["expires_at"].replace("Z", "+00:00")))


async def transition_reservation(db, reservation, now, *, payment_id=None, consume=False,
                                 reason="expired", author_id=None):
    """Caller owns BEGIN IMMEDIATE; every stock row and journal entry commits together."""
    if reservation is None or reservation['state'] != 'active':
        return False
    occurred_at = now.astimezone(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z')
    kind = 'consume' if consume else 'release'
    async with db.execute("SELECT * FROM reservation_items WHERE reservation_id=? "
                          "ORDER BY product_id", (reservation['id'],)) as cursor:
        items = await cursor.fetchall()
    for item in items:
        quantity = item['quantity']
        delta = -quantity if consume else 0
        await db.execute("UPDATE inventory_balances SET on_hand=on_hand+?,reserved=reserved-? "
                         "WHERE product_id=?", (delta, quantity, item['product_id']))
        await db.execute(
            "INSERT INTO inventory_movements (type,product_id,delta_on_hand,delta_reserved,"
            "occurred_at,operation_key,order_id,reservation_id,payment_id,reason,author_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (kind, item['product_id'], delta, -quantity, occurred_at,
             f"{kind}:{reservation['id']:016}:{item['product_id']}", reservation['order_id'],
             reservation['id'], payment_id, None if consume else reason, author_id))
    if consume:
        await db.execute("UPDATE reservations SET state='consumed',consumed_at=? WHERE id=?",
                         (occurred_at, reservation['id']))
    else:
        await db.execute("UPDATE reservations SET state='released',released_at=?,"
                         "release_reason=? WHERE id=?", (occurred_at, reason, reservation['id']))
    return True


async def release_order_reservation(db, reservation, now, *, reason="expired", author_id=None,
                                    payment_id=None):
    """Shared release transition. Caller owns the writer lock and its server clock."""
    changed = await transition_reservation(db, reservation, now, reason=reason,
                                          author_id=author_id, payment_id=payment_id)
    if changed:
        await db.execute("UPDATE order_settlements SET sale_state=?,reason=?,decided_at=? "
                         "WHERE order_id=? AND accepted_sale=0",
                         ("expired" if reason == "expired" else "cancelled", reason,
                          now.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
                          reservation["order_id"]))
        await db.execute("UPDATE orders SET status='Отменён' WHERE id=?", (reservation["order_id"],))
    return changed


async def settlement(db, order_id):
    async with db.execute("SELECT sale_state,accepted_sale,reason AS sale_reason,"
                          "decided_at AS sale_decided_at FROM order_settlements WHERE order_id=?",
                          (order_id,)) as cursor:
        row = await cursor.fetchone()
    return dict(row) if row else {"sale_state": "legacy_closed", "accepted_sale": 0,
                                "sale_reason": "legacy_no_reservation", "sale_decided_at": None}
