"""Additive, versioned inventory migration inside the caller's write transaction."""

INVENTORY_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS schema_migrations (
        version TEXT PRIMARY KEY NOT NULL,
        applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
    )""",
    """CREATE TABLE IF NOT EXISTS inventory_balances (
        product_id INTEGER PRIMARY KEY REFERENCES products(id),
        on_hand INTEGER NOT NULL DEFAULT 0 CHECK (typeof(on_hand) = 'integer' AND on_hand >= 0),
        reserved INTEGER NOT NULL DEFAULT 0 CHECK (typeof(reserved) = 'integer' AND reserved >= 0),
        CHECK (reserved <= on_hand)
    )""",
    """CREATE TABLE IF NOT EXISTS inventory_movements (
        id INTEGER PRIMARY KEY,
        type TEXT NOT NULL CHECK (type = 'receipt'),
        product_id INTEGER NOT NULL REFERENCES products(id),
        delta_on_hand INTEGER NOT NULL
            CHECK (typeof(delta_on_hand) = 'integer' AND delta_on_hand > 0),
        delta_reserved INTEGER NOT NULL DEFAULT 0 CHECK (delta_reserved = 0),
        occurred_at TEXT NOT NULL,
        author_id INTEGER NOT NULL CHECK (typeof(author_id) = 'integer' AND author_id > 0),
        operation_key TEXT NOT NULL UNIQUE CHECK (length(operation_key) BETWEEN 16 AND 128)
    )""",
)


async def migrate_inventory(db):
    for statement in INVENTORY_SCHEMA:
        await db.execute(statement)
    # Existing and newly introduced catalog entries always start at zero.
    # Never derive stock from historical orders, payments or refunds.
    await db.execute(
        "INSERT INTO inventory_balances (product_id) SELECT id FROM products WHERE 1 "
        "ON CONFLICT(product_id) DO NOTHING")
    await db.execute(
        "INSERT INTO schema_migrations (version) VALUES ('003_inventory_receipts') "
        "ON CONFLICT(version) DO NOTHING")


RESERVATION_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS reservations (
        id INTEGER PRIMARY KEY,
        order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),
        state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'consumed', 'released')),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL CHECK (expires_at > created_at),
        released_at TEXT,
        release_reason TEXT,
        CHECK ((state = 'released' AND released_at IS NOT NULL AND release_reason IS NOT NULL)
            OR (state != 'released' AND released_at IS NULL AND release_reason IS NULL))
    )""",
    """CREATE TABLE IF NOT EXISTS reservation_items (
        reservation_id INTEGER NOT NULL REFERENCES reservations(id),
        product_id INTEGER NOT NULL REFERENCES products(id),
        quantity INTEGER NOT NULL CHECK (typeof(quantity) = 'integer' AND quantity > 0),
        PRIMARY KEY (reservation_id, product_id)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_reservations_active
        ON reservations(expires_at, id) WHERE state = 'active'""",
    """CREATE TABLE IF NOT EXISTS checkout_requests (
        user_id INTEGER NOT NULL REFERENCES users(id),
        checkout_key TEXT NOT NULL,
        fingerprint TEXT NOT NULL CHECK (length(fingerprint) = 64),
        result TEXT NOT NULL,
        PRIMARY KEY (user_id, checkout_key)
    )""",
)

MOVEMENTS_SCHEMA = """CREATE TABLE inventory_movements_v4 (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('receipt', 'reserve')),
    product_id INTEGER NOT NULL REFERENCES products(id),
    delta_on_hand INTEGER NOT NULL CHECK (typeof(delta_on_hand) = 'integer'),
    delta_reserved INTEGER NOT NULL DEFAULT 0 CHECK (typeof(delta_reserved) = 'integer'),
    occurred_at TEXT NOT NULL,
    author_id INTEGER CHECK (author_id IS NULL OR (typeof(author_id) = 'integer' AND author_id > 0)),
    operation_key TEXT NOT NULL UNIQUE CHECK (length(operation_key) BETWEEN 16 AND 128),
    order_id INTEGER REFERENCES orders(id),
    reservation_id INTEGER REFERENCES reservations(id),
    CHECK ((type = 'receipt' AND delta_on_hand > 0 AND delta_reserved = 0
            AND author_id IS NOT NULL AND order_id IS NULL AND reservation_id IS NULL)
        OR (type = 'reserve' AND delta_on_hand = 0 AND delta_reserved > 0
            AND author_id IS NULL AND order_id IS NOT NULL AND reservation_id IS NOT NULL))
)"""


async def migrate_reservations(db):
    for statement in RESERVATION_SCHEMA:
        await db.execute(statement)
    async with db.execute("PRAGMA table_info(inventory_movements)") as cursor:
        columns = {row["name"] for row in await cursor.fetchall()}
    if "reservation_id" not in columns:
        await db.execute(MOVEMENTS_SCHEMA)
        await db.execute(
            "INSERT INTO inventory_movements_v4 "
            "(id, type, product_id, delta_on_hand, delta_reserved, occurred_at, author_id, operation_key) "
            "SELECT id, type, product_id, delta_on_hand, delta_reserved, occurred_at, author_id, "
            "operation_key FROM inventory_movements")
        await db.execute("DROP TABLE inventory_movements")
        await db.execute("ALTER TABLE inventory_movements_v4 RENAME TO inventory_movements")
    await db.execute(
        "INSERT INTO schema_migrations (version) VALUES ('004_atomic_reservations') "
        "ON CONFLICT(version) DO NOTHING")
