"""Preserve settlement history while adding cancellation and release audit data."""

from scentory.database.sale_migration import MOVEMENTS_SCHEMA, SETTLEMENT_SCHEMA


async def migrate_releases(db):
    async with db.execute("SELECT 1 FROM schema_migrations WHERE version='006_reservation_release'") as cursor:
        if await cursor.fetchone():
            return
    await db.execute(SETTLEMENT_SCHEMA.replace(
        "CREATE TABLE IF NOT EXISTS order_settlements", "CREATE TABLE order_settlements_v6"
    ).replace("'expired',", "'expired', 'cancelled',"))
    await db.execute("INSERT INTO order_settlements_v6 SELECT * FROM order_settlements")
    await db.execute("DROP TABLE order_settlements")
    await db.execute("ALTER TABLE order_settlements_v6 RENAME TO order_settlements")
    # A release can be authored by a manager; all other movement constraints stay intact.
    await db.execute(MOVEMENTS_SCHEMA.replace("inventory_movements_v5", "inventory_movements_v6")
        .replace("payment_id TEXT REFERENCES payments(id),", "payment_id TEXT REFERENCES payments(id), reason TEXT,")
        .replace("OR (type = 'release' AND delta_on_hand = 0 AND delta_reserved < 0\n"
                 "            AND author_id IS NULL", "OR (type = 'release' AND delta_on_hand = 0 AND delta_reserved < 0"))
    async with db.execute("PRAGMA table_info(inventory_movements)") as cursor:
        names = ",".join(row["name"] for row in await cursor.fetchall())
    await db.execute(f"INSERT INTO inventory_movements_v6 ({names}) SELECT {names} FROM inventory_movements")
    await db.execute("UPDATE inventory_movements_v6 SET reason=(SELECT release_reason FROM reservations "
                     "WHERE reservations.id=reservation_id) WHERE type='release'")
    await db.execute("DROP TABLE inventory_movements")
    await db.execute("ALTER TABLE inventory_movements_v6 RENAME TO inventory_movements")
    await db.execute("INSERT INTO schema_migrations (version) VALUES ('006_reservation_release')")
