"""Isolated visual fixture: temporary SQLite, real dispatcher/API, no .env or live network.

The subprocess protocol uses stdin/stdout, never test routes in the production app.
Synthetic initData goes only to the parent test process and its browser init script.
"""

import asyncio
import inspect
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import test_journey  # noqa: E402
import test_web  # noqa: E402


async def main():
    case = test_journey.JourneyTests()
    try:
        await case.asyncSetUp()
        print(json.dumps({"url": str(case.client.make_url("/")),
                          "initData": test_web.signed_data(),
                          "expired": test_web.signed_data(age=3601)}), flush=True)
        while command := await asyncio.to_thread(sys.stdin.readline):
            if command.strip() == "reserve":
                order_id = await case.checkout(product=1, name="Покупатель длинного названия")
                print(json.dumps({"reserved_order": order_id}), flush=True)
                continue
            if command.strip() != "seed":
                raise ValueError("Unknown visual fixture command")
            order_id = await case.checkout()
            await case.send(f"pay:{order_id}")
            await case.payment_event(case.invoices[-1], when=test_web.NOW)
            await case.mutate("/api/expenses", case.expense())
            await case.mutate("/api/expenses/id/1", case.expense(
                idempotency_key="visual-edit-0001", expected_revision=1, amount="150",
                description="Уточнённая упаковка Dior и сопроводительная записка"), method="put")
            await case.mutate(f"/api/orders/{order_id}/refund", {"confirmed": True})
            await case.checkout(product=1, name="Покупатель длинного названия")
            print(json.dumps({"seeded": True}), flush=True)
    finally:
        await case.asyncTearDown()
        # The fixture lives in this event loop, outside unittest's loop runner.
        # Execute the registered LIFO cleanup stack, awaiting async callbacks.
        while case._cleanups:
            function, args, kwargs = case._cleanups.pop()
            result = function(*args, **kwargs)
            if inspect.isawaitable(result):
                await result


if __name__ == "__main__":
    asyncio.run(main())
