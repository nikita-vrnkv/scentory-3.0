import asyncio
import re
import sqlite3

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery, ReplyParameters

from scentory.config import Settings
from scentory.database.payments import PaymentError, PaymentSuccess
from scentory.database.repository import Repository
from scentory.finance import current_month
from scentory.formatting import format_summary

TEST_NOTICE = "Тестовая ЮKassa — реальные деньги не используются"
UNKNOWN_INVOICE = (
    "Не удалось установить, доставлен ли счёт. Проверьте последние сообщения этого бота: "
    "если счёт уже есть, используйте его. Новый счёт не отправляется, чтобы исключить двойную оплату. "
    "Если счёта нет, обратитесь к менеджеру для проверки; не платите другим способом."
)


def create_payments_router() -> Router:
    router = Router(name="payments")
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")

    @router.callback_query(F.data.startswith("pay:"))
    async def invoice(callback: CallbackQuery, repository: Repository, settings: Settings) -> None:
        if not isinstance(callback.message, Message):
            await callback.answer("Откройте заказ заново.", show_alert=True)
            return
        match = re.fullmatch(r"pay:([0-9]{1,19})", callback.data or "")
        if not match:
            await callback.answer("Кнопка устарела. Откройте заказ заново.", show_alert=True)
            return
        if not settings.yookassa_provider_token:
            await callback.answer("Тестовая оплата ещё не настроена менеджером.", show_alert=True)
            return
        # Ошибка/истечение callback ещё не означает попытку отправки счёта.
        # Подтверждаем нажатие до резервирования, чтобы его сбой не оставил sending.
        await callback.answer()
        try:
            payment = await repository.prepare_payment(callback.from_user.id, int(match[1]))
        except PaymentError as error:
            await callback.message.answer(str(error))
            return
        except sqlite3.Error:
            await callback.message.answer("Не удалось подготовить счёт. Повторите эту кнопку.")
            return
        if not payment["send_invoice"]:
            if payment["invoice_state"] == "sent":
                await callback.message.answer(
                    "Счёт уже отправлен. Откройте исходное сообщение ниже по ответной ссылке "
                    "и повторите оплату в нём, если предыдущая попытка не завершилась.",
                    reply_parameters=ReplyParameters(
                        message_id=payment["invoice_message_id"],
                        allow_sending_without_reply=True,
                    ),
                )
            else:
                await callback.message.answer(UNKNOWN_INVOICE)
            return
        try:
            sent = await callback.bot.send_invoice(
                chat_id=callback.from_user.id,
                title=f"Тестовый заказ №{payment['order_id']}",
                description=f"{TEST_NOTICE}. Заказ №{payment['order_id']}, самовывоз Scentory.",
                payload=payment["payload"],
                provider_token=settings.yookassa_provider_token,
                currency=payment["currency"],
                prices=[
                    LabeledPrice(
                        label=f"Заказ №{payment['order_id']}", amount=payment["expected_amount"]
                    )
                ],
                start_parameter=f"order_{payment['order_id']}",
                protect_content=True,
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            await repository.record_invoice_failure(payment["id"], definite=True)
            await callback.message.answer(
                "Не удалось отправить счёт. Заказ сохранён: откройте его и повторите оплату."
            )
        except (TelegramAPIError, OSError, TimeoutError):
            await repository.record_invoice_failure(payment["id"], definite=False)
            await callback.message.answer(UNKNOWN_INVOICE)
        else:
            try:
                await repository.record_invoice_sent(payment["id"], sent.message_id)
            except (sqlite3.Error, PaymentError):
                # Счёт мог быть доставлен, даже если запись message_id не удалась.
                await callback.message.answer(UNKNOWN_INVOICE)

    @router.pre_checkout_query()
    async def precheckout(query: PreCheckoutQuery, repository: Repository) -> None:
        try:
            # Локальная проверка заказа и резерва, без внешних запросов. SQLite ждёт блокировку
            # максимум 5 секунд, общий бюджет проверки оставляет время для ответа Telegram.
            await asyncio.wait_for(
                repository.check_precheckout(
                    query.invoice_payload,
                    query.from_user.id,
                    query.total_amount,
                    query.currency,
                ),
                timeout=7,
            )
        except PaymentError as error:
            await query.answer(ok=False, error_message=str(error))
        except (sqlite3.Error, TimeoutError):
            await query.answer(
                ok=False, error_message="Не удалось проверить заказ. Повторите оплату позже."
            )
        else:
            await query.answer(ok=True)

    @router.message(F.successful_payment)
    async def success(message: Message, repository: Repository, settings: Settings) -> None:
        if message.from_user is None:
            return
        payment = message.successful_payment
        try:
            order_id = await repository.record_payment_success(
                PaymentSuccess(
                    payload=payment.invoice_payload,
                    owner_id=message.from_user.id,
                    amount=payment.total_amount,
                    currency=payment.currency,
                    telegram_charge_id=payment.telegram_payment_charge_id,
                    provider_charge_id=payment.provider_payment_charge_id,
                    occurred_at=message.date,
                ), shop_id=settings.yookassa_shop_id,
            )
        except (PaymentError, sqlite3.Error):
            await message.answer(
                "Оплата не подтверждена в учёте: требуется проверка менеджера. "
                "Не платите повторно, сохраните квитанцию Telegram."
            )
            return
        # Не объявляем повтор старого события отменой уже совершённого возврата.
        order = await repository.get_order(message.from_user.id, order_id)
        from scentory.formatting import PAYMENT_LABELS, sale_summary

        await message.answer(
            f"Заказ №{order_id}: {PAYMENT_LABELS[order['payment_status']]}. "
            f"{sale_summary(order)} "
            f"Получено подтверждение оплаты. ID платежа ЮKassa: {payment.provider_payment_charge_id}"
        )

    @router.message(Command("summary"))
    async def summary(message: Message, repository: Repository) -> None:
        if message.from_user is None:
            return
        try:
            result = await repository.financial_summary(message.from_user.id, *current_month())
        except PermissionError as error:
            await message.answer(str(error))
            return
        except sqlite3.Error:
            await message.answer("Не удалось прочитать сводку. Повторите /summary позже.")
            return
        await message.answer(format_summary(result))

    return router
