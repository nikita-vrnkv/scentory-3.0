"""Version-two fixtures, including completed refunds, are never the real store."""

import sqlite3
from contextlib import closing
from pathlib import Path

import support

from scentory.database.connection import initialize_database


def historical_fixture(path):
    with closing(sqlite3.connect(path)) as db, db:
        schema = (Path(__file__).resolve().parents[1] / 'scentory/database/schema.sql').read_text(
            encoding='utf-8')
        start = schema.index('CREATE TABLE IF NOT EXISTS refund_requests (')
        old_refunds = schema[start:schema.index(';', start)]
        left, right = old_refunds.index('    kind TEXT'), old_refunds.index('    CHECK ((state')
        old_refunds = (old_refunds[:left] + old_refunds[right:]).replace(
            'author_id INTEGER CHECK (author_id IS NULL OR author_id > 0)',
            'author_id INTEGER NOT NULL CHECK (author_id > 0)')
        db.execute('DROP TABLE order_settlements')
        db.execute('DROP TABLE refund_requests')
        db.execute(old_refunds)
        db.execute("CREATE UNIQUE INDEX idx_refund_active ON refund_requests(order_id) "
                   "WHERE state != 'canceled'")
        db.executescript("""
            DROP TABLE inventory_movements;
            DROP TABLE inventory_balances;
            DROP TABLE schema_migrations;
            INSERT INTO users (id,telegram_id,created_at) VALUES (31,101,'2026-01-01T01:00:00Z');
            INSERT INTO cart_items VALUES (31,3,2);
            INSERT INTO checkout_drafts VALUES ('old-draft',31,NULL,NULL);
            INSERT INTO orders (id,user_id,recipient_name,total_kopecks,payment_status,created_at,checkout_key)
                VALUES (51,31,'Учебный',1550000,'paid','2026-02-01T01:00:00Z','paid-old'),
                       (52,31,'Учебный',1550000,'refunded','2026-02-02T01:00:00Z','refunded-old'),
                       (53,31,'Учебный',1550000,'pending','2026-02-03T01:00:00Z','pending-old');
            INSERT INTO order_items VALUES
                (61,51,2,'Сохранённый Dior',999000,100,1550000,1),
                (62,52,2,'Сохранённый Dior',999000,100,1550000,1),
                (63,53,2,'Сохранённый Dior',999000,100,1550000,1);
            INSERT INTO payments (id,payload,order_id,user_id,expected_amount,currency,state,
                created_at,succeeded_at,telegram_charge_id,provider_charge_id) VALUES
                ('old-paid','payload-1',51,31,1550000,'RUB','succeeded','2026-02-01T01:00:00Z',
                 '2026-02-01T02:00:00Z','tg-1','provider-1'),
                ('old-refunded','payload-2',52,31,1550000,'RUB','succeeded','2026-02-02T01:00:00Z',
                 '2026-02-02T02:00:00Z','tg-2','provider-2'),
                ('old-pending','payload-3',53,31,1550000,'RUB','pending','2026-02-03T01:00:00Z',
                 NULL,NULL,NULL);
            INSERT INTO refund_requests (id,order_id,payment_id,provider_payment_id,shop_id,
                amount_kopecks,currency,author_id,idempotency_key,created_at,state,
                provider_refund_id,succeeded_at) VALUES
                (71,52,'old-refunded','provider-2','123',1550000,'RUB',202,'old-refund-key',
                 '2026-03-01T01:00:00Z','succeeded','old-provider-refund','2026-03-01T02:00:00Z');
            INSERT INTO financial_operations
                (id,type,amount_kopecks,occurred_at,recorded_at,order_id,payment_id,
                 refund_request_id,external_event_id,source) VALUES
                (81,'receipt',1550000,'2026-02-01T02:00:00Z','2026-02-01T02:00:00Z',51,
                 'old-paid',NULL,'tg-1','telegram'),
                (82,'receipt',1550000,'2026-02-02T02:00:00Z','2026-02-02T02:00:00Z',52,
                 'old-refunded',NULL,'tg-2','telegram'),
                (83,'refund',1550000,'2026-03-01T02:00:00Z','2026-03-01T02:00:00Z',52,
                 'old-refunded',71,'old-provider-refund','yookassa'),
                (84,'expense',10000,'2026-03-01T00:00:00Z','2026-03-01T03:00:00Z',NULL,
                 NULL,NULL,NULL,'manager');
            INSERT INTO expenses VALUES (91,'old-expense-key',202,'2026-03-01T03:00:00Z');
            INSERT INTO expense_revisions VALUES
                (92,91,1,84,'packaging',10000,'2026-03-01','Учебная упаковка',202,
                 '2026-03-01T03:00:00Z','active',NULL);
            INSERT INTO notification_jobs
                (id,payment_id,state,attempts,next_attempt_at,created_at,sent_at) VALUES
                (101,'old-paid','sent',1,'2026-02-01T02:00:00Z','2026-02-01T02:00:00Z',
                 '2026-02-01T02:01:00Z');
            UPDATE products SET name='Локальное имя',price_kopecks=123456,
                unit_cost_kopecks=12345,is_available=0 WHERE id=1;
        """)


def snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {table: db.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()
                for table in tables}


class InventoryMigrationTests(support.DatabaseTestCase):
    async def test_rehearsal_preserves_existing_stock_receipts_when_schema_expands(self):
        from scentory.database.migrate import prepare_migration
        from scentory.database.migrations import INVENTORY_SCHEMA

        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DROP TABLE inventory_movements")
            db.execute(INVENTORY_SCHEMA[2])
            db.execute("DELETE FROM schema_migrations WHERE version='004_atomic_reservations'")
        await self.receive_stock(1, 3)
        before = snapshot(self.path)
        report = await prepare_migration(self.path, self.path.parent / "stock-backup.sqlite3",
                                         self.path.parent / "stock-check.sqlite3")
        self.assertEqual(snapshot(self.path), before)
        self.assertEqual(report["initial_movements"], 1)

    async def test_repeat_migration_preserves_every_historical_row_and_starts_at_zero(self):
        historical_fixture(self.path)
        before = snapshot(self.path)
        for _ in range(2):
            await initialize_database(self.path)
            after = snapshot(self.path)
            # Newly added refund columns preserve all original column values.
            self.assertEqual({key: [row[:len(before[key][0])] for row in after[key]]
                              if before[key] else after[key] for key in before}, before)
            self.assertEqual(len(after["inventory_balances"]), 10)
            self.assertTrue(all(row[1:] == (0, 0) for row in after["inventory_balances"]))
            self.assertEqual(after["inventory_movements"], [])
            self.assertEqual(len(after["schema_migrations"]), 5)
            states = {row[0]: row[1:3] for row in after['order_settlements']}
            self.assertEqual(states, {51: ('accepted', 1), 52: ('accepted', 1),
                                      53: ('legacy_closed', 0)})
            with closing(sqlite3.connect(self.path)) as db:
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    async def test_backup_and_rehearsal_are_separate_and_never_modify_source(self):
        from scentory.database.migrate import prepare_migration

        historical_fixture(self.path)
        before = snapshot(self.path)
        backup, rehearsal = self.path.parent / "backup.sqlite3", self.path.parent / "check.sqlite3"
        report = await prepare_migration(self.path, backup, rehearsal)
        self.assertEqual(snapshot(self.path), before)
        self.assertEqual(snapshot(backup), before)
        self.assertEqual(report["preserved_tables"], len(before))
        self.assertEqual(report["initial_products"], 10)
        self.assertEqual(report["initial_movements"], 0)
        with self.assertRaises(FileExistsError):
            await prepare_migration(self.path, backup, rehearsal)
        with self.assertRaises(ValueError):
            await prepare_migration(self.path, self.path, rehearsal)
