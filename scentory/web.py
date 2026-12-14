"""Same-origin financial HTTP API and Mini App."""

import logging
import re
import sqlite3
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path

from aiohttp import web

from scentory.database.cancellations import CancellationError, CancellationNotFound
from scentory.database.expenses import ExpenseConflict, ExpenseNotFound, ExpenseValidationError
from scentory.database.inventory import InventoryConflict, InventoryValidationError
from scentory.database.refunds import RefundError
from scentory.database.reservations import CheckoutConflict, CheckoutError, normalized_intent
from scentory.finance import current_month, utc_boundaries
from scentory.formatting import format_summary
from scentory.refunds import RefundService, refund_lifecycle
from scentory.reservation_worker import reservation_lifecycle
from scentory.web_auth import AuthenticationError, validate_init_data
from scentory.yookassa import YooKassaClient

STATIC = Path(__file__).with_name("static")
USER_ID = web.RequestKey("user_id", int)
REFUNDS = web.AppKey("refunds", RefundService)
logger = logging.getLogger("scentory")


def utc_now():
    return datetime.now(UTC)


def period(query):
    if "start" not in query and "end" not in query:
        return current_month(utc_now())
    if any(
        not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", query.get(key, ""))
        for key in ("start", "end")
    ):
        raise ValueError("Укажите обе даты в формате ГГГГ-ММ-ДД.")
    start, end = date.fromisoformat(query["start"]), date.fromisoformat(query["end"])
    utc_boundaries(start, end)
    return start, end


def create_web_app(settings, repository, refund_service=None, *, run_refund_worker=True):
    @web.middleware
    async def boundary(request, handler):
        try:
            if request.path.startswith("/api/"):
                header = request.headers.getall("Authorization", [])
                if len(header) != 1 or not header[0].startswith("tma "):
                    raise AuthenticationError()
                request[USER_ID] = validate_init_data(
                    header[0][4:],
                    settings.bot_token,
                    int(utc_now().timestamp()),
                    settings.mini_app_auth_ttl,
                )
                if not request.path.startswith("/api/customer/") and not settings.is_admin(request[USER_ID]):
                    raise PermissionError
                if len(request.query) != len(set(request.query)):
                    raise ValueError("Параметры не должны повторяться.")
            response = await handler(request)
        except AuthenticationError as error:
            response = web.json_response({"error": error.code}, status=401)
        except PermissionError:
            response = web.json_response({"error": "forbidden"}, status=403)
        except CancellationNotFound:
            response = web.json_response({"error": "not_found"}, status=404)
        except CancellationError as error:
            response = web.json_response({"error": "cannot_cancel", "message": str(error)}, status=409)
        except CheckoutConflict as error:
            response = web.json_response({"error": "checkout_conflict", "message": str(error)}, status=409)
        except CheckoutError as error:
            response = web.json_response({"error": "invalid_checkout", "message": str(error)}, status=400)
        except InventoryConflict:
            response = web.json_response({"error": "inventory_conflict"}, status=409)
        except InventoryValidationError as error:
            response = web.json_response(
                {"error": "invalid_inventory", "message": str(error)}, status=400)
        except ExpenseConflict:
            response = web.json_response({"error": "expense_conflict"}, status=409)
        except RefundError as error:
            response = web.json_response({"error": "refund_unavailable", "message": str(error)}, status=409)
        except ExpenseNotFound:
            response = web.json_response({"error": "not_found"}, status=404)
        except ExpenseValidationError as error:
            response = web.json_response(
                {"error": "invalid_expense", "message": str(error)}, status=400
            )
        except (ValueError, OverflowError):
            response = web.json_response(
                {"error": "invalid_request", "message": "Проверьте даты, фильтры и страницу."},
                status=400,
            )
        except web.HTTPException as error:
            response = web.json_response(
                {"error": "not_found" if error.status == 404 else "http_error"}, status=error.status
            )
        except (sqlite3.Error, OSError):
            response = web.json_response({"error": "unavailable"}, status=503)
        except Exception as error:
            logger.error("Ошибка финансового HTTP API (%s).", type(error).__name__)
            response = web.json_response({"error": "server_error"}, status=500)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    async def summary(request):
        value = await repository.financial_summary(request[USER_ID], *period(request.query))
        data = asdict(value)
        data.update(
            start=value.start.isoformat(),
            end=value.end.isoformat(),
            cash_flow=value.cash_flow,
            result=value.result,
            text=format_summary(value),
            timezone="Europe/Moscow",
            currency="RUB",
        )
        return web.json_response(data)

    def page_args(request):
        return {
            "limit": int(request.query.get("limit", "20")),
            "cursor": request.query.get("cursor"),
        }

    async def orders(request):
        return web.json_response(
            await repository.finance_orders(
                request[USER_ID],
                **page_args(request),
                payment_status=request.query.get("payment_status"),
            )
        )

    async def order(request):
        order_id = int(request.match_info["id"])
        if request.app.get(REFUNDS):
            await request.app[REFUNDS].refresh(request[USER_ID], order_id)
        value = await repository.finance_order(request[USER_ID], order_id)
        if value is None:
            raise web.HTTPNotFound()
        return web.json_response(value)

    async def create_refund(request):
        if not request.app.get(REFUNDS):
            raise RefundError("Возвраты не настроены. Заполните ключи тестового магазина на сервере.")
        return web.json_response(await request.app[REFUNDS].start(
            request[USER_ID], int(request.match_info["id"]), await request.json()))

    async def refund_problems(request):
        return web.json_response(await repository.refund_problems(
            request[USER_ID], **page_args(request)))

    async def operations(request):
        start, end = period(request.query)
        value = await repository.finance_operations(
            request[USER_ID],
            start,
            end,
            **page_args(request),
            operation_type=request.query.get("type"),
        )
        value.update(start=start.isoformat(), end=end.isoformat(), timezone="Europe/Moscow")
        return web.json_response(value)

    async def static_file(request):
        name = request.match_info.get("name", "index.html")
        if name not in ("index.html", "app.js", "style.css"):
            raise web.HTTPNotFound()
        return web.FileResponse(STATIC / name)

    async def create_expense(request):
        data = await request.json()
        value, created = await repository.create_expense(request[USER_ID], data, utc_now())
        return web.json_response(value, status=201 if created else 200)

    async def find_expense(request):
        value = await repository.find_expense(request[USER_ID], request.match_info["key"])
        if value is None:
            raise web.HTTPNotFound()
        return web.json_response(value)

    async def expense_detail(request):
        return web.json_response(await repository.expense_detail(
            request[USER_ID], int(request.match_info["id"])))

    async def expense_change(request):
        return web.json_response(await repository.change_expense(
            request[USER_ID], int(request.match_info["id"]), await request.json(), utc_now(),
            cancel=request.path.endswith("/cancel")))

    async def find_change(request):
        return web.json_response(await repository.find_expense_change(
            request[USER_ID], int(request.match_info["id"]), request.match_info["key"]))

    async def inventory(request):
        return web.json_response(await repository.inventory(request[USER_ID]))

    async def receive_inventory(request):
        value, created = await repository.receive_inventory(
            request[USER_ID], await request.json(), utc_now())
        return web.json_response(value, status=201 if created else 200)

    async def find_inventory_receipt(request):
        value = await repository.find_inventory_receipt(request[USER_ID], request.match_info["key"])
        if value is None:
            raise web.HTTPNotFound()
        return web.json_response(value)

    async def customer_prepare(request):
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"recipient_name"}:
            raise CheckoutError("Введите имя получателя.")
        await repository.begin_checkout(request[USER_ID])
        review = await repository.prepare_checkout(request[USER_ID], data["recipient_name"])
        intent = normalized_intent({"recipient_name": review["recipient_name"], "items": [
            {"product_id": i["product_id"], "quantity": i["quantity"]} for i in review["items"]]})
        return web.json_response({"checkout_key": review["checkout_key"], "intent": intent,
                                  "total_kopecks": review["total_kopecks"], "items": [
                                      {k: v for k, v in i.items() if k != "unit_cost_kopecks"}
                                      for i in review["items"]]})

    async def customer_checkout(request):
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"checkout_key", "intent"}:
            raise CheckoutError("Передайте ключ и подтверждённое намерение.")
        if data["intent"] is None:
            raise CheckoutError("Передайте подтверждённое намерение.")
        value = await repository.checkout_result(request[USER_ID], data["checkout_key"], data["intent"])
        return web.json_response(value, status=409 if value.get("error") else 200)

    async def customer_order(request):
        value = await repository.get_order(request[USER_ID], int(request.match_info["id"]))
        if value is None:
            raise web.HTTPNotFound()
        for item in value["items"]:
            item.pop("unit_cost_kopecks", None)
        value.pop("provider_charge_id", None)
        return web.json_response(value)

    async def cancel_order(request):
        data = await request.json()
        if not isinstance(data, dict) or data:
            raise ValueError("Отмена не принимает срок или состояние.")
        return web.json_response(await repository.cancel_order(
            request[USER_ID], int(request.match_info["id"]),
            manager=not request.path.startswith("/api/customer/")))

    app = web.Application(middlewares=[boundary])
    app.cleanup_ctx.append(reservation_lifecycle(repository, settings.reservation_check_seconds))
    if refund_service is None and settings.yookassa_shop_id:
        refund_service = RefundService(repository, YooKassaClient(
            settings.yookassa_shop_id, settings.yookassa_secret_key))
    if refund_service:
        app[REFUNDS] = refund_service
        if run_refund_worker:
            app.cleanup_ctx.append(refund_lifecycle(refund_service))
    app.router.add_get('/api/refund-problems', refund_problems)
    app.router.add_get("/api/summary", summary)
    app.router.add_post("/api/customer/checkout/prepare", customer_prepare)
    app.router.add_post("/api/customer/checkout", customer_checkout)
    app.router.add_get("/api/customer/orders/{id}", customer_order)
    app.router.add_post("/api/customer/orders/{id}/cancel", cancel_order)
    app.router.add_get("/api/inventory", inventory)
    app.router.add_post("/api/inventory/receipts", receive_inventory)
    app.router.add_get("/api/inventory/receipts/{key}", find_inventory_receipt)
    app.router.add_get("/api/orders", orders)
    app.router.add_get("/api/orders/{id}", order)
    app.router.add_post("/api/orders/{id}/cancel", cancel_order)
    app.router.add_post("/api/orders/{id}/refund", create_refund)
    app.router.add_get("/api/operations", operations)
    app.router.add_post("/api/expenses", create_expense)
    app.router.add_get("/api/expenses/id/{id}", expense_detail)
    app.router.add_put("/api/expenses/id/{id}", expense_change)
    app.router.add_post("/api/expenses/id/{id}/cancel", expense_change)
    app.router.add_get("/api/expenses/id/{id}/changes/{key}", find_change)
    app.router.add_get("/api/expenses/{key}", find_expense)
    app.router.add_get("/", static_file)
    app.router.add_get("/static/{name}", static_file)
    return app


async def start_http(settings, repository):
    # Access logs include URLs. Disable them even though initData belongs only in headers.
    runner = web.AppRunner(create_web_app(settings, repository), access_log=None)
    try:
        await runner.setup()
        await web.TCPSite(runner, settings.http_host, settings.http_port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner
