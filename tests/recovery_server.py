"""Private stdin-only fault controls; no env, polling, public payment or test routes."""

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiosqlite
from aiogram import Bot
from aiogram.types import Update
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from recovery_provider import transport_for  # noqa: E402
from support import TEST_TOKEN  # noqa: E402
from test_web import NOW, signed_data  # noqa: E402

from scentory.__main__ import create_dispatcher  # noqa: E402
from scentory.config import Settings  # noqa: E402
from scentory.database.repository import Repository  # noqa: E402
from scentory.refunds import RefundService  # noqa: E402
from scentory.web import create_web_app  # noqa: E402
from scentory.yookassa import YooKassaClient  # noqa: E402


def lab_paths(root):
    root = Path(root).resolve(strict=True)
    if (root.name != 'recovery-lab' or root.is_symlink()
            or (root / 'ISOLATED-LAB').read_text() != 'synthetic-only\n'):
        raise ValueError('An explicitly prepared isolated recovery-lab is required')
    paths = [root / name for name in ('store.sqlite3', 'provider.sqlite3')]
    if any(path.is_symlink() or path.resolve().parent != root for path in paths):
        raise ValueError('Lab data must stay inside the dedicated directory')
    return paths


async def main():
    path, provider_path = lab_paths(sys.argv[1])
    current = datetime.fromisoformat(sys.argv[2])
    hold_worker = sys.argv[4] == 'hold'
    freeze_checkout = len(sys.argv) > 5 and sys.argv[5] == 'frozen'
    worker_gate = asyncio.Event()
    crash_checkout = False
    original_many = aiosqlite.Connection.executemany

    async def after_partial_order(connection, sql, parameters):
        result = await original_many(connection, sql, parameters)
        if crash_checkout and sql.startswith('INSERT INTO order_items'):
            print(json.dumps({'stopped': 'partial_checkout', 'pid': os.getpid()}), flush=True)
            os._exit(71)
        return result

    settings = Settings(TEST_TOKEN, frozenset({202}), path, yookassa_shop_id='100500',
                        yookassa_secret_key='test_synthetic', reservation_check_seconds=1)
    repository = Repository(path, settings.admin_ids, int(sys.argv[3]))
    service = RefundService(repository, YooKassaClient('100500', 'test_synthetic'),
                            clock=lambda: current)
    original_reconcile = service.reconcile_pending

    async def gated_worker():
        if hold_worker:
            await worker_gate.wait()
        await original_reconcile()

    service.reconcile_pending = gated_worker
    with (patch('scentory.web.utc_now', return_value=NOW),
          patch('scentory.database.reservations.datetime', wraps=datetime) as checkout_clock,
          patch('scentory.database.payments.utc_now', side_effect=lambda: current),
          patch('scentory.database.cancellations.utc_now', side_effect=lambda: current),
          patch('scentory.yookassa.aiohttp.ClientSession',
                transport_for(provider_path, delay=.2 if hold_worker else 0)),
          patch.object(aiosqlite.Connection, 'executemany', after_partial_order)):
        if freeze_checkout:
            checkout_clock.now.side_effect = lambda tz: current.astimezone(tz)
        runner = web.AppRunner(create_web_app(settings, repository, service), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, '127.0.0.1', 0).start()
        bot = Bot(TEST_TOKEN, session=AsyncMock())
        dispatcher = create_dispatcher(settings, repository)
        print(json.dumps({'url': f'http://127.0.0.1:{runner.addresses[0][1]}',
                          'pid': os.getpid(), 'initData': signed_data()}), flush=True)
        try:
            while line := await asyncio.to_thread(sys.stdin.readline):
                command = json.loads(line)
                action = command['action']
                if action == 'crash':
                    os._exit(71)
                if action == 'partial_checkout':
                    crash_checkout = True
                elif action == 'workers':
                    worker_gate.set()
                elif action == 'clock':
                    current = datetime.fromisoformat(command['value'])
                elif action == 'invoice':
                    value = await repository.prepare_payment(command['user'], command['order_id'])
                    print(json.dumps({'ok': True, 'payment': value}), flush=True)
                    continue
                elif action == 'expire':
                    await repository.release_expired_reservations()
                elif action == 'reconcile':
                    await service.reconcile(command['order_id'])
                elif action in ('pay', 'pay_and_stop'):
                    update = command['update']
                    payment = update['message']['successful_payment']
                    with closing(sqlite3.connect(provider_path)) as db, db:
                        db.execute('INSERT OR IGNORE INTO payments VALUES (?,?)',
                                   (payment['provider_payment_charge_id'], payment['total_amount']))
                    await dispatcher.feed_update(bot, Update.model_validate(update))
                    if action == 'pay_and_stop':
                        print(json.dumps({'stopped': 'late_job_before_network', 'pid': os.getpid()}), flush=True)
                        os._exit(71)
                else:
                    raise ValueError('Unknown private stand action')
                print(json.dumps({'ok': True}), flush=True)
        finally:
            await runner.cleanup()
            await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())
