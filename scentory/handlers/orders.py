import sqlite3

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from scentory.database.cancellations import CancellationError
from scentory.database.repository import Repository
from scentory.formatting import format_price, order_summary
from scentory.keyboards import buttons


def create_orders_router() -> Router:
    router = Router(name="orders")
    router.callback_query.filter(F.message.chat.type == "private")

    @router.callback_query(F.data.startswith("cancel-order:"))
    async def cancel_order(callback: CallbackQuery, repository: Repository) -> None:
        value = (callback.data or "").split(":", 1)[-1]
        if (not isinstance(callback.message, Message) or not value.isascii()
                or not value.isdecimal() or len(value) > 19):
            await callback.answer("Кнопка устарела. Откройте «Мои заказы».", show_alert=True)
            return
        try:
            result = await repository.cancel_order(callback.from_user.id, int(value))
        except CancellationError as error:
            await callback.answer(str(error), show_alert=True)
            return
        except sqlite3.Error:
            await callback.answer("Не удалось отменить заказ. Обновите его и повторите.", show_alert=True)
            return
        await callback.answer()
        await callback.message.answer(
            "Резерв закончился. Товар освобождён." if result["sale_state"] == "expired" else
            "Заказ отменён. Резерв освобождён; повторная отмена не меняет остаток.",
            reply_markup=buttons([[('Обновить заказ', f'order:{value}')],
                                  [('Мои заказы', 'menu:orders')]]))

    @router.callback_query(
        (F.data == "menu:orders") | F.data.startswith("orders:") | F.data.startswith("order:")
    )
    async def orders(callback: CallbackQuery, repository: Repository) -> None:
        if not isinstance(callback.message, Message):
            await callback.answer("Сообщение недоступно. Отправьте /start.", show_alert=True)
            return
        data = callback.data or ""
        value = "0" if data == "menu:orders" else data.split(":", 1)[-1]
        if not value.isascii() or not value.isdecimal() or len(value) > 19:
            await callback.answer("Кнопка устарела. Откройте «Мои заказы».", show_alert=True)
            return
        try:
            if data.startswith("order:"):
                order = await repository.get_order(callback.from_user.id, int(value))
                if order is None:
                    await callback.answer("Заказ не найден или недоступен.", show_alert=True)
                    return
                text = (
                    f"Заказ №{order['id']}\nСтатус: {order['status']}\nДата (UTC): {order['created_at']}\n\n"
                    + order_summary(order)
                )
                rows = []
                if order["payment_status"] == "pending" and order["status"] not in (
                    "Отменён",
                    "Выдан",
                ) and order.get("sale_state") == "awaiting_payment" and (
                    order.get("reservation") and order["reservation"]["state"] == "active"
                    and order["reservation"]["remaining_seconds"] > 0
                ):
                    rows.append([("Оплатить тестовый заказ", f"pay:{order['id']}")])
                    rows.append([("Отменить неоплаченный заказ", f"cancel-order:{order['id']}")])
                if order.get("sale_state") in ("legacy_closed", "expired", "cancelled"):
                    rows.append([("Оформить новый заказ из корзины", "menu:cart")])
                rows.extend([[("Мои заказы", "menu:orders")], [("Главное меню", "menu:home")]])
                keyboard = buttons(rows)
            else:
                page = int(value)
                if page > 1000000:
                    await callback.answer("Кнопка устарела.", show_alert=True)
                    return
                found = await repository.list_orders(callback.from_user.id, page)
                text = (
                    f"Мои заказы — страница {page + 1}"
                    if found
                    else "На этой странице заказов нет."
                )
                rows = [
                    [
                        (
                            f"№{o['id']} · {o['status']} · {format_price(o['total_kopecks'])}",
                            f"order:{o['id']}",
                        )
                    ]
                    for o in found[:10]
                ]
                if page:
                    rows.append([("Назад", f"orders:{page - 1}")])
                if len(found) > 10:
                    rows.append([("Далее", f"orders:{page + 1}")])
                rows.append([("Главное меню", "menu:home")])
                keyboard = buttons(rows)
        except sqlite3.Error:
            await callback.answer("Не удалось прочитать заказы. Попробуйте позже.", show_alert=True)
            return
        await callback.answer()
        await callback.message.answer(text, reply_markup=keyboard)

    return router
