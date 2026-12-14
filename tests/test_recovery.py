"""Signed manager HTTP and durable queue scheduling on isolated SQLite."""

from datetime import timedelta

from aiohttp.test_utils import TestClient, TestServer
from test_refunds import FakeYooKassa
from test_web import NOW, WebTestCase, signed_data

from scentory.database.repository import Repository
from scentory.refunds import RefundService
from scentory.web import create_web_app
from scentory.yookassa import ProviderError


class RecoveryTests(WebTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.now = NOW
        self.provider = FakeYooKassa()
        self.service = RefundService(self.repository, self.provider, clock=lambda: self.now)
        await self.client.close()
        self.client = TestClient(TestServer(create_web_app(
            self.settings, self.repository, self.service, run_refund_worker=False)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_problem_list_is_protected_and_exposes_safe_persisted_schedule(self):
        response = await self.get('/api/refund-problems')
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['items'], [])
        order = await self.order(paid=True)

        async def unavailable(*args):
            raise ProviderError('secret-token-in-provider-error')

        self.provider.get_payment = unavailable
        await self.service.start(202, order, {'confirmed': True})
        response = await self.get('/api/refund-problems')
        body = await response.json()
        self.assertNotIn('secret-token', str(body))
        self.assertNotIn('idempotency_key', str(body))
        item = body['items'][0]
        self.assertEqual((item['order_id'], item['kind'], item['attempts']), (order, 'sale', 1))
        self.assertEqual(item['next_attempt_at'], '2026-10-16T12:00:30Z')
        self.assertIn('ЮKassa', item['message'])
        for auth, status in ((signed_data(user=101), 403), (signed_data(age=3601), 401)):
            self.assertEqual((await self.get('/api/refund-problems', auth)).status, status)
        self.assertEqual((await self.client.get('/api/refund-problems')).status, 401)

    async def test_repeated_checks_cannot_bypass_backoff_and_restart_keeps_schedule(self):
        order = await self.order(paid=True)
        calls = []

        async def unavailable(*args):
            calls.append('attempt')
            raise ProviderError('safe-only')

        self.provider.get_payment = unavailable
        await self.service.start(202, order, {'confirmed': True})
        for _ in range(5):
            await self.service.refresh(202, order)
        self.assertEqual(len(calls), 1)
        self.now += timedelta(seconds=30)
        await self.service.reconcile_pending()
        row = await self.repository.refund_for_order(order)
        self.assertEqual((row['attempts'], row['next_attempt_at']),
                         (2, '2026-10-16T12:01:30Z'))
        self.assertEqual(len(calls), 2)
        restarted = RefundService(Repository(self.path, self.settings.admin_ids), self.provider,
                                  clock=lambda: self.now)
        await restarted.reconcile_pending()
        self.assertEqual(len(calls), 2)

    async def test_canceled_refund_remains_in_problems_and_pages_have_no_overlap(self):
        self.provider.status = 'canceled'
        first = await self.order(paid=True)
        await self.service.start(202, first, {'confirmed': True})
        second = await self.order(paid=True)
        await self.repository.prepare_refund(202, second, self.provider.shop_id, self.now)
        page = await (await self.get('/api/refund-problems?limit=1')).json()
        self.assertEqual(page['items'][0]['order_id'], second)
        after = await (await self.get('/api/refund-problems?limit=1&cursor=' + page['next_cursor'])).json()
        self.assertEqual((after['items'][0]['order_id'], after['items'][0]['state']),
                         (first, 'canceled'))
        self.assertIsNone(after['next_cursor'])
        for query in ('limit=0', 'limit=101', 'cursor=-1', 'cursor=secret'):
            self.assertEqual((await self.get('/api/refund-problems?' + query)).status, 400)

    async def test_public_application_has_no_fault_clock_or_payment_control_routes(self):
        for route in ('/api/clock', '/api/crash', '/api/lab/payment',
                      '/api/customer/payment', '/api/customer/clock', '/api/customer/stop'):
            response = await self.client.post(route, headers={
                'Authorization': 'tma ' + signed_data(user=101)}, json={'status': 'succeeded'})
            self.assertIn(response.status, (403, 404))
        from recovery_server import lab_paths
        with self.assertRaises(ValueError):
            lab_paths(self.path.parent)
