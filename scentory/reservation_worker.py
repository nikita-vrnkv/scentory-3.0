"""Run with the common HTTP application, including orderly shutdown."""

import asyncio
import logging
import sqlite3
from contextlib import suppress

logger = logging.getLogger("scentory")


async def release_due(repository):
    try:
        await repository.release_expired_reservations()
    except (sqlite3.Error, OSError) as error:
        logger.error("Не удалось освободить просроченные резервы (%s). Повторим проверку.",
                     type(error).__name__)


async def reservation_worker(repository, interval):
    while True:
        await asyncio.sleep(interval)
        await release_due(repository)


def reservation_lifecycle(repository, interval):
    async def lifecycle(app):
        await release_due(repository)
        task = asyncio.create_task(reservation_worker(repository, interval))
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
    return lifecycle
