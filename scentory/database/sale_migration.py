"""Payment cutover without rewriting historical orders or financial dates."""

SETTLEMENT_SCHEMA = """CREATE TABLE IF NOT EXISTS order_settlements (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
    sale_state TEXT NOT NULL CHECK (sale_state IN
        ('awaiting_payment', 'accepted', 'expired', 'payment_conflict', 'legacy_closed')),
    accepted_sale INTEGER NOT NULL DEFAULT 0 CHECK (accepted_sale IN (0,1)),
    reason TEXT,
    decided_at TEXT,
    CHECK ((sale_state = 'accepted' AND accepted_sale = 1)
        OR (sale_state != 'accepted' AND accepted_sale = 0))
)"""

MOVEMENTS_SCHEMA = """CREATE TABLE inventory_movements_v5 (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('receipt','reserve','consume','release')),
    product_id INTEGER NOT NULL REFERENCES products(id),
    delta_on_hand INTEGER NOT NULL CHECK (typeof(delta_on_hand) = 'integer'),
    delta_reserved INTEGER NOT NULL DEFAULT 0 CHECK (typeof(delta_reserved) = 'integer'),
    occurred_at TEXT NOT NULL,
    author_id INTEGER CHECK (author_id IS NULL OR (typeof(author_id) = 'integer' AND author_id > 0)),
    operation_key TEXT NOT NULL UNIQUE CHECK (length(operation_key) BETWEEN 16 AND 128),
    order_id INTEGER REFERENCES orders(id),
    reservation_id INTEGER REFERENCES reservations(id),
    payment_id TEXT REFERENCES payments(id),
    CHECK ((type = 'receipt' AND delta_on_hand > 0 AND delta_reserved = 0
            AND author_id IS NOT NULL AND order_id IS NULL AND reservation_id IS NULL
            AND payment_id IS NULL)
        OR (type = 'reserve' AND delta_on_hand = 0 AND delta_reserved > 0
            AND author_id IS NULL AND order_id IS NOT NULL AND reservation_id IS NOT NULL
            AND payment_id IS NULL)
        OR (type = 'consume' AND delta_on_hand < 0 AND delta_reserved = delta_on_hand
            AND author_id IS NULL AND order_id IS NOT NULL AND reservation_id IS NOT NULL
            AND payment_id IS NOT NULL)
        OR (type = 'release' AND delta_on_hand = 0 AND delta_reserved < 0
            AND author_id IS NULL AND order_id IS NOT NULL AND reservation_id IS NOT NULL))
)"""


async def migrate_sales(db, schema):
    await db.execute(SETTLEMENT_SCHEMA)
    # Receipt/payment/refund history is the accepted-sale baseline, without stock writes.
    await db.execute(
        "INSERT INTO order_settlements (order_id,sale_state,accepted_sale,reason,decided_at) "
        "SELECT o.id, CASE WHEN o.payment_status != 'pending' THEN 'accepted' "
        "WHEN r.id IS NOT NULL THEN 'awaiting_payment' ELSE 'legacy_closed' END, "
        "CASE WHEN o.payment_status != 'pending' THEN 1 ELSE 0 END, "
        "CASE WHEN o.payment_status = 'pending' AND r.id IS NULL THEN 'legacy_no_reservation' END, "
        "p.succeeded_at FROM orders o LEFT JOIN reservations r ON r.order_id=o.id "
        "LEFT JOIN payments p ON p.order_id=o.id WHERE 1 "
        "ON CONFLICT(order_id) DO NOTHING")
    async with db.execute("PRAGMA table_info(inventory_movements)") as cursor:
        columns = {row['name'] for row in await cursor.fetchall()}
    if 'payment_id' not in columns:
        await db.execute(MOVEMENTS_SCHEMA)
        await db.execute(
            "INSERT INTO inventory_movements_v5 (id,type,product_id,delta_on_hand,delta_reserved,"
            "occurred_at,author_id,operation_key,order_id,reservation_id) "
            "SELECT id,type,product_id,delta_on_hand,delta_reserved,occurred_at,author_id,"
            "operation_key,order_id,reservation_id FROM inventory_movements")
        await db.execute("DROP TABLE inventory_movements")
        await db.execute("ALTER TABLE inventory_movements_v5 RENAME TO inventory_movements")
    async with db.execute("PRAGMA table_info(reservations)") as cursor:
        columns = {row['name'] for row in await cursor.fetchall()}
    if 'consumed_at' not in columns:
        await db.execute("ALTER TABLE reservations ADD COLUMN consumed_at TEXT")
    async with db.execute("PRAGMA table_info(refund_requests)") as cursor:
        columns = [row['name'] for row in await cursor.fetchall()]
    if 'kind' not in columns:
        start = schema.index("CREATE TABLE IF NOT EXISTS refund_requests (")
        end = schema.index(";", start)
        await db.execute(schema[start:end].replace("refund_requests (", "refund_requests_v5 (", 1))
        names = ','.join(columns)
        await db.execute(f"INSERT INTO refund_requests_v5 ({names}) SELECT {names} FROM refund_requests")
        await db.execute("DROP TABLE refund_requests")
        await db.execute("ALTER TABLE refund_requests_v5 RENAME TO refund_requests")
        await db.execute("CREATE UNIQUE INDEX idx_refund_active ON refund_requests(order_id) "
                         "WHERE state != 'canceled'")
    await db.execute("INSERT INTO schema_migrations (version) VALUES ('005_payment_settlement') "
                     "ON CONFLICT(version) DO NOTHING")
