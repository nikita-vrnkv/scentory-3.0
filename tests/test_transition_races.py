"""Five fresh two-process races per scenario; signed HTTP, dispatcher and final money/stock."""

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

import support
from aiohttp import ClientSession
from test_web import signed_data
from test_yookassa import Response

from scentory.database.connection import connect, initialize_database
from scentory.database.repository import Repository
from scentory.refunds import RefundService
from scentory.yookassa import YooKassaClient


class TransitionRaceTests(support.DatabaseTestCase):
    @asynccontextmanager
    async def servers(self, path):
        children = []
        try:
            for _ in range(2):
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "tests/transition_server.py", str(path),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                children.append(process)
                ready = json.loads(await asyncio.wait_for(process.stdout.readline(), 20))
                process.fixture_url = ready["url"]
                process.fixture_pid = ready["pid"]
            # Windows venv python can have a launcher PID distinct from the runtime PID.
            self.assertNotEqual(children[0].fixture_pid, children[1].fixture_pid)
            yield children
        finally:
            for process in children:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except TimeoutError:
                    process.kill()
                    await process.wait()
                self.assertEqual(process.returncode, 0, (await process.stderr.read()).decode())

    async def command(self, process, data, barrier=None):
        if barrier:
            await barrier.wait()
        process.stdin.write((json.dumps(data) + "\n").encode())
        await process.stdin.drain()
        result = json.loads(await asyncio.wait_for(process.stdout.readline(), 15))
        self.assertTrue(result["ok"])

    async def http(self, url, path, *, data=None, barrier=None):
        async with ClientSession() as client:
            if barrier:
                # Establish the HTTP connection before joining the common start barrier.
                async with client.get(url + "/") as ready:
                    await ready.read()
                    self.assertEqual(ready.status, 200)
                await barrier.wait()
            async with client.request("GET" if data is None else "POST", url + path,
                headers={"Authorization": "tma " + signed_data(user=101)}, json=data) as response:
                return response.status, await response.json()

    async def refund(self, repository, order_id, amount, now):
        posts, values = [], {}

        class Transport:
            def __init__(self, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def request(self, method, url, **kwargs):
                route = unquote(urlsplit(url).path).removeprefix("/v3/")
                money = {"value": f"{amount // 100}.{amount % 100:02}", "currency": "RUB"}
                if route.startswith("payments/"):
                    return Response({"id": route.split("/")[1], "test": True, "status": "succeeded",
                        "refundable": True, "recipient": {"account_id": "100500"}, "amount": money})
                if method == "POST":
                    key = kwargs["headers"]["Idempotence-Key"]
                    posts.append(key)
                    values.setdefault(key, {"id": key, **kwargs["json"], "status": "succeeded"})
                    return Response(values[key])
                if route == "refunds":
                    return Response({"type": "list", "items": list(values.values())})
                return Response(values[route.split("/")[1]])

        service = RefundService(repository, YooKassaClient("100500", "test_synthetic"),
                                clock=lambda: now)
        with patch("scentory.yookassa.aiohttp.ClientSession", Transport):
            for _ in range(3):
                await service.reconcile(order_id)
        self.assertEqual(len(posts), 1)

    async def race(self, boundary, repeat):
        path = self.path.parent / f"race-{boundary}-{repeat}.sqlite3"
        await initialize_database(path)
        repository = Repository(path, frozenset({202}))
        await repository.register_user(101)
        await repository.receive_inventory(202, {"product_id": 1, "quantity": 1,
            "idempotency_key": "fresh-race-stock-0001"}, datetime.now(UTC))
        await repository.add_to_cart(101, 1)
        async with self.servers(path) as (http_process, payment_process):
            url = http_process.fixture_url
            status, review = await self.http(url, "/api/customer/checkout/prepare",
                                            data={"recipient_name": "Гонка"})
            self.assertEqual(status, 200)
            status, order = await self.http(url, "/api/customer/checkout", data={
                "checkout_key": review["checkout_key"], "intent": review["intent"]})
            self.assertEqual(status, 200)
            order_id, amount = order["order_id"], order["total_kopecks"]
            payment = await repository.prepare_payment(101, order_id)
            deadline = datetime.fromisoformat(order["expires_at"].replace("Z", "+00:00"))
            protected_clock = deadline if boundary else deadline - timedelta(seconds=1)
            for process in (http_process, payment_process):
                await self.command(process, {"clock": protected_clock.isoformat()})
            update = {"update_id": 10, "message": {"message_id": 10, "date": protected_clock.isoformat(),
                "from": {"id": 101, "first_name": "Гонка", "is_bot": False},
                "chat": {"id": 101, "type": "private"}, "successful_payment": {
                    "invoice_payload": payment["payload"], "currency": "RUB", "total_amount": amount,
                    "telegram_payment_charge_id": "tg-race", "provider_payment_charge_id": "provider-race"}}}
            barrier = asyncio.Barrier(2)
            cancel, _ = await asyncio.gather(
                self.http(url, f"/api/customer/orders/{order_id}/cancel", data={}, barrier=barrier),
                self.command(payment_process, {"update": update}, barrier))
            value = await repository.get_order(101, order_id)
            accepted = value["sale_state"] == "accepted"
            if boundary:
                self.assertFalse(accepted, "Deadline equality can never accept a sale")
            self.assertIn(value["sale_state"], ("accepted", "payment_conflict"))
            self.assertEqual(value["reservation"]["state"], "consumed" if accepted else "released")
            if accepted:
                self.assertEqual(cancel[0], 409)
                self.assertIsNone(value["refund"])
            else:
                self.assertIn(cancel[0], (200, 409))
                self.assertEqual(value["reservation"]["release_reason"],
                                 "expired" if boundary else "customer_cancelled")
                self.assertEqual(value["refund"]["kind"], "late_payment")
            winner_time = value["reservation"]["consumed_at" if accepted else "released_at"]
            self.assertEqual(winner_time, protected_clock.isoformat(timespec="microseconds").replace("+00:00", "Z"))
            self.assertEqual(value["sale_decided_at"], winner_time)
            # Repeat both losing and winning paths: the financial receipt and stock winner persist.
            await self.command(payment_process, {"update": update})
            self.assertEqual((await self.http(url, f"/api/customer/orders/{order_id}/cancel", data={}))[0], 409)
            if not accepted:
                await self.refund(repository, order_id, amount, protected_clock)
            value = await repository.get_order(101, order_id)
            async with connect(path) as db:
                balance = await (await db.execute("SELECT on_hand,reserved FROM inventory_balances "
                                                "WHERE product_id=1")).fetchone()
                self.assertEqual(tuple(balance), (0, 0) if accepted else (1, 0))
                moves = await (await db.execute("SELECT type,delta_on_hand,delta_reserved FROM "
                    "inventory_movements WHERE order_id=? AND type!='reserve'", (order_id,))).fetchall()
                self.assertEqual([tuple(row) for row in moves],
                                 [("consume", -1, -1)] if accepted else [("release", 0, -1)])
                self.assertEqual((await (await db.execute("SELECT COUNT(*) FROM financial_operations "
                    "WHERE type='receipt'")).fetchone())[0], 1)
            accounting_date = protected_clock.astimezone(ZoneInfo('Europe/Moscow')).date()
            summary = await repository.financial_summary(202, accounting_date, accounting_date)
            cost = 2700000 if accepted else 0
            self.assertEqual((summary.receipts, summary.refunds, summary.cost_of_sales,
                              summary.restored_cost), (amount, 0 if accepted else amount, cost, 0))
            self.assertEqual(value["payment_status"], "paid" if accepted else "refunded")
            print(f"race={'deadline' if boundary else 'before'} repeat={repeat + 1} "
                  f"processes=2 cancel_http={cancel[0]} winner={'consume' if accepted else 'release'} "
                  f"at={winner_time} stock={tuple(balance)} receipts=1 refunds={int(not accepted)}", flush=True)

    async def test_payment_against_cancel_before_deadline_five_fresh_two_process_races(self):
        for repeat in range(5):
            with self.subTest(repeat=repeat):
                await self.race(False, repeat)

    async def test_payment_against_release_at_deadline_five_fresh_two_process_races(self):
        for repeat in range(5):
            with self.subTest(repeat=repeat):
                await self.race(True, repeat)
