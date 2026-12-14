"""Atomic expense creation, immutable revisions and optimistic changes."""

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from scentory.database.connection import connect
from scentory.database.finance_views import positive_id
from scentory.finance import MOSCOW

CATEGORIES = ("packaging", "advertising", "transport", "other")


class ExpenseValidationError(ValueError):
    pass


class ExpenseConflict(Exception):
    pass


class ExpenseNotFound(Exception):
    pass


def expense_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", value):
        raise ExpenseValidationError("Некорректный ключ расхода.")
    return value


@dataclass(frozen=True)
class ExpenseInput:
    key: str
    category: str
    amount_kopecks: int
    accounting_date: date
    description: str

    @classmethod
    def parse(cls, data, now):
        fields = {"idempotency_key", "category", "amount", "date", "description"}
        if not isinstance(data, dict) or set(data) != fields:
            raise ExpenseValidationError("Заполните категорию, сумму, дату и описание.")
        key = expense_key(data["idempotency_key"])
        if data["category"] not in CATEGORIES:
            raise ExpenseValidationError("Выберите категорию расхода.")
        amount = data["amount"]
        if not isinstance(amount, str) or not re.fullmatch(r"[0-9]{1,8}([.,][0-9]{1,2})?", amount):
            raise ExpenseValidationError("Укажите сумму в рублях, не более двух знаков после запятой.")
        rubles, _, kopecks = amount.replace(",", ".").partition(".")
        value = int(rubles) * 100 + int(kopecks.ljust(2, "0"))
        if not 0 < value <= 1000000000:
            raise ExpenseValidationError("Сумма должна быть больше нуля и не выше 10 000 000 ₽.")
        day = data["date"]
        try:
            if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
                raise ValueError
            day = date.fromisoformat(day)
            if day > now.astimezone(MOSCOW).date():
                raise ValueError
            datetime.combine(day, time.min, MOSCOW).astimezone(UTC)
        except (ValueError, OverflowError):
            raise ExpenseValidationError("Укажите корректную дату, не позднее сегодня по Москве.") from None
        description = data["description"]
        if not isinstance(description, str) or not description.strip() or len(description) > 300:
            raise ExpenseValidationError("Описание должно содержать от 1 до 300 символов.")
        return cls(key, data["category"], value, day, description.strip())

    def matches(self, row):
        return (self.category, self.amount_kopecks, self.accounting_date.isoformat(), self.description) == (
            row["category"], row["amount_kopecks"], row["accounting_date"], row["description"]
        )


async def stored_expense(db, key):
    async with db.execute(
        "SELECT e.id, e.idempotency_key, r.revision, r.category, r.amount_kopecks, "
        "r.accounting_date, r.description, r.author_id, r.recorded_at, r.operation_id "
        "FROM expenses e JOIN expense_revisions r ON r.expense_id = e.id "
        "WHERE e.idempotency_key = ? AND r.revision = 1", (key,)
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


REVISION_SELECT = (
    "SELECT expense_id AS id, revision, operation_id, category, amount_kopecks, "
    "accounting_date, description, author_id, recorded_at, state, request_key FROM expense_revisions "
)


async def revisions(db, expense_id):
    async with db.execute(
        REVISION_SELECT + "WHERE expense_id = ? ORDER BY revision", (expense_id,)
    ) as cursor:
        return [dict(row) for row in await cursor.fetchall()]


async def change_result(db, key):
    async with db.execute(
        REVISION_SELECT + "WHERE request_key = ?", (key,)
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def append_revision(db, expense_id, revision, value, author_id, recorded, state, key=None):
    occurred = datetime.combine(value.accounting_date, time.min, MOSCOW).astimezone(UTC)
    cursor = await db.execute(
        "INSERT INTO financial_operations (type, amount_kopecks, occurred_at, "
        "recorded_at, source) VALUES ('expense', ?, ?, ?, 'manager')",
        (value.amount_kopecks, occurred.strftime("%Y-%m-%dT%H:%M:%SZ"), recorded),
    )
    await db.execute(
        "INSERT INTO expense_revisions (expense_id, revision, operation_id, category, "
        "amount_kopecks, accounting_date, description, author_id, recorded_at, state, "
        "request_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (expense_id, revision, cursor.lastrowid, value.category, value.amount_kopecks,
         value.accounting_date.isoformat(), value.description, author_id, recorded, state, key),
    )


class ExpenseRepository:
    async def expense_detail(self, telegram_id, expense_id):
        self._require_admin(telegram_id)
        positive_id(expense_id)
        async with connect(self.path) as db:
            history = await revisions(db, expense_id)
        if not history:
            raise ExpenseNotFound
        current = history[-1]
        return {**current, "history": [
            {**r, "status": r["state"] if r["revision"] == current["revision"] else "replaced"}
            for r in history
        ]}

    async def find_expense_change(self, telegram_id, expense_id, key):
        self._require_admin(telegram_id)
        positive_id(expense_id)
        expense_key(key)
        async with connect(self.path) as db:
            result = await change_result(db, key)
        if not result or result["id"] != expense_id:
            raise ExpenseNotFound
        return result

    async def change_expense(self, telegram_id, expense_id, data, now, *, cancel=False):
        self._require_admin(telegram_id)
        positive_id(expense_id)
        if not isinstance(data, dict):
            raise ExpenseValidationError("Некорректная форма изменения.")
        expected = data.get("expected_revision")
        if type(expected) is not int or not 1 <= expected <= 9223372036854775806:
            raise ExpenseValidationError("Укажите версию расхода. Обновите данные.")
        key = expense_key(data.get("idempotency_key"))
        if cancel:
            if set(data) != {"idempotency_key", "expected_revision"}:
                raise ExpenseValidationError("Некорректная форма отмены.")
            value = None
        else:
            value = ExpenseInput.parse({k: v for k, v in data.items()
                                        if k != "expected_revision"}, now)
        state = "cancelled" if cancel else "active"
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                existing = await change_result(db, key)
                if existing:
                    if (existing["id"] != expense_id or existing["revision"] != expected + 1
                            or existing["state"] != state
                            or (value is not None and not value.matches(existing))):
                        raise ExpenseConflict
                    return existing
                history = await revisions(db, expense_id)
                if not history:
                    raise ExpenseNotFound
                current = history[-1]
                if current["revision"] != expected or current["state"] == "cancelled":
                    raise ExpenseConflict
                if cancel:
                    value = ExpenseInput(key, current["category"], current["amount_kopecks"],
                                         date.fromisoformat(current["accounting_date"]),
                                         current["description"])
                recorded = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                await append_revision(db, expense_id, expected + 1, value, telegram_id,
                                      recorded, state, key)
                result = await change_result(db, key)
                await db.commit()
                return result
            except BaseException:
                await db.rollback()
                raise

    async def find_expense(self, telegram_id, key):
        self._require_admin(telegram_id)
        expense_key(key)
        async with connect(self.path) as db:
            return await stored_expense(db, key)

    async def create_expense(self, telegram_id, data, now):
        self._require_admin(telegram_id)
        value = ExpenseInput.parse(data, now)
        recorded_at = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        async with connect(self.path) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                existing = await stored_expense(db, value.key)
                if existing:
                    if not value.matches(existing):
                        raise ExpenseConflict
                    return existing, False
                cursor = await db.execute(
                    "INSERT INTO expenses (idempotency_key, author_id, created_at) VALUES (?, ?, ?)",
                    (value.key, telegram_id, recorded_at),
                )
                expense_id = cursor.lastrowid
                await append_revision(db, expense_id, 1, value, telegram_id, recorded_at, "active")
                result = await stored_expense(db, value.key)
                await db.commit()
                return result, True
            except BaseException:
                await db.rollback()
                raise
