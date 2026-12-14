"""Устойчивая очередь: сетевой запрос выполняется вне транзакции SQLite."""

import asyncio
import logging
import sqlite3
from datetime import UTC, datetime, timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter

from scentory.database.connection import connect
from scentory.database.repository import Repository
from scentory.formatting import format_price
from scentory.keyboards import buttons

logger = logging.getLogger("scentory")


async def deliver_notifications(
    bot: Bot, repository: Repository, *, now: datetime | None = None
) -> None:
    if not repository.admin_ids:
        return
    now = now or datetime.now(UTC)
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    async with connect(repository.path) as db:
        async with db.execute(
            "SELECT j.id, j.attempts, p.order_id, p.expected_amount, p.provider_charge_id, o.status "
            "FROM notification_jobs j JOIN payments p ON p.id = j.payment_id "
            "JOIN orders o ON o.id = p.order_id "
            "WHERE j.state = 'pending' AND j.next_attempt_at <= ? ORDER BY j.id LIMIT 20",
            (stamp,),
        ) as cursor:
            jobs = await cursor.fetchall()
    for job in jobs:
        retry_seconds = min(3600, 5 * 2 ** min(job["attempts"], 9))
        try:
            warning = (
                "\nВнимание: оплата пришла после отмены обработки; проверьте заказ."
                if job["status"] == "Отменён"
                else ""
            )
            await bot.send_message(
                next(iter(repository.admin_ids)),
                f"Оплачен заказ №{job['order_id']}: {format_price(job['expected_amount'])}.\n"
                f"ID платежа ЮKassa: {job['provider_charge_id']}\n"
                "Заказы: /admin. Финансовая сводка: /summary." + warning,
                reply_markup=buttons([[("Открыть заказ", f"admin:order:{job['order_id']}")]]),
            )
        except TelegramRetryAfter as error:
            retry_seconds = max(retry_seconds, error.retry_after)
        except (TelegramAPIError, OSError):
            pass
        else:
            async with connect(repository.path) as db:
                await db.execute(
                    "UPDATE notification_jobs SET state = 'sent', sent_at = ?, attempts = attempts + 1 WHERE id = ?",
                    (stamp, job["id"]),
                )
                await db.commit()
            continue
        next_attempt = (
            (now + timedelta(seconds=retry_seconds)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        async with connect(repository.path) as db:
            await db.execute(
                "UPDATE notification_jobs SET attempts = attempts + 1, next_attempt_at = ? WHERE id = ? AND state = 'pending'",
                (next_attempt, job["id"]),
            )
            await db.commit()


async def notification_worker(bot: Bot, repository: Repository) -> None:
    while True:
        try:
            await deliver_notifications(bot, repository)
        except (sqlite3.Error, OSError):
            logger.warning("Не удалось обработать очередь уведомлений; будет повтор.")
        await asyncio.sleep(5)
