"""Один расчёт для команды бота и будущего HTTP API, все суммы в копейках."""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from scentory.database.connection import connect

MOSCOW = ZoneInfo("Europe/Moscow")

# One read model for both journal and summary; all audit snapshots remain immutable.
CURRENT_OPERATIONS = (
    "(SELECT f.* FROM financial_operations f "
    "LEFT JOIN expense_revisions r ON r.operation_id = f.id "
    "WHERE r.id IS NULL OR (r.state = 'active' AND NOT EXISTS "
    "(SELECT 1 FROM expense_revisions newer WHERE newer.expense_id = r.expense_id "
    "AND newer.revision > r.revision)))"
)


def current_month(now: datetime | None = None) -> tuple[date, date]:
    today = (now or datetime.now(UTC)).astimezone(MOSCOW).date()
    return today.replace(day=1), today


def utc_boundaries(start: date, end: date) -> tuple[str, str]:
    if type(start) is not date or type(end) is not date or start > end or end == date.max:
        raise ValueError("Укажите корректные даты периода.")
    return tuple(
        datetime.combine(day, time.min, MOSCOW).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for day in (start, end + timedelta(days=1))
    )


@dataclass(frozen=True)
class FinancialSummary:
    start: date
    end: date
    receipts: int = 0
    refunds: int = 0
    expenses: int = 0
    cost_of_sales: int = 0
    restored_cost: int = 0

    @property
    def cash_flow(self) -> int:
        return self.receipts - self.refunds - self.expenses

    @property
    def result(self) -> int:
        return self.cash_flow - self.cost_of_sales + self.restored_cost


class FinanceRepository:
    async def financial_summary(self, telegram_id: int, start: date, end: date) -> FinancialSummary:
        self._require_admin(telegram_id)
        lower, upper = utc_boundaries(start, end)
        async with connect(self.path) as db:
            await db.execute("BEGIN")
            async with db.execute(
                "SELECT COALESCE(SUM(f.amount_kopecks), 0) AS receipts, "
                "COALESCE(SUM(CASE WHEN EXISTS (SELECT 1 FROM order_settlements s "
                "WHERE s.order_id=f.order_id AND s.accepted_sale=1) THEN "
                "(SELECT SUM(i.unit_cost_kopecks * i.quantity) FROM order_items i "
                "WHERE i.order_id = f.order_id) ELSE 0 END), 0) AS cost_of_sales "
                "FROM financial_operations f WHERE f.type = 'receipt' AND f.occurred_at >= ? "
                "AND f.occurred_at < ?",
                (lower, upper),
            ) as cursor:
                row = await cursor.fetchone()
            async with db.execute(
                f"SELECT COALESCE(SUM(amount_kopecks), 0) FROM {CURRENT_OPERATIONS} "
                "WHERE type = 'expense' AND occurred_at >= ? AND occurred_at < ?",
                (lower, upper),
            ) as cursor:
                expenses = (await cursor.fetchone())[0]
            async with db.execute(
                "SELECT COALESCE(SUM(f.amount_kopecks), 0), "
                "COALESCE(SUM(CASE WHEN EXISTS (SELECT 1 FROM order_settlements s "
                "WHERE s.order_id=f.order_id AND s.accepted_sale=1) THEN "
                "(SELECT SUM(i.unit_cost_kopecks * i.quantity) FROM order_items i "
                "WHERE i.order_id = f.order_id) ELSE 0 END), 0) FROM financial_operations f "
                "WHERE f.type = 'refund' AND f.occurred_at >= ? AND f.occurred_at < ?",
                (lower, upper),
            ) as cursor:
                refunds, restored = await cursor.fetchone()
        return FinancialSummary(
            start, end, receipts=row["receipts"], cost_of_sales=row["cost_of_sales"], expenses=expenses,
            refunds=refunds, restored_cost=restored,
        )
