from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from scentory.database.migrations import migrate_inventory, migrate_reservations
from scentory.database.refund_migration import migrate_sale_refunds
from scentory.database.release_migration import migrate_releases
from scentory.database.sale_migration import migrate_sales
from scentory.database.seed import PRODUCTS


@asynccontextmanager
async def connect(path: Path):
    # Отдельное соединение на операцию: транзакции обработчиков
    # не должны случайно смешиваться на одном общем соединении.
    async with aiosqlite.connect(path, timeout=5) as connection:
        connection.row_factory = aiosqlite.Row
        await connection.execute("PRAGMA foreign_keys = ON")
        await connection.execute("PRAGMA busy_timeout = 5000")
        yield connection


async def initialize_database(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    async with connect(path) as connection:
        # Existing stage-two data is upgraded in place, without historical stock changes.
        # FK временно выключены до транзакции для замены CHECK на orders без потери снимков.
        await connection.execute("PRAGMA foreign_keys = OFF")
        try:
            # executescript сам завершает предыдущую транзакцию, поэтому BEGIN
            # находится внутри скрипта. Схема и наполнение сохраняются вместе.
            await connection.executescript("BEGIN IMMEDIATE;\n" + schema)
            async with connection.execute("PRAGMA table_info(expense_revisions)") as cursor:
                revision_columns = {row["name"] for row in await cursor.fetchall()}
            if "state" not in revision_columns:
                await connection.execute(
                    "ALTER TABLE expense_revisions ADD COLUMN state TEXT NOT NULL DEFAULT 'active' "
                    "CHECK (state IN ('active', 'cancelled'))"
                )
                await connection.execute("ALTER TABLE expense_revisions ADD COLUMN request_key TEXT")
            await connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_expense_request "
                "ON expense_revisions(request_key) WHERE request_key IS NOT NULL"
            )
            async with connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'financial_operations'"
            ) as cursor:
                operations_sql = (await cursor.fetchone())[0]
            if "refund_request_id" not in operations_sql:
                start = schema.index("CREATE TABLE IF NOT EXISTS financial_operations (")
                end = schema.index(";", start)
                await connection.execute(schema[start:end].replace(
                    "financial_operations (", "financial_operations_v2 (", 1
                ))
                await connection.execute(
                    "INSERT INTO financial_operations_v2 "
                    "(id, type, amount_kopecks, occurred_at, recorded_at, order_id, payment_id, "
                    "external_event_id, source) SELECT id, type, amount_kopecks, occurred_at, "
                    "recorded_at, order_id, payment_id, external_event_id, source "
                    "FROM financial_operations"
                )
                await connection.execute("DROP TABLE financial_operations")
                await connection.execute(
                    "ALTER TABLE financial_operations_v2 RENAME TO financial_operations"
                )
                await connection.execute(
                    "CREATE INDEX idx_operations_date ON financial_operations(occurred_at, id)"
                )
            async with connection.execute("PRAGMA table_info(payments)") as cursor:
                payment_columns = {row["name"] for row in await cursor.fetchall()}
            if "invoice_state" not in payment_columns:
                # Уже существовавший счёт нельзя безопасно повторить без его message_id.
                await connection.execute(
                    "ALTER TABLE payments ADD COLUMN invoice_state TEXT NOT NULL DEFAULT 'unknown' "
                    "CHECK (invoice_state IN ('not_sent', 'sending', 'sent', 'unknown'))"
                )
                await connection.execute(
                    "ALTER TABLE payments ADD COLUMN invoice_message_id INTEGER "
                    "CHECK (invoice_message_id IS NULL OR invoice_message_id > 0)"
                )
            async with connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'orders'"
            ) as cursor:
                order_sql = (await cursor.fetchone())[0]
            if "CHECK (payment_status = 'pending')" in order_sql:
                start = schema.index("CREATE TABLE IF NOT EXISTS orders (")
                end = schema.index(";", start)
                await connection.execute(schema[start:end].replace("orders (", "orders_v2 (", 1))
                await connection.execute("INSERT INTO orders_v2 SELECT * FROM orders")
                await connection.execute("DROP TABLE orders")
                await connection.execute("ALTER TABLE orders_v2 RENAME TO orders")
                await connection.execute("CREATE INDEX idx_orders_user ON orders(user_id, id)")
                await connection.execute("CREATE INDEX idx_orders_status ON orders(status, id)")
            await connection.executemany(
                "INSERT INTO products (seed_key, name, description, volume_ml, price_kopecks, unit_cost_kopecks) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(seed_key) DO NOTHING",
                PRODUCTS,
            )
            await migrate_inventory(connection)
            await migrate_reservations(connection)
            await migrate_sales(connection, schema)
            await migrate_releases(connection)
            await migrate_sale_refunds(connection)
            async with connection.execute("PRAGMA foreign_key_check") as cursor:
                if await cursor.fetchone():
                    raise ValueError("Нарушены связи базы данных.")
            await connection.commit()
        except BaseException:
            await connection.rollback()
            raise
        finally:
            await connection.execute("PRAGMA foreign_keys = ON")
