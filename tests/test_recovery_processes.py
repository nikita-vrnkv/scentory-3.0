"""Scenarios 10–12: actual process exits, durable external results and direct SQL evidence."""

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime

import support
from aiohttp import ClientError, ClientSession
from recovery_provider import initialize_provider
from test_web import NOW, signed_data

from scentory.database.connection import initialize_database
from scentory.database.repository import Repository


class RecoveryProcessTests(support.DatabaseTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.prepare_lab(self.path.parent.parent)

    async def prepare_lab(self, parent):
        self.root = parent / 'recovery-lab'
        self.root.mkdir(parents=True)
        (self.root / 'ISOLATED-LAB').write_text('synthetic-only\n')
        self.store, self.external = self.root / 'store.sqlite3', self.root / 'provider.sqlite3'
        await initialize_database(self.store)
        initialize_provider(self.external)
        self.repository = Repository(self.store, frozenset({202}))
        await self.repository.register_user(101)
        await self.repository.receive_inventory(202, {'product_id': 1, 'quantity': 1,
            'idempotency_key': 'recovery-initial-stock-001'}, datetime.now(UTC))
        await self.repository.add_to_cart(101, 1)

    def sql(self, statement, parameters=(), *, external=False):
        with closing(sqlite3.connect(self.external if external else self.store)) as db, db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(statement, parameters).fetchall()]

    @asynccontextmanager
    async def server(self, now=None, duration=120, hold_worker=False):
        process = await asyncio.create_subprocess_exec(
            sys.executable, 'tests/recovery_server.py', str(self.root),
            (now or datetime.now(UTC)).isoformat(), str(duration), 'hold' if hold_worker else 'run',
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        runtime_pid = None
        try:
            line = await asyncio.wait_for(process.stdout.readline(), 20)
            if not line:
                self.fail((await process.stderr.read()).decode())
            config = json.loads(line)
            runtime_pid = config['pid']
            process.url, process.runtime_pid = config['url'], runtime_pid
            yield process
        finally:
            if process.returncode is None:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    # Kill only the runtime PID reported by this child, not a venv launcher
                    # or an unrelated Python/bot process. No process-name matching is used.
                    if runtime_pid is not None:
                        os.kill(runtime_pid, signal.SIGTERM)
                    else:
                        process.kill()
                    await asyncio.wait_for(process.wait(), 10)
            errors = (await process.stderr.read()).decode()
            self.assertIn(process.returncode, (0, 71), errors)

    async def command(self, process, action, **data):
        process.stdin.write((json.dumps({'action': action, **data}) + '\n').encode())
        await process.stdin.drain()
        if action == 'crash':
            await asyncio.wait_for(process.wait(), 10)
            self.assertEqual(process.returncode, 71)
            return
        line = json.loads(await asyncio.wait_for(process.stdout.readline(), 15))
        if action == 'pay_and_stop':
            self.assertEqual(line['stopped'], 'late_job_before_network')
            await asyncio.wait_for(process.wait(), 10)
            self.assertEqual(process.returncode, 71)
        else:
            self.assertTrue(line['ok'])

    async def http(self, process, route, data=None, user=101):
        async with ClientSession() as client:
            async with client.request('GET' if data is None else 'POST', process.url + route,
                json=data, headers={'Authorization': 'tma ' + signed_data(user=user)}) as response:
                return response.status, await response.json()

    async def prepare(self, process):
        status, review = await self.http(process, '/api/customer/checkout/prepare',
                                         {'recipient_name': 'Аварийная проверка'})
        self.assertEqual(status, 200)
        return {'checkout_key': review['checkout_key'], 'intent': review['intent']}

    async def reserve(self, process):
        request = await self.prepare(process)
        status, order = await self.http(process, '/api/customer/checkout', request)
        self.assertEqual(status, 200)
        return order

    async def wait_job(self, attempts, state):
        async with asyncio.timeout(10):
            while True:
                rows = self.sql('SELECT * FROM refund_requests')
                if rows and rows[0]['attempts'] == attempts and rows[0]['state'] == state:
                    return rows[0]
                await asyncio.sleep(.05)

    async def test_10_real_stop_and_start_after_expiry_releases_once_within_two_intervals(self):
        async with self.server(duration=2) as process:
            order = await self.reserve(process)
            self.assertEqual(self.sql('SELECT on_hand,reserved FROM inventory_balances WHERE product_id=1'),
                             [{'on_hand': 1, 'reserved': 1}])
            self.assertEqual(self.sql('SELECT state FROM reservations')[0]['state'], 'active')
            await self.command(process, 'crash')
        deadline = datetime.fromisoformat(order['expires_at'].replace('Z', '+00:00'))
        await asyncio.sleep(max(0, (deadline - datetime.now(UTC)).total_seconds()) + .05)
        async with self.server() as process:
            ready = time.monotonic()
            status, value = await self.http(process, f"/api/customer/orders/{order['order_id']}")
            self.assertEqual((status, value['reservation']['state']), (200, 'released'))
            self.assertLess(time.monotonic() - ready, 2)
            self.assertEqual(self.sql('SELECT on_hand,reserved FROM inventory_balances WHERE product_id=1'),
                             [{'on_hand': 1, 'reserved': 0}])
            await self.command(process, 'crash')
        async with self.server():
            self.assertEqual(len(self.sql("SELECT * FROM inventory_movements WHERE type='release'")), 1)
            self.assertEqual(self.sql('SELECT * FROM financial_operations'), [])
        print('scenario=10 expected=release_once stock=1/0/1 actual=release_once stock=1/0/1 real_exits=2', flush=True)

    async def test_11_late_job_transient_error_lost_success_and_two_restart_workers(self):
        for repeat in range(5):
            if repeat:
                await self.prepare_lab(self.path.parent.parent / f'late-{repeat}')
            with self.subTest(repeat=repeat + 1):
                await self.late_job_recovery()
                print(f'scenario=11 fresh_trial={repeat + 1}/5 result=OK', flush=True)

    async def late_job_recovery(self):
        with closing(sqlite3.connect(self.external)) as db, db:
            db.execute('UPDATE faults SET failures=1,lost=1')
        async with self.server(hold_worker=True) as process:
            order = await self.reserve(process)
            payment = await self.repository.prepare_payment(101, order['order_id'])
            self.assertEqual((await self.http(process,
                f"/api/customer/orders/{order['order_id']}/cancel", {}))[0], 200)
            late = datetime.fromisoformat(order['expires_at'].replace('Z', '+00:00'))
            await self.command(process, 'clock', value=late.isoformat())
            update = {'update_id': 10, 'message': {'message_id': 10, 'date': NOW.isoformat(),
                'from': {'id': 101, 'first_name': 'Учебный', 'is_bot': False},
                'chat': {'id': 101, 'type': 'private'}, 'successful_payment': {
                    'invoice_payload': payment['payload'], 'currency': 'RUB',
                    'total_amount': order['total_kopecks'], 'telegram_payment_charge_id': 'tg-lab',
                    'provider_payment_charge_id': 'provider-lab'}}}
            await self.command(process, 'pay_and_stop', update=update)
        first = self.sql('SELECT * FROM refund_requests')[0]
        self.assertEqual((first['state'], first['attempts']), ('queued', 0))
        self.assertEqual(self.sql('SELECT * FROM requests', external=True), [])
        self.assertEqual(len(self.sql("SELECT * FROM financial_operations WHERE type='receipt'")), 1)
        async with self.server(late) as process:
            failed = await self.wait_job(1, 'unknown')
            self.assertEqual(failed['message_code'], 'provider')
            self.assertEqual(self.sql('SELECT * FROM refunds', external=True), [])
            await self.command(process, 'crash')
        retry = datetime.fromisoformat(failed['next_attempt_at'].replace('Z', '+00:00'))
        async with self.server(retry) as process:
            lost = await self.wait_job(2, 'unknown')
            self.assertEqual(len(self.sql('SELECT * FROM refunds', external=True)), 1)
            self.assertEqual(len(self.sql("SELECT * FROM financial_operations WHERE type='refund'")), 0)
            await self.command(process, 'crash')
        before = len(self.sql('SELECT * FROM requests', external=True))
        retry = datetime.fromisoformat(lost['next_attempt_at'].replace('Z', '+00:00'))
        async with self.server(retry, hold_worker=True) as one, self.server(retry, hold_worker=True) as two:
            self.assertNotEqual(one.runtime_pid, two.runtime_pid)
            await asyncio.gather(self.command(one, 'workers'), self.command(two, 'workers'))
            done = await self.wait_job(3, 'succeeded')
            self.assertEqual(done['idempotency_key'], first['idempotency_key'])
            self.assertIsNone(done['next_attempt_at'])
            # Both HTTP applications run a worker. A fresh start and repeated checks
            # adopt the persisted provider result; they cannot create a second POST.
            for child in (one, two):
                self.assertEqual((await self.http(child, f"/api/orders/{order['order_id']}", user=202))[0], 200)
            later = self.sql('SELECT * FROM requests', external=True)[before:]
            self.assertTrue(later)
            self.assertTrue(all(row['method'] == 'GET' for row in later))
        self.assertEqual(len(self.sql('SELECT * FROM refunds', external=True)), 1)
        posts = self.sql("SELECT * FROM requests WHERE method='POST'", external=True)
        self.assertEqual(len(posts), 2)
        self.assertEqual({row['key'] for row in posts}, {first['idempotency_key']})
        self.assertEqual([(r['type'], r['amount_kopecks']) for r in self.sql(
            'SELECT type,amount_kopecks FROM financial_operations ORDER BY id')],
            [('receipt', order['total_kopecks']), ('refund', order['total_kopecks'])])
        self.assertEqual(self.sql('SELECT on_hand,reserved FROM inventory_balances WHERE product_id=1'),
                         [{'on_hand': 1, 'reserved': 0}])
        self.assertEqual(self.sql("SELECT * FROM inventory_movements WHERE type IN ('consume','refund')"), [])
        self.assertEqual(self.sql('SELECT accepted_sale,sale_state FROM order_settlements'),
                         [{'accepted_sale': 0, 'sale_state': 'payment_conflict'}])
        print('scenario=11 expected=receipt1/refund1/external1 actual=receipt1/refund1/external1 attempts=3 posts=2 same_key=yes final_get_only=yes workers=2', flush=True)

    async def test_12_process_exit_during_checkout_rolls_back_then_same_key_finishes(self):
        async with self.server() as process:
            request = await self.prepare(process)
            await self.command(process, 'partial_checkout')
            with self.assertRaises(ClientError):
                await self.http(process, '/api/customer/checkout', request)
            event = json.loads(await asyncio.wait_for(process.stdout.readline(), 10))
            self.assertEqual((event['stopped'], event['pid']), ('partial_checkout', process.runtime_pid))
            await asyncio.wait_for(process.wait(), 10)
            self.assertEqual(process.returncode, 71)
        for table in ('orders', 'order_items', 'order_settlements', 'reservations',
                      'reservation_items', 'checkout_requests'):
            self.assertEqual(self.sql(f'SELECT * FROM {table}'), [], table)
        self.assertEqual(len(self.sql('SELECT * FROM cart_items')), 1)
        self.assertEqual(len(self.sql('SELECT * FROM checkout_drafts')), 1)
        self.assertEqual(len(self.sql('SELECT * FROM inventory_movements')), 1)
        async with self.server() as process:
            status, result = await self.http(process, '/api/customer/checkout', request)
            self.assertEqual(status, 200)
            self.assertEqual((await self.http(process, '/api/customer/checkout', request))[1], result)
        for table in ('orders', 'order_items', 'reservations', 'reservation_items', 'checkout_requests'):
            self.assertEqual(len(self.sql(f'SELECT * FROM {table}')), 1, table)
        self.assertEqual(self.sql('SELECT on_hand,reserved FROM inventory_balances WHERE product_id=1'),
                         [{'on_hand': 1, 'reserved': 1}])
        print('scenario=12 expected=rollback_then_complete_once actual=rollback_then_complete_once same_key=yes real_exit=71', flush=True)
