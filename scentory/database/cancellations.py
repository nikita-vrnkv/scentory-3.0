"""Ownership and protected cancellation/expiry, shared by bot, HTTP and worker."""

from datetime import UTC, datetime

from scentory.database.connection import connect
from scentory.database.reservations import (
    is_live_reservation,
    order_reservation,
    release_order_reservation,
    settlement,
)


class CancellationError(ValueError):
    pass


class CancellationNotFound(CancellationError):
    pass


def utc_now():
    return datetime.now(UTC)


async def cancel_unpaid_order(db, order, now, *, manager_id=None):
    reservation = await order_reservation(db, order["id"])
    value = await settlement(db, order["id"])
    if (order["payment_status"] != "pending" or value["accepted_sale"]
            or (reservation and reservation["state"] == "consumed")):
        raise CancellationError("После оплаты требуется полный возврат. Обновите карточку заказа.")
    if reservation is not None:
        reason = ("expired" if not is_live_reservation(reservation, now) else
                  "manager_cancelled" if manager_id else "customer_cancelled")
        changed = await release_order_reservation(db, reservation, now, reason=reason,
            author_id=manager_id if reason != "expired" else None)
        if not changed and order["status"] != "Отменён":
            await db.execute("UPDATE orders SET status='Отменён' WHERE id=?", (order["id"],))
    elif value["sale_state"] != "cancelled":
        await db.execute("UPDATE orders SET status='Отменён' WHERE id=?", (order["id"],))
        await db.execute("UPDATE order_settlements SET sale_state='cancelled',reason=?,decided_at=? "
                         "WHERE order_id=? AND accepted_sale=0",
                         ("manager_cancelled" if manager_id else "customer_cancelled",
                          now.isoformat(timespec="microseconds").replace("+00:00", "Z"), order["id"]))


class CancellationRepository:
    async def cancel_order(self, telegram_id, order_id, *, manager=False):
        if manager:
            self._require_admin(telegram_id)
        if type(order_id) is not int or not 0 < order_id <= 9223372036854775807:
            raise CancellationNotFound("Заказ не найден или недоступен.")
        async with connect(self.path) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                now = utc_now()
                async with db.execute("SELECT o.* FROM orders o JOIN users u ON u.id=o.user_id "
                                      "WHERE o.id=? AND (? OR u.telegram_id=?)",
                                      (order_id, int(manager), telegram_id)) as cursor:
                    order = await cursor.fetchone()
                if order is None:
                    raise CancellationNotFound("Заказ не найден или недоступен.")
                await cancel_unpaid_order(db, order, now, manager_id=telegram_id if manager else None)
                value = await settlement(db, order_id)
                value.update(order_id=order_id, reservation=await order_reservation(db, order_id))
                await db.commit()
                return value
            except BaseException:
                await db.rollback()
                raise

    async def release_expired_reservation(self, order_id):
        async with connect(self.path) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                now = utc_now()
                reservation = await order_reservation(db, order_id)
                changed = False
                if (reservation is not None and reservation["state"] == "active"
                        and not is_live_reservation(reservation, now)):
                    changed = await release_order_reservation(db, reservation, now)
                await db.commit()
                return changed
            except BaseException:
                await db.rollback()
                raise

    async def release_expired_reservations(self):
        # This scan is only a hint; each transition checks its deadline again after locking.
        async with connect(self.path) as db:
            async with db.execute("SELECT order_id FROM reservations WHERE state='active' "
                                  "AND julianday(expires_at)<=julianday(?) ORDER BY expires_at,id",
                                  (utc_now().isoformat(),)) as cursor:
                orders = await cursor.fetchall()
        for order in orders:
            await self.release_expired_reservation(order["order_id"])
