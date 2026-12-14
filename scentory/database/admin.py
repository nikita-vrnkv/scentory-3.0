"""Менеджерские запросы: каждый метод самостоятельно проверяет права."""

from scentory.database.cancellations import CancellationError, cancel_unpaid_order, utc_now
from scentory.database.connection import connect
from scentory.database.reservations import settlement

STATUSES = ("Новый", "В обработке", "Готов к выдаче", "Выдан", "Отменён")


class AdminError(ValueError):
    pass


class AdminRepository:
    def _require_admin(self, telegram_id: int) -> None:
        if type(telegram_id) is not int or telegram_id not in self.admin_ids:
            raise PermissionError("Доступ разрешён только менеджеру.")

    async def admin_list_orders(
        self, telegram_id: int, only_new: bool = True, page: int = 0
    ) -> list[dict]:
        self._require_admin(telegram_id)
        if type(page) is not int or not 0 <= page <= 1000000:
            raise AdminError("Неверная страница. Откройте /admin заново.")
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT id, status, total_kopecks FROM orders WHERE (? = 0 OR status = 'Новый') "
                "ORDER BY id DESC LIMIT 11 OFFSET ?",
                (int(only_new), page * 10),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def admin_get_order(self, telegram_id: int, order_id: int) -> dict | None:
        self._require_admin(telegram_id)
        if type(order_id) is not int or not 0 < order_id <= 9223372036854775807:
            return None
        async with connect(self.path) as db:
            async with db.execute(
                "SELECT o.*, p.provider_charge_id FROM orders o LEFT JOIN payments p ON p.order_id = o.id WHERE o.id = ?",
                (order_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                return None
            order = dict(row)
            order.update(await settlement(db, order_id))
            from scentory.database.refunds import latest_refund, public_refund
            order["refund"] = public_refund(await latest_refund(db, order_id))
            async with db.execute(
                "SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order_id,)
            ) as cursor:
                order["items"] = [dict(row) for row in await cursor.fetchall()]
            return order

    async def admin_set_status(
        self, telegram_id: int, order_id: int, status: str, expected_status: str
    ) -> None:
        self._require_admin(telegram_id)
        if status not in STATUSES or expected_status not in STATUSES:
            raise AdminError("Недопустимый статус.")
        if type(order_id) is not int or not 0 < order_id <= 9223372036854775807:
            raise AdminError("Заказ не найден.")
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT * FROM orders WHERE id = ?", (order_id,)
            ) as cursor:
                order = await cursor.fetchone()
            if order is None or order["status"] != expected_status:
                raise AdminError("Заказ не найден или статус уже изменён. Откройте карточку заново.")
            if order is not None:
                async with db.execute(
                    "SELECT 1 FROM refund_requests WHERE order_id = ? LIMIT 1", (order_id,)
                ) as cursor:
                    has_refund = await cursor.fetchone() is not None
                if status == "Выдан" and (order["payment_status"] != "paid" or has_refund):
                    raise AdminError("Заказ должен быть оплачен и не иметь возврата перед выдачей.")
                if status == "Отменён" and order["payment_status"] != "pending":
                    raise AdminError(
                        "После оплаты требуется полный возврат. Откройте карточку возврата."
                    )
                if status == "Отменён":
                    try:
                        await cancel_unpaid_order(db, order, utc_now(), manager_id=telegram_id)
                    except CancellationError as error:
                        raise AdminError(str(error)) from None
                    await db.commit()
                    return
            # Условный UPDATE не затирает изменение другого менеджера,
            # сделанное после открытия этой карточки.
            async with db.execute(
                "UPDATE orders SET status = ? WHERE id = ? AND status = ?",
                (status, order_id, expected_status),
            ) as cursor:
                if cursor.rowcount != 1:
                    raise AdminError(
                        "Заказ не найден или статус уже изменён. Откройте карточку заново."
                    )
            await db.commit()
