"""Isolated HTTP/client fixture with transport replacement and private stdin only."""

import asyncio
import inspect
import json
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_stock_refunds import StockRefundTests  # noqa: E402
from test_web import signed_data  # noqa: E402


async def main():
    case = StockRefundTests()
    try:
        await case.asyncSetUp()
        order = await case.sale()
        case.wire_error = True
        with case.transport:
            await case.refund(order)
            print(json.dumps({'url': str(case.client.make_url('/')), 'initData': signed_data(),
                              'order_id': order['order_id']}), flush=True)
            while line := await asyncio.to_thread(sys.stdin.readline):
                if line.strip() != 'resolve':
                    raise ValueError('Unknown private command')
                case.now += timedelta(seconds=30)
                case.wire_error, case.wire_status = False, 'succeeded'
                await case.service.reconcile(order['order_id'])
                print(json.dumps({'ok': True}), flush=True)
    finally:
        await case.asyncTearDown()
        while case._cleanups:
            function, args, kwargs = case._cleanups.pop()
            result = function(*args, **kwargs)
            if inspect.isawaitable(result):
                await result


if __name__ == '__main__':
    asyncio.run(main())
