"""Allow future sale returns without replaying historical refunds or stock."""

MOVEMENTS_SCHEMA = """CREATE TABLE inventory_movements_v7 (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('receipt','reserve','consume','release','refund')),
    product_id INTEGER NOT NULL REFERENCES products(id),
    delta_on_hand INTEGER NOT NULL CHECK (typeof(delta_on_hand) = 'integer'),
    delta_reserved INTEGER NOT NULL DEFAULT 0 CHECK (typeof(delta_reserved) = 'integer'),
    occurred_at TEXT NOT NULL,
    author_id INTEGER CHECK (author_id IS NULL OR (typeof(author_id) = 'integer' AND author_id > 0)),
    operation_key TEXT NOT NULL UNIQUE CHECK (length(operation_key) BETWEEN 16 AND 128),
    order_id INTEGER REFERENCES orders(id),
    reservation_id INTEGER REFERENCES reservations(id),
    payment_id TEXT REFERENCES payments(id),
    reason TEXT,
    refund_request_id INTEGER REFERENCES refund_requests(id),
    CHECK ((type = 'receipt' AND delta_on_hand > 0 AND delta_reserved = 0
            AND author_id IS NOT NULL AND order_id IS NULL AND reservation_id IS NULL
            AND payment_id IS NULL AND refund_request_id IS NULL)
        OR (type = 'reserve' AND delta_on_hand = 0 AND delta_reserved > 0
            AND author_id IS NULL AND order_id IS NOT NULL AND reservation_id IS NOT NULL
            AND payment_id IS NULL AND refund_request_id IS NULL)
        OR (type = 'consume' AND delta_on_hand < 0 AND delta_reserved = delta_on_hand
            AND author_id IS NULL AND order_id IS NOT NULL AND reservation_id IS NOT NULL
            AND payment_id IS NOT NULL AND refund_request_id IS NULL)
        OR (type = 'release' AND delta_on_hand = 0 AND delta_reserved < 0
            AND order_id IS NOT NULL AND reservation_id IS NOT NULL AND refund_request_id IS NULL)
        OR (type = 'refund' AND delta_on_hand > 0 AND delta_reserved = 0
            AND author_id IS NOT NULL AND order_id IS NOT NULL AND payment_id IS NOT NULL
            AND refund_request_id IS NOT NULL))
)"""


async def migrate_sale_refunds(db):
    async with db.execute(
        "SELECT 1 FROM schema_migrations WHERE version='007_sale_refund_stock'"
    ) as cursor:
        if await cursor.fetchone():
            return
    await db.execute(MOVEMENTS_SCHEMA)
    async with db.execute("PRAGMA table_info(inventory_movements)") as cursor:
        names = ",".join(row["name"] for row in await cursor.fetchall())
    await db.execute(f"INSERT INTO inventory_movements_v7 ({names}) "
                     f"SELECT {names} FROM inventory_movements")
    await db.execute("DROP TABLE inventory_movements")
    await db.execute("ALTER TABLE inventory_movements_v7 RENAME TO inventory_movements")
    await db.execute("CREATE UNIQUE INDEX idx_inventory_sale_refund "
                     "ON inventory_movements(order_id,product_id) WHERE type='refund'")
    await db.execute("INSERT INTO schema_migrations (version) VALUES ('007_sale_refund_stock')")
