"""Серверная попытка оплаты и атомарное применение доверенного события Telegram."""

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from scentory.database.connection import connect
from scentory.database.refunds import queue_late_refund
from scentory.database.reservations import (
    is_live_reservation,
    order_reservation,
    release_order_reservation,
    transition_reservation,
)


class PaymentError(ValueError):
    pass


def utc_now():
    return datetime.now(UTC)


@dataclass(frozen=True)
class PaymentSuccess:
    payload: str
    owner_id: int
    amount: int
    currency: str
    telegram_charge_id: str
    provider_charge_id: str
    occurred_at: datetime


async def payment_row(db, payload: str):
    async with db.execute(
        "SELECT p.*, u.telegram_id, o.total_kopecks, o.status AS order_status, o.payment_status "
        "FROM payments p JOIN orders o ON o.id = p.order_id JOIN users u ON u.id = p.user_id "
        "WHERE p.payload = ?",
        (payload,),
    ) as cursor:
        return await cursor.fetchone()


def validate_payment(row, owner_id: int, amount: int, currency: str) -> None:
    if (
        row is None
        or type(owner_id) is not int
        or row["telegram_id"] != owner_id
        or type(amount) is not int
        or amount != row["expected_amount"]
        or amount != row["total_kopecks"]
        or currency != row["currency"]
    ):
        raise PaymentError("Данные платежа не совпадают с заказом.")


async def require_live_reservation(db, order_id, now):
    reservation = await order_reservation(db, order_id)
    if reservation is None:
        raise PaymentError("Старый счёт закрыт. Оформите новый заказ с резервом.")
    if not is_live_reservation(reservation, now):
        raise PaymentError("Резерв закончился. Оформите новый заказ.")


class PaymentRepository:
    async def prepare_payment(self, telegram_id: int, order_id: int) -> dict:
        if type(order_id) is not int or not 0 < order_id <= 9223372036854775807:
            raise PaymentError("Заказ не найден или недоступен.")
        async with connect(self.path) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                now = utc_now()
                async with db.execute(
                    "SELECT o.* FROM orders o JOIN users u ON u.id = o.user_id "
                    "WHERE o.id = ? AND u.telegram_id = ?",
                    (order_id, telegram_id),
                ) as cursor:
                    order = await cursor.fetchone()
                if order is None:
                    raise PaymentError("Заказ не найден или недоступен.")
                if order["payment_status"] != "pending" or order["status"] in ("Отменён", "Выдан"):
                    raise PaymentError("Этот заказ недоступен для оплаты. Обновите карточку.")
                await require_live_reservation(db, order_id, now)
                payment_id = uuid.uuid4().hex
                await db.execute(
                    "INSERT INTO payments (id, payload, order_id, user_id, expected_amount, currency, invoice_state) "
                    "VALUES (?, ?, ?, ?, ?, 'RUB', 'not_sent') ON CONFLICT(order_id) DO NOTHING",
                    (
                        payment_id,
                        f"payment:{payment_id}",
                        order_id,
                        order["user_id"],
                        order["total_kopecks"],
                    ),
                )
                async with db.execute(
                    "SELECT * FROM payments WHERE order_id = ?", (order_id,)
                ) as cursor:
                    payment = dict(await cursor.fetchone())
                payment["send_invoice"] = payment["invoice_state"] == "not_sent"
                if payment["send_invoice"]:
                    # Резервируется ДО сети: ни конкурентный клик, ни перезапуск
                    # не должны создать второй физический одноразовый Telegram-счёт.
                    await db.execute(
                        "UPDATE payments SET invoice_state = 'sending' WHERE id = ?",
                        (payment["id"],),
                    )
                await db.commit()
                return payment
            except BaseException:
                await db.rollback()
                raise

    async def record_invoice_sent(self, payment_id: str, message_id: int) -> None:
        if type(message_id) is not int or message_id <= 0:
            raise PaymentError("Не получен номер отправленного счёта.")
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE payments SET invoice_state = 'sent', invoice_message_id = ? "
                "WHERE id = ? AND invoice_state = 'sending'",
                (message_id, payment_id),
            )
            await db.commit()

    async def record_invoice_failure(self, payment_id: str, *, definite: bool) -> None:
        async with connect(self.path) as db:
            await db.execute(
                "UPDATE payments SET invoice_state = ? WHERE id = ? AND invoice_state = 'sending'",
                ("not_sent" if definite else "unknown", payment_id),
            )
            await db.commit()

    async def check_precheckout(
        self, payload: str, owner_id: int, amount: int, currency: str
    ) -> None:
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            now = utc_now()
            row = await payment_row(db, payload)
            validate_payment(row, owner_id, amount, currency)
            if (
                row["state"] != "pending"
                or row["payment_status"] != "pending"
                or row["order_status"] in ("Отменён", "Выдан")
            ):
                raise PaymentError("Заказ уже оплачен или недоступен. Обновите карточку.")
            await require_live_reservation(db, row["order_id"], now)

    async def record_payment_success(self, event: PaymentSuccess, *, shop_id="") -> int:
        if (
            not event.telegram_charge_id.strip()
            or not event.provider_charge_id.strip()
            or event.occurred_at.tzinfo is None
        ):
            raise PaymentError("Не получены идентификаторы или дата платежа.")
        occurred_at = (
            event.occurred_at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        async with connect(self.path) as db:
            try:
                await db.execute("BEGIN IMMEDIATE")
                # The deadline clock must be read AFTER SQLite grants write protection.
                # Telegram's date remains solely the financial operation date.
                now = utc_now()
                row = await payment_row(db, event.payload)
                validate_payment(row, event.owner_id, event.amount, event.currency)
                if row["state"] == "succeeded":
                    if (
                        row["telegram_charge_id"] != event.telegram_charge_id
                        or row["provider_charge_id"] != event.provider_charge_id
                    ):
                        raise PaymentError(
                            "Конфликт идентификаторов платежа. Требуется проверка менеджера."
                        )
                    await db.commit()
                    return row["order_id"]
                await db.execute(
                    "UPDATE payments SET state = 'succeeded', succeeded_at = ?, "
                    "telegram_charge_id = ?, provider_charge_id = ? WHERE id = ?",
                    (occurred_at, event.telegram_charge_id, event.provider_charge_id, row["id"]),
                )
                await db.execute(
                    "INSERT INTO financial_operations (type, amount_kopecks, occurred_at, order_id, "
                    "payment_id, external_event_id, source) VALUES ('receipt', ?, ?, ?, ?, ?, 'telegram')",
                    (
                        event.amount,
                        occurred_at,
                        row["order_id"],
                        row["id"],
                        event.telegram_charge_id,
                    ),
                )
                reservation = await order_reservation(db, row["order_id"])
                accepted = is_live_reservation(reservation, now)
                decided = now.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
                if accepted:
                    await transition_reservation(db, reservation, now, payment_id=row["id"],
                                                 consume=True)
                    reason = None
                else:
                    await release_order_reservation(db, reservation, now, payment_id=row["id"])
                    reason = ("legacy_no_reservation" if reservation is None else
                              reservation["release_reason"] or "reservation_expired")
                    await queue_late_refund(db, {**dict(row),
                        "provider_charge_id": event.provider_charge_id}, shop_id, now, reason)
                await db.execute(
                    "INSERT INTO order_settlements (order_id,sale_state,accepted_sale,reason,decided_at) "
                    "VALUES (?,?,?,?,?) ON CONFLICT(order_id) DO UPDATE SET "
                    "sale_state=excluded.sale_state,accepted_sale=excluded.accepted_sale,"
                    "reason=excluded.reason,decided_at=excluded.decided_at",
                    (row["order_id"], "accepted" if accepted else "payment_conflict",
                     int(accepted), reason, decided))
                await db.execute("UPDATE orders SET payment_status=? WHERE id=?",
                                 ("paid" if accepted else "refund_pending", row["order_id"]))
                await db.execute(
                    "INSERT INTO notification_jobs (payment_id) VALUES (?)", (row["id"],)
                )
                await db.commit()
                return row["order_id"]
            except sqlite3.IntegrityError:
                await db.rollback()
                raise PaymentError(
                    "Конфликт записи платежа. Требуется проверка менеджера."
                ) from None
            except BaseException:
                await db.rollback()
                raise
