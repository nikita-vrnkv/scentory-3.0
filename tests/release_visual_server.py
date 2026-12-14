"""Temporary signed-HTTP fixture for the cancellation button; no external requests."""

import asyncio
import inspect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_web import WebTestCase, signed_data  # noqa: E402

from scentory.database.connection import connect  # noqa: E402


async def main():
    case = WebTestCase()
    try:
        await case.asyncSetUp()
        async with connect(case.path) as db:
            await db.execute("UPDATE products SET name=? WHERE id=2", (
                "Учебный аромат с очень длинным названием и описанием редкой композиции",))
            await db.commit()
        order_id = await case.order()
        print(json.dumps({"url": str(case.client.make_url('/')), "initData": signed_data(),
                          "order_id": order_id}), flush=True)
        await asyncio.to_thread(sys.stdin.readline)
    finally:
        await case.asyncTearDown()
        while case._cleanups:
            function, args, kwargs = case._cleanups.pop()
            value = function(*args, **kwargs)
            if inspect.isawaitable(value):
                await value


if __name__ == '__main__':
    asyncio.run(main())
