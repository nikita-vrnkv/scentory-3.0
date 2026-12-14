def format_price(kopecks: int) -> str:
    """Форматируем целые копейки без промежуточного float."""
    sign = "−" if kopecks < 0 else ""
    rubles, remainder = divmod(abs(kopecks), 100)
    amount = f"{rubles:,}".replace(",", " ")
    return f"{sign}{amount},{remainder:02d} ₽" if remainder else f"{sign}{amount} ₽"


PAYMENT_LABELS = {
    "pending": "Ожидает оплаты",
    "paid": "Оплачен",
    "refund_pending": "Ожидает подтверждения возврата",
    "refunded": "Возвращён",
}


def sale_summary(order):
    if order.get("sale_state") == "payment_conflict":
        text = "Резерв закончился, оформляется возврат. Продажа не принята."
        if (order.get("refund") or {}).get("state") == "succeeded":
            text = "Резерв закончился. Полный возврат подтверждён. Продажа не принята."
        return text
    return {"accepted": "Продажа подтверждена.",
            "legacy_closed": "Старый счёт закрыт. Оформите новый заказ с резервом.",
            "cancelled": "Заказ отменён. Резерв освобождён.",
            "expired": "Резерв закончился. Оформите новый заказ."}.get(order.get("sale_state"), "")


def format_summary(summary) -> str:
    return (
        f"Сводка: {summary.start:%d.%m.%Y}–{summary.end:%d.%m.%Y} (Москва)\n"
        f"Поступления: {format_price(summary.receipts)}\n"
        f"Подтверждённые возвраты: {format_price(summary.refunds)}\n"
        f"Операционные расходы: {format_price(summary.expenses)}\n"
        f"Себестоимость продаж (учебная): {format_price(summary.cost_of_sales)}\n"
        f"Восстановленная себестоимость: {format_price(summary.restored_cost)}\n\n"
        "Денежный поток = поступления − возвраты − расходы\n"
        f"Денежный поток: {format_price(summary.cash_flow)}\n"
        "Учебный результат = поступления − возвраты − себестоимость продаж "
        "+ восстановленная себестоимость − расходы\n"
        f"Учебный результат: {format_price(summary.result)}\n\n"
        "Тестовая ЮKassa — реальные деньги не используются"
    )


def refund_summary(refund):
    if refund["kind"] == "late_payment":
        return "Возврат поздней оплаты — без товара."
    if refund["state"] != "succeeded":
        return "Возврат принятой продажи — товар вернётся после подтверждения."
    if refund["stock_restored"]:
        return "Возврат принятой продажи — товар восстановлен после подтверждения."
    return "Исторический возврат принятой продажи — без нового складского движения."


def order_summary(order: dict, *, include_cost: bool = False) -> str:
    lines = [f"Получатель: {order['recipient_name']}", ""]
    for item in order["items"]:
        name = item.get("product_name", item.get("name"))
        lines.append(
            f"{name} · {item['volume_ml']} мл\n"
            f"{item['quantity']} шт. × {format_price(item['price_kopecks'])} = "
            f"{format_price(item['price_kopecks'] * item['quantity'])}"
        )
        if include_cost:
            lines.append(
                "Учебная себестоимость: "
                f"{format_price(item['unit_cost_kopecks'])} за шт.; "
                f"{format_price(item['unit_cost_kopecks'] * item['quantity'])} за позицию"
            )
    if "payment_status" in order:
        lines.append(f"Оплата: {PAYMENT_LABELS[order['payment_status']]}")
    if sale_summary(order):
        lines.append(sale_summary(order))
    if order.get("reservation"):
        lines.append(reservation_summary(order["reservation"]))
    if order.get("provider_charge_id"):
        lines.append(f"ID платежа ЮKassa: {order['provider_charge_id']}")
    if order.get("refund"):
        lines.append(refund_summary(order["refund"]))
        lines.append(f"Возврат: {order['refund']['label']}")
        if order["refund"]["message"]:
            lines.append(order["refund"]["message"])
    if include_cost:
        cost = sum(i["unit_cost_kopecks"] * i["quantity"] for i in order["items"])
        lines.append(f"Учебная себестоимость заказа: {format_price(cost)}")
    lines.extend(
        [
            f"\nИтого: {format_price(order['total_kopecks'])}",
            "Получение: самовывоз из учебного пункта выдачи Scentory.",
            "Тестовая ЮKassa — реальные деньги не используются.",
        ]
    )
    return "\n".join(lines)


def reservation_summary(reservation: dict) -> str:
    state = {"active": "Активен", "consumed": "Использован", "released": "Освобождён"}
    reason = {"expired": "Истёк срок", "customer_cancelled": "Отмена покупателем",
              "manager_cancelled": "Отмена менеджером"}.get(reservation.get("release_reason"))
    return (f"Резерв: {state[reservation['state']]}\n"
            + (f"Причина: {reason}\nОсвобождён (UTC): {reservation['released_at']}\n" if reason else "")
            + f"Срок резерва (UTC): {reservation['expires_at']}\n"
            f"Осталось: {reservation['remaining_seconds']} сек. Обновите заказ для актуального времени.")
