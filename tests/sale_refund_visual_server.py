"""Private stdin fixture for accepted-sale refund QA; only temporary store data."""

import asyncio
import inspect
import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_stock_refunds import StockRefundTests  # noqa: E402
from test_web import signed_data  # noqa: E402

from scentory.database.connection import connect  # noqa: E402


async def main():
    case = StockRefundTests()
    try:
        await case.asyncSetUp()
        async with connect(case.path) as db:
            await db.execute("UPDATE products SET name=? WHERE id=11", (
                "Учебный аромат с очень длинным названием и описанием редкой композиции",))
            await db.commit()
        await case.stock(10)
        order = await case.reserve(quantity=3)
        case.wire_amount = 360000
        case.now = case.expiry(order) - timedelta(seconds=1)
        await case.pay(order)
        with case.transport:
            print(json.dumps({"url": str(case.client.make_url('/')), "initData": signed_data(),
                              "order_id": order['order_id']}), flush=True)
            while command := await asyncio.to_thread(sys.stdin.readline):
                command = command.strip()
                if command not in ('error', 'succeeded'):
                    raise ValueError('Unknown fixture command')
                case.wire_error = command == 'error'
                case.now += timedelta(minutes=30)
                if command == 'succeeded':
                    for refund in case.wire_refunds.values():
                        refund['status'] = 'succeeded'
                print(json.dumps({'ready': command}), flush=True)
    finally:
        await case.asyncTearDown()
        while case._cleanups:
            function, args, kwargs = case._cleanups.pop()
            value = function(*args, **kwargs)
            if inspect.isawaitable(value):
                await value


if __name__ == '__main__':
    asyncio.run(main())
