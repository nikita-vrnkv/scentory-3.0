"""SQLite-backed external transport, imported only by the isolated recovery stand."""

import asyncio
import json
import sqlite3
from contextlib import closing
from urllib.parse import unquote, urlsplit


def initialize_provider(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript('''
            CREATE TABLE payments (id TEXT PRIMARY KEY, amount INTEGER NOT NULL);
            CREATE TABLE refunds (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE requests (id INTEGER PRIMARY KEY, method TEXT, route TEXT, key TEXT);
            CREATE TABLE faults (id INTEGER PRIMARY KEY, failures INTEGER, lost INTEGER);
            INSERT INTO faults VALUES (1,0,0);
            CREATE TABLE mode (status TEXT NOT NULL);
            INSERT INTO mode VALUES ('succeeded');
            CREATE TABLE payment_states (id TEXT PRIMARY KEY, status TEXT NOT NULL);
        ''')


def transport_for(path, delay=0):
    class Response:
        status = 200

        def __init__(self, method, url, options):
            self.method, self.route, self.options = method, unquote(urlsplit(url).path), options

        async def __aenter__(self):
            if delay:
                await asyncio.sleep(delay)
            route = self.route.removeprefix('/v3/')
            key = self.options.get('headers', {}).get('Idempotence-Key')
            # This database belongs to the external simulator, not the shop transaction.
            with closing(sqlite3.connect(path, timeout=5)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('INSERT INTO requests (method,route,key) VALUES (?,?,?)',
                           (self.method, route, key))
                if route.startswith('payments/'):
                    payment = route.split('/')[1]
                    amount = db.execute('SELECT amount FROM payments WHERE id=?', (payment,)).fetchone()[0]
                    state = db.execute('SELECT status FROM payment_states WHERE id=?', (payment,)).fetchone()
                    self.value = {'id': payment, 'test': True, 'status': state[0] if state else 'succeeded',
                        'recipient': {'account_id': '100500'}, 'refundable': True,
                        'amount': {'value': f'{amount // 100}.{amount % 100:02}', 'currency': 'RUB'}}
                elif self.method == 'POST':
                    failures, lost = db.execute('SELECT failures,lost FROM faults WHERE id=1').fetchone()
                    if failures:
                        db.execute('UPDATE faults SET failures=failures-1 WHERE id=1')
                        db.commit()
                        raise TimeoutError('synthetic transport unavailable')
                    previous = db.execute('SELECT value FROM refunds WHERE key=?', (key,)).fetchone()
                    status = db.execute('SELECT status FROM mode').fetchone()[0]
                    self.value = json.loads(previous[0]) if previous else {
                        'id': 'lab-' + key, **self.options['json'], 'status': status}
                    db.execute('INSERT OR IGNORE INTO refunds (key,value) VALUES (?,?)',
                               (key, json.dumps(self.value)))
                    if lost:
                        db.execute('UPDATE faults SET lost=lost-1 WHERE id=1')
                        db.commit()
                        raise TimeoutError('synthetic committed response lost')
                elif route == 'refunds':
                    payment = self.options['params']['payment_id']
                    values = [json.loads(row[0]) for row in db.execute('SELECT value FROM refunds')]
                    self.value = {'type': 'list', 'items': [v for v in values if v['payment_id'] == payment]}
                else:
                    refund_id = route.split('/')[1]
                    values = [json.loads(row[0]) for row in db.execute('SELECT value FROM refunds')]
                    self.value = next(v for v in values if v['id'] == refund_id)
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return self.value

    class Transport:
        def __init__(self, **options):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def request(self, method, url, **options):
            return Response(method, url, options)

    return Transport
