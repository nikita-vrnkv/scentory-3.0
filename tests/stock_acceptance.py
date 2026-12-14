"""Executable acceptance, real HTTP/SQLite/dispatcher and a durable transport simulator.

This is deliberately not a unittest launcher. Every case records the actual boundary
responses and persisted evidence before asserting the specification's outcome.
"""

import argparse
import asyncio
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import traceback
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp import ClientError, ClientSession
from recovery_provider import initialize_provider
from test_inventory_migration import historical_fixture, snapshot
from test_web import signed_data

from scentory.database.connection import initialize_database  # noqa: E402
from scentory.database.migrate import prepare_migration  # noqa: E402
from scentory.database.repository import Repository  # noqa: E402

PROJECT = Path(__file__).resolve().parents[1]
TRAINING = 11
START = datetime(2026, 10, 16, 12, tzinfo=UTC)
SOURCE_FILES = ('tests/stock_acceptance.py', 'tests/recovery_server.py', 'tests/recovery_provider.py')


def source_hashes():
    return {name: hashlib.sha256((PROJECT / name).read_bytes()).hexdigest() for name in SOURCE_FILES}


SOURCE_HASHES = source_hashes()


def check(actual, expected, explanation=''):
    if actual != expected:
        raise AssertionError(f'{explanation}: expected {expected!r}; actual {actual!r}')


def sql(path, statement, parameters=()):
    with closing(sqlite3.connect(path, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(statement, parameters).fetchall()]


class Lab:
    def __init__(self, root, seconds):
        self.root, self.seconds = root / 'recovery-lab', seconds
        self.store, self.external = self.root / 'store.sqlite3', self.root / 'provider.sqlite3'
        self.responses, self.processes, self.events = [], [], []
        self.now = START

    async def prepare(self, stock=1):
        self.root.mkdir(parents=True)
        (self.root / 'ISOLATED-LAB').write_text('synthetic-only\n', encoding='utf-8')
        await initialize_database(self.store)
        initialize_provider(self.external)
        sql(self.store, "INSERT INTO products (id,seed_key,name,description,volume_ml,price_kopecks,"
            "unit_cost_kopecks) VALUES (11,'TRAINING-1200','Учебный аромат 1200/700',"
            "'Только изолированная приёмка',10,120000,70000)")
        sql(self.store, 'INSERT INTO inventory_balances (product_id) VALUES (11)')
        self.repository = Repository(self.store, frozenset({202}), self.seconds)
        self.catalog = sql(self.store, 'SELECT * FROM products WHERE id<=10 ORDER BY id')
        self.initial = {'requested_stock': stock, 'opening_balances': {str(i): [0, 0, 0] for i in range(1, 12)},
                        'receipts': [], 'price_kopecks': 120000, 'cost_kopecks': 70000,
                        'product_id': 11, 'manager_telegram_id': 202, 'buyers': [],
                        'store': str(self.store), 'provider': str(self.external)}

    async def cart(self, user=101, quantity=1, product=TRAINING):
        await self.repository.register_user(user)
        if user not in self.initial['buyers']:
            self.initial['buyers'].append(user)
        for _ in range(quantity):
            await self.repository.add_to_cart(user, product)

    @asynccontextmanager
    async def server(self, *, now=None, duration=None, workers=False, frozen=True):
        check(source_hashes(), SOURCE_HASHES, 'Do not change acceptance sources during a run')
        process = await asyncio.create_subprocess_exec(sys.executable, 'tests/recovery_server.py',
            str(self.root), (now or self.now).isoformat(), str(duration or self.seconds),
            'run' if workers else 'hold', 'frozen' if frozen else 'wall', stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        runtime = None
        try:
            line = await asyncio.wait_for(process.stdout.readline(), 25)
            if not line:
                raise RuntimeError((await process.stderr.read()).decode())
            config = json.loads(line)
            runtime, process.url = config['pid'], config['url']
            process.runtime_pid = runtime
            self.processes.append({'launcher_pid': process.pid, 'runtime_pid': runtime,
                                   'url': process.url, 'server_clock': (now or self.now).isoformat()})
            yield process
        finally:
            if process.returncode is None:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    if runtime:
                        os.kill(runtime, signal.SIGTERM)
                    else:
                        process.kill()
                    await asyncio.wait_for(process.wait(), 10)
            errors = (await process.stderr.read()).decode(errors='replace')
            self.events.append({'exit': process.returncode, 'runtime_pid': runtime, 'stderr': errors})
            if process.returncode not in (0, 71):
                raise RuntimeError(f'Child exit {process.returncode}: {errors}')

    async def command(self, process, action, barrier=None, **data):
        if barrier:
            await barrier.wait()
        process.stdin.write((json.dumps({'action': action, **data}) + '\n').encode())
        await process.stdin.drain()
        if action == 'crash':
            await asyncio.wait_for(process.wait(), 15)
            check(process.returncode, 71, 'real process crash')
            return
        value = json.loads(await asyncio.wait_for(process.stdout.readline(), 20))
        self.events.append({'action': action, 'result': value})
        if action == 'pay_and_stop':
            check(value['stopped'], 'late_job_before_network')
            await asyncio.wait_for(process.wait(), 15)
            check(process.returncode, 71)
        else:
            check(value['ok'], True, action)
        return value

    async def http(self, process, route, data=None, user=101, barrier=None, auth='valid', method=None):
        headers = {'Authorization': 'tma ' + signed_data(user=user, age=3601 if auth == 'expired' else 0)}
        if auth == 'missing':
            headers = {}
        if auth == 'forged':
            headers['Authorization'] = 'tma ' + signed_data(user=user).replace('hash=', 'hash=00')
        async with ClientSession() as client:
            if barrier:
                async with client.get(process.url + '/') as ready:
                    await ready.read()
                    check(ready.status, 200, 'client connection ready')
                await barrier.wait()
            async with client.request(method or ('GET' if data is None else 'POST'),
                process.url + route, json=data, headers=headers) as response:
                body = await response.json()
                self.responses.append({'method': method or ('GET' if data is None else 'POST'),
                    'route': route, 'user': user, 'auth': auth, 'status': response.status,
                    'body': body})
                return response.status, body

    async def receipt(self, process, quantity, product=TRAINING):
        result = await self.http(process, '/api/inventory/receipts', {'product_id': product,
            'quantity': quantity, 'idempotency_key': f'initial-stock-{product:04d}'}, user=202)
        check(result[0], 201, 'explicit manager receipt')
        self.initial['receipts'].append({'product_id': product, 'quantity': quantity, 'http': result})

    async def request(self, process, user=101):
        status, review = await self.http(process, '/api/customer/checkout/prepare',
                                        {'recipient_name': f'Учебный {user}'}, user)
        check(status, 200, 'prepare checkout')
        return {'checkout_key': review['checkout_key'], 'intent': review['intent']}

    async def reserve(self, process, user=101, quantity=1):
        await self.cart(user, quantity)
        request = await self.request(process, user)
        status, order = await self.http(process, '/api/customer/checkout', request, user)
        check(status, 200, 'reserve')
        return {**order, 'user': user}

    async def payment_update(self, process, order):
        payment = (await self.command(process, 'invoice', user=order['user'], order_id=order['order_id']))['payment']
        return {'update_id': order['order_id'] + 100, 'message': {'message_id': order['order_id'],
            'date': START.isoformat(), 'from': {'id': order['user'], 'is_bot': False, 'first_name': 'Учебный'},
            'chat': {'id': order['user'], 'type': 'private'}, 'successful_payment': {
                'invoice_payload': payment['payload'], 'currency': 'RUB',
                'total_amount': order['total_kopecks'],
                'telegram_payment_charge_id': f"tg-{order['order_id']}",
                'provider_payment_charge_id': f"provider-{order['order_id']}"}}}

    async def pay(self, process, order, update=None, barrier=None, stop=False):
        update = update or await self.payment_update(process, order)
        await self.command(process, 'pay_and_stop' if stop else 'pay', barrier, update=update)
        return update

    async def clock(self, process, value):
        self.now = value
        await self.command(process, 'clock', value=value.isoformat())

    def balance(self, product=TRAINING):
        row = sql(self.store, 'SELECT on_hand,reserved FROM inventory_balances WHERE product_id=?', (product,))[0]
        return [row['on_hand'], row['reserved'], row['on_hand'] - row['reserved']]

    async def summary(self, process, start='2026-10-01', end='2026-11-30'):
        status, value = await self.http(process, f'/api/summary?start={start}&end={end}', user=202)
        check(status, 200)
        return {key: value[key] for key in ('receipts', 'refunds', 'cash_flow', 'cost_of_sales', 'restored_cost', 'result')}

    def provider_status(self, state):
        sql(self.external, 'UPDATE mode SET status=?', (state,))
        for row in sql(self.external, 'SELECT * FROM refunds'):
            value = json.loads(row['value'])
            value['status'] = state
            sql(self.external, 'UPDATE refunds SET value=? WHERE key=?', (json.dumps(value), row['key']))

    async def wait_job(self, attempts, state):
        async with asyncio.timeout(15):
            while True:
                rows = sql(self.store, 'SELECT * FROM refund_requests')
                if rows and rows[0]['attempts'] == attempts and rows[0]['state'] == state:
                    return rows[0]
                await asyncio.sleep(.05)

    def evidence(self):
        check(source_hashes(), SOURCE_HASHES, 'Evidence must use one frozen source version')
        tables = ('orders', 'order_items', 'reservations', 'reservation_items', 'order_settlements',
                  'inventory_movements', 'payments', 'financial_operations', 'refund_requests', 'checkout_requests')
        value = {name: sql(self.store, f'SELECT * FROM {name} ORDER BY rowid') for name in tables}
        value['balances'] = {str(row['product_id']): [row['on_hand'], row['reserved'], row['on_hand'] - row['reserved']]
                             for row in sql(self.store, 'SELECT * FROM inventory_balances')}
        value.update(initial=self.initial, responses=self.responses, processes=self.processes, events=self.events,
            provider={table: sql(self.external, f'SELECT * FROM {table}') for table in ('payments', 'payment_states', 'refunds', 'requests', 'faults')})
        check(sql(self.store, 'PRAGMA foreign_key_check'), [], 'foreign keys')
        check(sql(self.store, 'PRAGMA integrity_check')[0]['integrity_check'], 'ok')
        check(sql(self.store, 'SELECT * FROM inventory_balances WHERE on_hand<0 OR reserved<0 OR reserved>on_hand'), [])
        # A closed conservation proof links every balance to the movement ledger.
        check(sql(self.store, 'SELECT b.product_id FROM inventory_balances b LEFT JOIN inventory_movements m '
            'ON m.product_id=b.product_id GROUP BY b.product_id HAVING b.on_hand!=COALESCE(SUM(m.delta_on_hand),0) '
            'OR b.reserved!=COALESCE(SUM(m.delta_reserved),0)'), [], 'stock ledger conservation')
        check(sql(self.store, 'SELECT b.product_id FROM inventory_balances b WHERE b.reserved!='
            '(SELECT COALESCE(SUM(i.quantity),0) FROM reservation_items i JOIN reservations r '
            "ON r.id=i.reservation_id WHERE i.product_id=b.product_id AND r.state='active')"), [], 'active reserve sum')
        check(sql(self.store, 'SELECT * FROM products WHERE id<=10 ORDER BY id'), self.catalog, 'original ten catalog products')
        return value


def expiry(order):
    return datetime.fromisoformat(order['expires_at'].replace('Z', '+00:00'))


async def case1(lab, _):
    chain = []
    async with lab.server() as process:
        await lab.receipt(process, 10)
        chain.append(lab.balance())
        first = await lab.reserve(process, quantity=3)
        chain.append(lab.balance())
        await lab.pay(process, first)
        chain.append(lab.balance())
        second = await lab.reserve(process, 303, 2)
        chain.append(lab.balance())
        await lab.clock(process, expiry(second))
        await lab.command(process, 'expire')
        chain.append(lab.balance())
        baseline = await lab.summary(process)
        sql(lab.external, 'UPDATE faults SET failures=1')
        status, error = await lab.http(process, f"/api/orders/{first['order_id']}/refund", {'confirmed': True}, 202)
        check(status, 200)
        check(error['state'], 'unknown')
        check(lab.balance(), [7, 0, 7])
        check(await lab.summary(process), baseline, 'refund transport error must not change finance')
        await lab.clock(process, lab.now + timedelta(minutes=5))
        lab.provider_status('pending')
        await lab.command(process, 'reconcile', order_id=first['order_id'])
        check(sql(lab.store, 'SELECT state FROM refund_requests')[0]['state'], 'pending')
        check(lab.balance(), [7, 0, 7])
        check(await lab.summary(process), baseline, 'pending return')
        lab.provider_status('succeeded')
        await lab.clock(process, lab.now + timedelta(minutes=5))
        for _ in range(3):
            await lab.command(process, 'reconcile', order_id=first['order_id'])
        chain.append(lab.balance())
        check(chain, [[10, 0, 10], [10, 3, 7], [7, 0, 7], [7, 2, 5], [7, 0, 7], [10, 0, 10]], 'six balances')
        check(await lab.summary(process), dict(receipts=360000, refunds=360000, cash_flow=0, cost_of_sales=210000, restored_cost=210000, result=0))
    return {'chain': chain, 'ordinary_refund_error': error, 'before_refund': baseline}


async def shortage(lab, stock, buyers):
    # Real elapsed budget includes process startup and every client; no deadline near load.
    started = time.monotonic()
    async with lab.server(duration=max(lab.seconds, 3600)) as one, lab.server(duration=max(lab.seconds, 3600)) as two:
        await lab.receipt(one, stock)
        requests = []
        for i in range(buyers):
            user = 1000 + i
            await lab.cart(user)
            requests.append((user, await lab.request(one, user)))
        barrier = asyncio.Barrier(buyers)
        results = await asyncio.gather(*(lab.http(one if i % 2 else two,
            '/api/customer/checkout', request, user, barrier) for i, (user, request) in enumerate(requests)))
        check(sum(status == 200 for status, _ in results), min(stock, buyers))
        check(sum(status == 409 and value.get('error') == 'insufficient_stock' for status, value in results), max(0, buyers-stock))
        check(lab.balance(), [stock, min(stock, buyers), max(0, stock-buyers)])
        check(len(sql(lab.store, 'SELECT * FROM orders')), min(stock, buyers))
        elapsed = time.monotonic() - started
        if elapsed >= max(lab.seconds, 3600):
            raise AssertionError('Load exhausted reservation budget')
        check(len({one.runtime_pid, two.runtime_pid}), 2)
    return {'success': min(stock, buyers), 'insufficient_stock': max(0, buyers-stock),
            'clients_ready_at_barrier': buyers, 'server_processes': 2, 'elapsed_seconds': elapsed,
            'load_reservation_seconds': max(lab.seconds, 3600)}


async def case2(lab, _):
    return await shortage(lab, 1, 20)


async def case3(lab, _):
    return await shortage(lab, 10, 50)


async def case4(lab, _):
    async with lab.server() as process:
        await lab.receipt(process, 3)
        await lab.cart()
        await lab.cart(product=1)
        request = await lab.request(process)
        response = await lab.http(process, '/api/customer/checkout', request)
        check(response[0], 409)
        check(response[1]['error'], 'insufficient_stock')
        check(lab.balance(), [3, 0, 3])
        for table in ('orders', 'reservations', 'order_items', 'order_settlements'):
            check(sql(lab.store, f'SELECT * FROM {table}'), [])
        check(len(sql(lab.store, 'SELECT * FROM cart_items')), 2)
    return {'multi_item_response': response}


async def case5(lab, _):
    async with lab.server() as one, lab.server() as two:
        await lab.receipt(one, 2)
        await lab.cart()
        request = await lab.request(one)
        barrier = asyncio.Barrier(8)
        results = await asyncio.gather(*(lab.http(one if i%2 else two, '/api/customer/checkout', request, barrier=barrier) for i in range(8)))
        check([status for status, _ in results], [200]*8)
        check(len({json.dumps(value, sort_keys=True) for _, value in results}), 1)
        await lab.cart(quantity=2)
        check((await lab.http(one, '/api/customer/checkout', request))[1], results[0][1], 'old result after new cart')
        changed = json.loads(json.dumps(request))
        changed['intent']['items'][0]['quantity'] = 2
        check((await lab.http(two, '/api/customer/checkout', changed))[0], 409)
        check(lab.balance(), [2, 1, 1])
        check(len(sql(lab.store, 'SELECT * FROM orders')), 1)
    return {'identical_concurrent_results': len(results), 'changed_intent_status': 409}


async def case6(lab, _):
    async with lab.server() as one, lab.server() as two:
        await lab.receipt(one, 1)
        order = await lab.reserve(one)
        update = await lab.payment_update(one, order)
        for process in (one, two):
            await lab.clock(process, expiry(order) - timedelta(microseconds=1))
        barrier = asyncio.Barrier(2)
        # Independent dispatcher processes receive duplicate trusted success events.
        await asyncio.gather(lab.pay(one, order, update, barrier), lab.pay(two, order, update, barrier))
        for _ in range(3):
            await lab.pay(one, order, update)
        # Telegram has no canceled money event. Observe a stale canceled reply at
        # the actual provider GET boundary during a supported refund operation.
        # RefundService must reject it without reversing the durable accepted sale.
        sql(lab.external, 'INSERT INTO payment_states VALUES (?,?)', (f"provider-{order['order_id']}", 'canceled'))
        status, canceled = await lab.http(one, f"/api/orders/{order['order_id']}/refund", {'confirmed': True}, 202)
        check((status, canceled['state']), (200, 'error'))
        check(sql(lab.store, 'SELECT message_code FROM refund_requests')[0]['message_code'], 'mismatch')
        check((await lab.http(one, f"/api/customer/orders/{order['order_id']}", {'state': 'canceled'}))[0], 405)
        await lab.repository.record_invoice_failure(sql(lab.store, 'SELECT id FROM payments')[0]['id'], definite=True)
        check(lab.balance(), [0, 0, 0])
        check(len(sql(lab.store, "SELECT * FROM financial_operations WHERE type='receipt'")), 1)
        check(sql(lab.store, 'SELECT state FROM payments')[0]['state'], 'succeeded')
        check(sql(lab.store, 'SELECT sale_state FROM order_settlements')[0]['sale_state'], 'accepted')
        check(await lab.summary(one), dict(receipts=120000, refunds=0, cash_flow=120000, cost_of_sales=70000, restored_cost=0, result=50000))
        check(sql(lab.external, 'SELECT * FROM refunds'), [])
    return {'success_events': 5, 'provider_get_canceled': True, 'refund_validation': canceled,
            'canceled_public_status': 405, 'accepted_sale_unchanged': True}


async def case7(lab, _):
    async with lab.server() as one, lab.server() as two:
        await lab.receipt(one, 2)
        first = await lab.reserve(one)
        second = await lab.reserve(one, 303)
        barrier = asyncio.Barrier(2)
        results = await asyncio.gather(*(lab.http(p, f"/api/customer/orders/{first['order_id']}/cancel", {}, barrier=barrier) for p in (one, two)))
        check([s for s, _ in results], [200, 200])
        await lab.clock(one, expiry(second))
        await lab.command(one, 'expire')
        await lab.command(one, 'expire')
        check(lab.balance(), [2, 0, 2])
        check(len(sql(lab.store, "SELECT * FROM inventory_movements WHERE type='release'")), 2)
        check(sql(lab.store, 'SELECT * FROM financial_operations'), [])
    return {'double_cancel_status': [s for s, _ in results]}


async def case8(lab, boundary):
    async with lab.server() as one, lab.server() as two:
        await lab.receipt(one, 1)
        order = await lab.reserve(one)
        update = await lab.payment_update(one, order)
        protected = expiry(order) - timedelta(microseconds=1) if boundary == 'before' else expiry(order)
        for process in (one, two):
            await lab.clock(process, protected)
        barrier = asyncio.Barrier(2)
        canceled, _ = await asyncio.gather(lab.http(one, f"/api/customer/orders/{order['order_id']}/cancel", {}, barrier=barrier),
                                          lab.pay(two, order, update, barrier))
        value = sql(lab.store, 'SELECT * FROM order_settlements')[0]
        accepted = value['accepted_sale'] == 1
        if boundary == 'equal':
            check(accepted, False, 'equality always releases')
        check(value['sale_state'], 'accepted' if accepted else 'payment_conflict')
        if accepted:
            check(canceled[0], 409, 'cancel loses to accepted sale')
        elif canceled[0] not in (200, 409):
            raise AssertionError(f'Cancellation transport error: {canceled}')
        reservation = sql(lab.store, 'SELECT * FROM reservations')[0]
        at = reservation['consumed_at' if accepted else 'released_at']
        check(at, protected.isoformat(timespec='microseconds').replace('+00:00', 'Z'))
        await lab.pay(two, order, update)
        if not accepted:
            await lab.command(two, 'reconcile', order_id=order['order_id'])
        check(lab.balance(), [0, 0, 0] if accepted else [1, 0, 1])
        check([r['type'] for r in sql(lab.store, "SELECT type FROM inventory_movements WHERE type IN ('consume','release')")],
              ['consume' if accepted else 'release'])
        summary = await lab.summary(one)
        check(summary, dict(receipts=120000, refunds=0 if accepted else 120000, cash_flow=120000 if accepted else 0,
                            cost_of_sales=70000 if accepted else 0, restored_cost=0, result=50000 if accepted else 0))
    return {'boundary': boundary, 'winner': 'consume' if accepted else 'release', 'winner_time': at,
            'cancel_http': canceled[0], 'summary': summary}


async def late_ab(lab, next_month):
    async with lab.server() as process:
        await lab.receipt(process, 1)
        a = await lab.reserve(process)
        update_a = await lab.payment_update(process, a)
        await lab.clock(process, expiry(a))
        await lab.command(process, 'expire')
        b = await lab.reserve(process, 303)
        await lab.pay(process, b)
        await lab.pay(process, a, update_a)
        lab.provider_status('pending')
        await lab.command(process, 'reconcile', order_id=a['order_id'])
        before = await lab.summary(process)
        check(before, dict(receipts=240000, refunds=0, cash_flow=240000, cost_of_sales=70000, restored_cost=0, result=170000))
        check(sql(lab.store, 'SELECT state FROM refund_requests')[0]['state'], 'pending')
        lab.provider_status('succeeded')
        await lab.clock(process, datetime(2026, 11, 1, tzinfo=UTC) if next_month else lab.now + timedelta(minutes=5))
        for _ in range(5):
            await lab.command(process, 'reconcile', order_id=a['order_id'])
            await lab.pay(process, a, update_a)
        final = await lab.summary(process)
        check(final, dict(receipts=240000, refunds=120000, cash_flow=120000, cost_of_sales=70000, restored_cost=0, result=50000))
        check(lab.balance(), [0, 0, 0])
        check(sql(lab.store, 'SELECT sale_state FROM order_settlements WHERE order_id=?', (a['order_id'],))[0]['sale_state'], 'payment_conflict')
        check(sql(lab.store, 'SELECT sale_state FROM order_settlements WHERE order_id=?', (b['order_id'],))[0]['sale_state'], 'accepted')
        check(len(sql(lab.external, 'SELECT * FROM refunds')), 1)
        periods = {}
        if next_month:
            periods['october'] = await lab.summary(process, '2026-10-01', '2026-10-31')
            periods['november'] = await lab.summary(process, '2026-11-01', '2026-11-30')
            check(periods['october'], before)
            check(periods['november'], dict(receipts=0, refunds=120000, cash_flow=-120000, cost_of_sales=0, restored_cost=0, result=-120000))
    return {'A': a, 'B': b, 'pending_summary': before, 'final_summary': final, 'periods': periods}


async def case9(lab, _):
    return await late_ab(lab, False)


async def case10(lab, _):
    # Actual wall wait while process is dead; restart uses actual UTC, not a fake wait.
    lab.now = datetime.now(UTC)
    async with lab.server(duration=2, frozen=False) as process:
        await lab.receipt(process, 1)
        order = await lab.reserve(process)
        check(lab.balance(), [1, 1, 0])
        await lab.command(process, 'crash')
    await asyncio.sleep(max(0, (expiry(order) - datetime.now(UTC)).total_seconds()) + .05)
    started = time.monotonic()
    async with lab.server(now=datetime.now(UTC)) as process:
        elapsed = time.monotonic() - started
        # Startup time is recorded; the working interval begins when runner is ready.
        check(lab.balance(), [1, 0, 1])
        check(sql(lab.store, 'SELECT state FROM reservations')[0]['state'], 'released')
        await lab.command(process, 'crash')
    async with lab.server(now=datetime.now(UTC)):
        check(len(sql(lab.store, "SELECT * FROM inventory_movements WHERE type='release'")), 1)
    return {'wall_expiry': order['expires_at'], 'restart_to_ready_seconds': elapsed,
            'released_at_ready': True, 'working_intervals_bound': 2, 'real_exits': 2}


async def case11(lab, _):
    sql(lab.external, 'UPDATE faults SET failures=1,lost=1')
    async with lab.server() as process:
        await lab.receipt(process, 1)
        order = await lab.reserve(process)
        update = await lab.payment_update(process, order)
        check((await lab.http(process, f"/api/customer/orders/{order['order_id']}/cancel", {}))[0], 200)
        await lab.pay(process, order, update, stop=True)
    first = sql(lab.store, 'SELECT * FROM refund_requests')[0]
    check((first['state'], first['attempts']), ('queued', 0))
    check(sql(lab.external, 'SELECT * FROM requests'), [])
    checkpoints = [first]
    async with lab.server(workers=True) as process:
        failed = await lab.wait_job(1, 'unknown')
        checkpoints.append(failed)
        check(sql(lab.external, 'SELECT * FROM refunds'), [])
        await lab.command(process, 'crash')
    retry = datetime.fromisoformat(failed['next_attempt_at'].replace('Z', '+00:00'))
    async with lab.server(now=retry, workers=True) as process:
        lost = await lab.wait_job(2, 'unknown')
        checkpoints.append(lost)
        check(len(sql(lab.external, 'SELECT * FROM refunds')), 1)
        check(len(sql(lab.store, "SELECT * FROM financial_operations WHERE type='refund'")), 0)
        await lab.command(process, 'crash')
    retry = datetime.fromisoformat(lost['next_attempt_at'].replace('Z', '+00:00'))
    before = len(sql(lab.external, 'SELECT * FROM requests'))
    async with lab.server(now=retry) as one, lab.server(now=retry) as two:
        barrier = asyncio.Barrier(2)
        await asyncio.gather(*(lab.command(p, 'workers', barrier) for p in (one, two)))
        done = await lab.wait_job(3, 'succeeded')
        checkpoints.append(done)
        check(done['idempotency_key'], first['idempotency_key'])
        check(len({one.runtime_pid, two.runtime_pid}), 2)
    check({row['method'] for row in sql(lab.external, 'SELECT * FROM requests')[before:]}, {'GET'})
    check(len(sql(lab.external, 'SELECT * FROM refunds')), 1)
    check(len(sql(lab.external, "SELECT * FROM requests WHERE method='POST'")), 2)
    check([(r['type'], r['amount_kopecks']) for r in sql(lab.store, 'SELECT * FROM financial_operations ORDER BY id')], [('receipt', 120000), ('refund', 120000)])
    check(lab.balance(), [1, 0, 1])
    check(sql(lab.store, "SELECT * FROM inventory_movements WHERE type IN ('consume','refund')"), [])
    return {'restart_checkpoints': checkpoints, 'final_get_only': True}


async def case12(lab, _):
    async with lab.server() as process:
        await lab.receipt(process, 1)
        await lab.cart()
        request = await lab.request(process)
        await lab.command(process, 'partial_checkout')
        try:
            await lab.http(process, '/api/customer/checkout', request)
        except ClientError:
            pass
        else:
            raise AssertionError('Expected actual lost HTTP connection on process death')
        event = json.loads(await asyncio.wait_for(process.stdout.readline(), 15))
        check(event, {'stopped': 'partial_checkout', 'pid': process.runtime_pid})
        await asyncio.wait_for(process.wait(), 15)
        check(process.returncode, 71)
    rollback = {table: len(sql(lab.store, f'SELECT * FROM {table}')) for table in (
        'orders', 'order_items', 'order_settlements', 'reservations', 'reservation_items', 'checkout_requests')}
    check(set(rollback.values()), {0})
    check(len(sql(lab.store, 'SELECT * FROM cart_items')), 1)
    check(len(sql(lab.store, 'SELECT * FROM checkout_drafts')), 1)
    async with lab.server() as process:
        first = await lab.http(process, '/api/customer/checkout', request)
        check(first[0], 200)
        check(await lab.http(process, '/api/customer/checkout', request), first)
    check(lab.balance(), [1, 1, 0])
    check(len(sql(lab.store, 'SELECT * FROM orders')), 1)
    return {'crash_event': event, 'before_retry_counts': rollback, 'same_key': request['checkout_key']}


async def case13(lab, _):
    async with lab.server() as process:
        await lab.receipt(process, 2)
        order = await lab.reserve(process)
        await lab.cart(303)
        request = await lab.request(process, 303)
        baseline = lab.evidence()
        money = await lab.summary(process)
        manager = [('/api/inventory', None), ('/api/inventory/receipts', {'product_id': 11, 'quantity': 10, 'idempotency_key': 'unauthorized-receipt-0001'}),
            ('/api/inventory/receipts/initial-stock-0011', None), ('/api/orders', None),
            (f"/api/orders/{order['order_id']}", None), (f"/api/orders/{order['order_id']}/cancel", {}),
            (f"/api/orders/{order['order_id']}/refund", {'confirmed': True}),
            ('/api/refund-problems', None), ('/api/summary', None), ('/api/operations', None)]
        customer = [('/api/customer/checkout/prepare', {'recipient_name': 'Атака'}),
            ('/api/customer/checkout', request), (f"/api/customer/orders/{order['order_id']}", None),
            (f"/api/customer/orders/{order['order_id']}/cancel", {})]
        for route, data in manager + customer:
            for auth in ('missing', 'expired', 'forged'):
                check((await lab.http(process, route, data, auth=auth))[0], 401, f'{auth} {route}')
        for route, data in manager:
            check((await lab.http(process, route, data))[0], 403, route)
        for route in (f"/api/customer/orders/{order['order_id']}", f"/api/customer/orders/{order['order_id']}/cancel"):
            check((await lab.http(process, route, {} if route.endswith('cancel') else None, 303))[0], 404)
        for field in ('user_id', 'author_id', 'amount', 'total_kopecks', 'expires_at', 'reservation_seconds', 'on_hand', 'payment_status'):
            check((await lab.http(process, '/api/customer/checkout', {**request, field: 1}, 303))[0], 400, field)
            check((await lab.http(process, f"/api/customer/orders/{order['order_id']}/cancel", {field: 1}))[0], 400, field)
        for field in ('author_id', 'on_hand', 'reserved', 'occurred_at'):
            body = {'product_id': 11, 'quantity': 1, 'idempotency_key': 'tampered-receipt-0001', field: 101}
            check((await lab.http(process, '/api/inventory/receipts', body, 202))[0], 400, field)
        for field in ('amount', 'kind', 'author_id'):
            check((await lab.http(process, f"/api/orders/{order['order_id']}/refund", {'confirmed': True, field: 1}, 202))[0], 409)
        for route in ('/api/lab/clock', '/api/lab/pay', '/api/lab/crash', '/api/test/clock', '/api/customer/pay', '/api/customer/inventory'):
            check((await lab.http(process, route, {}, 202))[0], 404, 'no lab route')
        check((await lab.http(process, '/api/customer/checkout', request, 101))[0], 400, 'foreign checkout key')
        review = (await lab.http(process, '/api/customer/orders/' + str(order['order_id'])))[1]
        serialized = json.dumps(review)
        for secret in ('unit_cost_kopecks', 'cost_of_sales', 'provider_charge_id', 'restored_cost', 'idempotency_key', 'shop_id'):
            if secret in serialized:
                raise AssertionError(f'Customer HTTP leaks {secret}')
        for table in ('orders', 'order_items', 'reservations', 'inventory_movements', 'payments', 'financial_operations'):
            check(sql(lab.store, f'SELECT * FROM {table} ORDER BY rowid'), baseline[table], 'security unchanged ' + table)
        check(await lab.summary(process), money)
    return {'rejected_requests': sum(r['status'] >= 400 for r in lab.responses), 'finance_unchanged': money, 'customer_private_fields_absent': True}


async def boundary_after(lab, _):
    async with lab.server() as process:
        await lab.receipt(process, 1)
        order = await lab.reserve(process)
        update = await lab.payment_update(process, order)
        await lab.clock(process, expiry(order) + timedelta(seconds=1))
        # Do not run expiry scan: payment itself must release an expired active reserve.
        await lab.pay(process, order, update)
        check(sql(lab.store, 'SELECT sale_state FROM order_settlements')[0]['sale_state'], 'payment_conflict')
        await lab.command(process, 'reconcile', order_id=order['order_id'])
        check(lab.balance(), [1, 0, 1])
    return {'event_time': START.isoformat(), 'protected_time': lab.now.isoformat(), 'delayed_expiry_worker': True}


async def ordinary_next_month(lab, _):
    async with lab.server() as process:
        await lab.receipt(process, 1)
        order = await lab.reserve(process)
        await lab.pay(process, order)
        october = await lab.summary(process, '2026-10-01', '2026-10-31')
        await lab.clock(process, datetime(2026, 11, 1, tzinfo=UTC))
        status, refund = await lab.http(process, f"/api/orders/{order['order_id']}/refund", {'confirmed': True}, 202)
        check(status, 200)
        check(refund['state'], 'succeeded')
        for _ in range(3):
            await lab.command(process, 'reconcile', order_id=order['order_id'])
        november = await lab.summary(process, '2026-11-01', '2026-11-30')
        check(await lab.summary(process, '2026-10-01', '2026-10-31'), october)
        check(october, dict(receipts=120000, refunds=0, cash_flow=120000, cost_of_sales=70000, restored_cost=0, result=50000))
        check(november, dict(receipts=0, refunds=120000, cash_flow=-120000, cost_of_sales=0, restored_cost=70000, result=-50000))
        check(lab.balance(), [1, 0, 1])
    return {'october': october, 'november': november, 'stock_restored_once': True}


async def migration(lab, _):
    # Build an actual historical schema using the existing synthetic fixture; do not
    # inspect or copy the user's live database.
    historical_fixture(lab.store)
    lab.catalog = sql(lab.store, 'SELECT * FROM products WHERE id<=10 ORDER BY id')
    before = snapshot(lab.store)
    report = await prepare_migration(lab.store, lab.root/'backup.sqlite3', lab.root/'rehearsal.sqlite3')
    check(snapshot(lab.store), before)
    check(snapshot(lab.root/'backup.sqlite3'), before)
    for _ in range(2):
        await initialize_database(lab.store)
        after = snapshot(lab.store)
        for table in before:
            original = before[table]
            actual = after[table]
            check([r[:len(original[0])] for r in actual] if original else actual, original, 'migration ' + table)
    check(sql(lab.store, 'SELECT * FROM inventory_movements'), [])
    check(sql(lab.store, 'SELECT DISTINCT on_hand,reserved FROM inventory_balances'), [{'on_hand': 0, 'reserved': 0}])
    check(sql(lab.store, 'SELECT sale_state FROM order_settlements WHERE order_id=53')[0]['sale_state'], 'legacy_closed')
    # Public entry and original payment seam reject old payment, but a trusted old
    # success is preserved and returned without stock.
    async with lab.server() as process:
        from scentory.database.payments import PaymentError
        try:
            await lab.repository.prepare_payment(101, 53)
        except PaymentError:
            pass
        else:
            raise AssertionError('legacy pending still payable')
        check((await lab.http(process, '/api/customer/orders/53'))[1]['sale_state'], 'legacy_closed')
        order = {'order_id': 53, 'user': 101, 'total_kopecks': 1550000}
        update = {'update_id': 300, 'message': {'message_id': 300, 'date': START.isoformat(),
            'from': {'id': 101, 'is_bot': False, 'first_name': 'Старый учебный'},
            'chat': {'id': 101, 'type': 'private'}, 'successful_payment': {'invoice_payload': 'payload-3',
            'currency': 'RUB', 'total_amount': 1550000, 'telegram_payment_charge_id': 'legacy-late-tg',
            'provider_payment_charge_id': 'legacy-late-provider'}}}
        await lab.pay(process, order, update)
        await lab.command(process, 'reconcile', order_id=53)
        check(sql(lab.store, 'SELECT * FROM inventory_movements'), [])
        # A future ordinary return of a historical sale adds stock once, while the
        # already-refunded historical order never adds an artificial opening unit.
        sql(lab.external, 'INSERT INTO payments VALUES (?,?)', ('provider-1', 1550000))
        status, returned = await lab.http(process, '/api/orders/51/refund', {'confirmed': True}, 202)
        check((status, returned['state']), (200, 'succeeded'))
        await lab.http(process, '/api/orders/52', user=202)
        check(lab.balance(2), [1, 0, 1])
        check(len(sql(lab.store, 'SELECT * FROM inventory_movements')), 1)
    check(sql(lab.store, 'SELECT sale_state FROM order_settlements WHERE order_id=53')[0]['sale_state'], 'payment_conflict')
    return {'backup_rehearsal': report, 'preserved_table_count': len(before), 'migration_repeats': 2, 'legacy_pending_late_refund': True}


EXPECTED = {
    '1': '10/0/10 → 10/3/7 → 7/0/7 → 7/2/5 → 7/0/7 → 10/0/10; ordinary error/pending unchanged; restore once',
    '2': '1/20: one reserve, 19 insufficient_stock; 1/1/0; two processes and all clients ready',
    '3': '10/50: ten reserves, 40 insufficient_stock; 10/10/0; two processes and all clients ready',
    '4': 'A=3, B=0: reject whole order, A=3/0/3, no partial order; cart retained',
    '5': '8 identical concurrent requests: one order/result; changed intention conflicts; old key survives new cart',
    '6': '5 success events, late provider GET canceled rejected as mismatch: one receipt120000 and accepted consume, stock0/0/0',
    '7': 'double cancel and independent expiry release each once; no money; stock2/0/2',
    '8': 'before: consume OR release+full refund; equality: release+full refund; exact winner timestamp persisted',
    '9': 'A released, B sold, late A: receipt120000×2/refund120000, flow120000/cost70000/result50000, no restored goods',
    '10': 'real crash, wall expiry, startup release within two working1s intervals; restart does not repeat',
    '11': 'crash after saved job, provider failure, lost committed response, two restart workers: receipt1/refund1/external1, final GET only',
    '12': 'real exit inside unfinished checkout rolls back all; same HTTP key completes once after restart',
    '13': 'all new API role/signature/TTL/ownership/tampering refused; no data or finance change; no private cost/finance in customer HTTP',
    '9-next-month': 'pending240000/0/cost70000; Nov refund120000 without cost, combined flow120000/result50000',
    'after-deadline': 'server clock after deadline releases active reserve despite earlier provider event and delayed scan; full money refund',
    'ordinary-next-month': 'Oct receipt120000/cost70000/result50000 unchanged; Nov refund120000/restored70000/result-50000 and stock restored once',
    'migration': 'backup/rehearsal preserves history, repeat migration preserves all original columns; zero opening stock; closed legacy pending late refund',
    'parameter-load': 'parameterized stock/buyers; exact min reserves, ordinary shortage only; no expiry during load',
}
CASES = {str(i): globals()[f'case{i}'] for i in range(1, 14)}
CASES.update({'9-next-month': lambda lab, _: late_ab(lab, True), 'after-deadline': boundary_after,
              'ordinary-next-month': ordinary_next_month, 'migration': migration, 'parameter-load': None})


def save_report(path, report):
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + '\n', encoding='utf-8')
    lines = ['# Фактическая приёмка склада', '', f"UTC: {report['utc']}; параметры: `{report['parameters']}`.", '',
        'Суммы в копейках. Все личности синтетические, отдельная SQLite имитатора; публичная авторизация включена.', '',
        '| Сценарий / повтор | Ожидалось | Получено |', '| --- | --- | --- |']
    for case in report['scenarios']:
        fact = case.get('facts', case.get('error', ''))
        lines.append(f"| {case['scenario']} / {case['trial']} | {case['expected']} | **{case['status']}** {json.dumps(fact, ensure_ascii=False, default=str).replace('|', '/')} |")
    lines += ['', 'Полные ответы, учебные ID, строки SQLite, журнал, деньги и PID: [report.json](report.json).', '',
              'Telegram polling, HTTPS, тестовая ЮKassa и видеозапись: **не запущены**, локальная внешняя настройка не использована; публикации нет.']
    path.with_suffix('.md').write_text('\n'.join(lines) + '\n', encoding='utf-8')


async def run(args):
    if args.contract_smoke:
        root = Path(args.contract_smoke).resolve(strict=True)
        # This mode only creates a fresh named child; it never resets or deletes.
        root = root / 'acceptance-contract-smoke'
        root.mkdir(exist_ok=True)
        report_path = root.parent / 'report.json'
        selected = ['4']
    else:
        allowed = PROJECT / '.scratch' / 'stock-acceptance-lab' / 'recovery-lab' / 'store.sqlite3'
        supplied = Path(args.lab_database).resolve()
        if supplied != allowed or any(p.is_symlink() for p in allowed.parents):
            raise ValueError('Only the exact documented isolated lab database is allowed')
        root = allowed.parent.parent
        if (root / 'ISOLATED-LAB').read_text(encoding='utf-8') != 'synthetic-only\n':
            raise ValueError('Missing isolated lab marker')
        report_path = root / 'report.json'
        selected = list(CASES) if not args.scenarios else args.scenarios.split(',')
    report = {'utc': datetime.now(UTC).isoformat(), 'parameters': vars(args), 'scenarios': [],
              'source_sha256': SOURCE_HASHES,
              'external': {'telegram': 'NOT_RUN', 'https': 'NOT_RUN', 'yookassa': 'NOT_RUN', 'recording': 'NOT_RUN'}}
    failed = False
    for name in selected:
        trials = args.repeats if name in ('2', '3', '5', '6', '7', '8', '11', 'parameter-load') else 1
        variants = ('before', 'equal') if name == '8' else ('default',)
        for variant in variants:
            for trial in range(1, trials + 1):
                lab = Lab(root if name == '1' else root / f'case-{name}-{variant}-{trial}', args.seconds)
                case = {'scenario': name, 'variant': variant, 'trial': trial, 'expected': EXPECTED[name], 'status': 'FAIL'}
                try:
                    await lab.prepare(stock=10 if name in ('1', '3') else args.stock if name == 'parameter-load' else 1)
                    if name == 'parameter-load':
                        facts = await shortage(lab, args.stock, args.buyers)
                    else:
                        facts = await CASES[name](lab, variant)
                    case['facts'] = facts
                    case['actual'] = lab.evidence()
                    case['status'] = 'PASS'
                except Exception as error:
                    failed = True
                    case['error'] = f'{type(error).__name__}: {error}'
                    case['traceback'] = traceback.format_exc()
                    try:
                        case['actual'] = lab.evidence()
                    except Exception:
                        pass
                report['scenarios'].append(case)
                save_report(report_path, report)
                print(f"scenario={name} variant={variant} fresh_trial={trial}/{trials} {case['status']} "
                      f"expected={case['expected']} actual={json.dumps(case.get('facts', case.get('error')), ensure_ascii=True, default=str)}", flush=True)
                if case['status'] == 'FAIL':
                    print(case['traceback'], file=sys.stderr, flush=True)
    print(f'report={report_path} status={"FAIL" if failed else "PASS"}', flush=True)
    return 1 if failed else 0


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lab-database')
    parser.add_argument('--stock', type=int, default=10)
    parser.add_argument('--buyers', type=int, default=50)
    parser.add_argument('--seconds', type=int, default=120)
    parser.add_argument('--repeats', type=int, default=5)
    parser.add_argument('--scenarios', help='Targeted development run; omitted means complete acceptance')
    parser.add_argument('--contract-smoke', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.scenarios and any(name not in CASES for name in args.scenarios.split(',')):
        parser.error('unknown scenario')
    if (not args.lab_database and not args.contract_smoke) or not (1 <= args.stock <= 1000 and 1 <= args.buyers <= 200
            and 1 <= args.seconds <= 86400 and args.repeats >= 5):
        parser.error('explicit lab database and valid parameters required (at least five repeats)')
    try:
        return asyncio.run(run(args))
    except Exception as error:
        parser.error(str(error))


if __name__ == '__main__':
    sys.exit(main())
