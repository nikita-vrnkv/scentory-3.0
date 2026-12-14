CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    telegram_id INTEGER NOT NULL UNIQUE CHECK (telegram_id > 0),
    platform TEXT NOT NULL DEFAULT 'telegram' CHECK (platform = 'telegram'),
    display_name TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    seed_key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    volume_ml INTEGER NOT NULL CHECK (typeof(volume_ml) = 'integer' AND volume_ml > 0),
    price_kopecks INTEGER NOT NULL CHECK (typeof(price_kopecks) = 'integer' AND price_kopecks > 0),
    unit_cost_kopecks INTEGER NOT NULL CHECK (typeof(unit_cost_kopecks) = 'integer' AND unit_cost_kopecks > 0),
    is_available INTEGER NOT NULL DEFAULT 1 CHECK (is_available IN (0, 1))
);
CREATE TABLE IF NOT EXISTS cart_items (
    user_id INTEGER NOT NULL REFERENCES users(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity INTEGER NOT NULL CHECK (typeof(quantity) = 'integer' AND quantity > 0),
    PRIMARY KEY (user_id, product_id)
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    recipient_name TEXT NOT NULL CHECK (length(trim(recipient_name)) > 0),
    total_kopecks INTEGER NOT NULL CHECK (typeof(total_kopecks) = 'integer' AND total_kopecks > 0),
    delivery_method TEXT NOT NULL DEFAULT 'pickup' CHECK (delivery_method = 'pickup'),
    payment_method TEXT NOT NULL DEFAULT 'telegram_test' CHECK (payment_method = 'telegram_test'),
    payment_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (payment_status IN ('pending', 'paid', 'refund_pending', 'refunded')),
    status TEXT NOT NULL DEFAULT 'Новый'
        CHECK (status IN ('Новый', 'В обработке', 'Готов к выдаче', 'Выдан', 'Отменён')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    checkout_key TEXT NOT NULL UNIQUE CHECK (length(trim(checkout_key)) > 0)
);
CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    product_name TEXT NOT NULL,
    unit_cost_kopecks INTEGER NOT NULL CHECK (typeof(unit_cost_kopecks) = 'integer' AND unit_cost_kopecks > 0),
    volume_ml INTEGER NOT NULL CHECK (typeof(volume_ml) = 'integer' AND volume_ml > 0),
    price_kopecks INTEGER NOT NULL CHECK (typeof(price_kopecks) = 'integer' AND price_kopecks > 0),
    quantity INTEGER NOT NULL CHECK (typeof(quantity) = 'integer' AND quantity > 0),
    UNIQUE (order_id, product_id)
);
CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, id);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, id);
-- Черновики принадлежат только покупателю; старые базы не импортируются.
CREATE TABLE IF NOT EXISTS checkout_drafts (
    checkout_key TEXT PRIMARY KEY NOT NULL,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
    recipient_name TEXT,
    snapshot TEXT,
    CHECK ((recipient_name IS NULL AND snapshot IS NULL)
        OR (recipient_name IS NOT NULL AND snapshot IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY NOT NULL,
    payload TEXT NOT NULL UNIQUE,
    order_id INTEGER NOT NULL UNIQUE REFERENCES orders(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    expected_amount INTEGER NOT NULL CHECK (typeof(expected_amount) = 'integer' AND expected_amount > 0),
    currency TEXT NOT NULL CHECK (currency = 'RUB'),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'succeeded')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    succeeded_at TEXT,
    telegram_charge_id TEXT UNIQUE,
    provider_charge_id TEXT UNIQUE,
    invoice_state TEXT NOT NULL DEFAULT 'not_sent' CHECK (invoice_state IN ('not_sent', 'sending', 'sent', 'unknown')),
    invoice_message_id INTEGER CHECK (invoice_message_id IS NULL OR invoice_message_id > 0),
    CHECK ((state = 'pending' AND succeeded_at IS NULL AND telegram_charge_id IS NULL AND provider_charge_id IS NULL)
        OR (state = 'succeeded' AND succeeded_at IS NOT NULL AND length(telegram_charge_id) > 0 AND length(provider_charge_id) > 0))
);
CREATE TABLE IF NOT EXISTS refund_requests (
    id INTEGER PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES orders(id),
    payment_id TEXT NOT NULL REFERENCES payments(id),
    provider_payment_id TEXT NOT NULL,
    shop_id TEXT NOT NULL,
    amount_kopecks INTEGER NOT NULL CHECK (typeof(amount_kopecks) = 'integer' AND amount_kopecks > 0),
    currency TEXT NOT NULL CHECK (currency = 'RUB'),
    author_id INTEGER CHECK (author_id IS NULL OR author_id > 0),
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL,
    first_post_at TEXT,
    state TEXT NOT NULL CHECK (state IN ('queued', 'sending', 'pending', 'succeeded', 'canceled', 'unknown', 'error')),
    provider_refund_id TEXT UNIQUE,
    succeeded_at TEXT,
    message_code TEXT,
    lease_token TEXT,
    lease_until TEXT,
    last_checked_at TEXT,
    kind TEXT NOT NULL DEFAULT 'sale' CHECK (kind IN ('sale', 'late_payment')),
    reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at TEXT,
    CHECK ((kind = 'sale' AND author_id IS NOT NULL)
        OR (kind = 'late_payment' AND author_id IS NULL AND reason IS NOT NULL)),
    CHECK ((state = 'succeeded' AND succeeded_at IS NOT NULL AND provider_refund_id IS NOT NULL)
        OR (state != 'succeeded' AND succeeded_at IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_refund_active ON refund_requests(order_id) WHERE state != 'canceled';
CREATE TABLE IF NOT EXISTS financial_operations (
    id INTEGER PRIMARY KEY,
    type TEXT NOT NULL CHECK (type IN ('receipt', 'refund', 'expense')),
    amount_kopecks INTEGER NOT NULL CHECK (typeof(amount_kopecks) = 'integer' AND amount_kopecks > 0),
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    order_id INTEGER REFERENCES orders(id),
    payment_id TEXT REFERENCES payments(id),
    refund_request_id INTEGER UNIQUE REFERENCES refund_requests(id),
    external_event_id TEXT UNIQUE,
    source TEXT NOT NULL CHECK (source IN ('telegram', 'manager', 'yookassa')),
    CHECK ((type = 'receipt' AND source = 'telegram' AND order_id IS NOT NULL
        AND payment_id IS NOT NULL AND external_event_id IS NOT NULL AND refund_request_id IS NULL)
        OR (type = 'refund' AND source = 'yookassa' AND order_id IS NOT NULL
        AND payment_id IS NOT NULL AND external_event_id IS NOT NULL AND refund_request_id IS NOT NULL)
        OR (type = 'expense' AND source = 'manager' AND order_id IS NULL
        AND payment_id IS NULL AND external_event_id IS NULL AND refund_request_id IS NULL)),
    UNIQUE(order_id, type)
);
CREATE INDEX IF NOT EXISTS idx_operations_date ON financial_operations(occurred_at, id);
CREATE TABLE IF NOT EXISTS expenses (
    id INTEGER PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    author_id INTEGER NOT NULL CHECK (author_id > 0),
    created_at TEXT NOT NULL
);
-- Immutable snapshots, including cancellation with the last known values.
CREATE TABLE IF NOT EXISTS expense_revisions (
    id INTEGER PRIMARY KEY,
    expense_id INTEGER NOT NULL REFERENCES expenses(id),
    revision INTEGER NOT NULL CHECK (revision > 0),
    operation_id INTEGER NOT NULL UNIQUE REFERENCES financial_operations(id),
    category TEXT NOT NULL CHECK (category IN ('packaging', 'advertising', 'transport', 'other')),
    amount_kopecks INTEGER NOT NULL CHECK (typeof(amount_kopecks) = 'integer'
        AND amount_kopecks > 0 AND amount_kopecks <= 1000000000),
    accounting_date TEXT NOT NULL,
    description TEXT NOT NULL CHECK (length(trim(description)) BETWEEN 1 AND 300),
    author_id INTEGER NOT NULL CHECK (author_id > 0),
    recorded_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'cancelled')),
    request_key TEXT,
    UNIQUE(expense_id, revision)
);
CREATE TABLE IF NOT EXISTS notification_jobs (
    id INTEGER PRIMARY KEY,
    payment_id TEXT NOT NULL UNIQUE REFERENCES payments(id),
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'sent')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    sent_at TEXT
);
