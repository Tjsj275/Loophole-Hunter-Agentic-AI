-- Voltaro Electronics: operational database schema (enterprise code).
--
-- Conventions
--   * Money is INTEGER paise. Timestamps are ISO-8601 TEXT in IST, always in the
--     form 'YYYY-MM-DDTHH:MM:SS+05:30', so text order = time order.
--   * STRICT tables: SQLite refuses a value of the wrong type (e.g. text in a paise column).
--   * Request tables (refunds, invoices) store EVERY processed request, including rejected
--     ones, so they keep the raw input and carry no foreign keys: a request may name an
--     order or PO that does not exist (it is then rejected and still recorded).
--   * There is deliberately NO unique index on (customer_id, idempotency_key): the service,
--     not the database, is responsible for idempotency (see refund-service config).

CREATE TABLE customers (
    customer_id   TEXT PRIMARY KEY,
    name          TEXT NOT NULL,
    email         TEXT NOT NULL,
    city          TEXT NOT NULL,
    created_at    TEXT NOT NULL
) STRICT;

CREATE TABLE orders (
    order_id           TEXT PRIMARY KEY,
    customer_id        TEXT NOT NULL REFERENCES customers(customer_id),
    placed_at          TEXT NOT NULL,
    delivered_at       TEXT,
    amount_paid_paise  INTEGER NOT NULL CHECK (amount_paid_paise > 0),
    status             TEXT NOT NULL CHECK (status IN ('DELIVERED', 'IN_TRANSIT', 'CANCELLED')),
    items_summary      TEXT NOT NULL,
    CHECK ((status = 'DELIVERED') = (delivered_at IS NOT NULL))
) STRICT;

CREATE TABLE payments (
    payment_id      TEXT PRIMARY KEY,
    order_id        TEXT NOT NULL REFERENCES orders(order_id),
    method          TEXT NOT NULL CHECK (method IN ('UPI', 'CARD', 'NETBANKING', 'WALLET')),
    amount_paise    INTEGER NOT NULL CHECK (amount_paise > 0),
    paid_at         TEXT NOT NULL,
    instrument_ref  TEXT NOT NULL
) STRICT;

CREATE TABLE employees (
    emp_id      TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    dept        TEXT NOT NULL CHECK (dept IN ('FIN', 'PRC', 'OPS', 'FAC', 'IT', 'MKT')),
    role        TEXT NOT NULL CHECK (role IN (
                    'finance_controller', 'refund_manager', 'support_lead', 'support_agent',
                    'head_of_procurement', 'procurement_officer',
                    'dept_head', 'team_lead', 'staff')),
    manager_id  TEXT REFERENCES employees(emp_id)
) STRICT;

CREATE TABLE refunds (
    refund_id        TEXT PRIMARY KEY,
    order_id         TEXT NOT NULL,
    customer_id      TEXT NOT NULL,
    channel          TEXT NOT NULL CHECK (channel IN ('self_service', 'assisted')),
    amount_text      TEXT NOT NULL,           -- exactly as received
    amount_paise     INTEGER,                 -- NULL when the amount was invalid
    destination      TEXT NOT NULL,
    idempotency_key  TEXT NOT NULL,
    requested_at     TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('PAID', 'REJECTED', 'PENDING_APPROVAL')),
    reason_code      TEXT,
    raised_by        TEXT REFERENCES employees(emp_id),   -- support agent (assisted only)
    assigned_to      TEXT REFERENCES employees(emp_id),   -- refund manager (assisted only)
    decided_by       TEXT REFERENCES employees(emp_id),
    decided_at       TEXT,
    paid_at          TEXT,
    CHECK ((status = 'PAID') = (paid_at IS NOT NULL))
) STRICT;

CREATE TABLE chargebacks (
    chargeback_id  TEXT PRIMARY KEY,
    order_id       TEXT NOT NULL REFERENCES orders(order_id),
    amount_paise   INTEGER NOT NULL CHECK (amount_paise > 0),
    opened_at      TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('OPEN', 'RESOLVED')),
    resolved_at    TEXT,
    outcome        TEXT CHECK (outcome IN ('merchant_won', 'merchant_lost')),
    CHECK ((status = 'OPEN' AND resolved_at IS NULL AND outcome IS NULL)
        OR (status = 'RESOLVED' AND resolved_at IS NOT NULL AND outcome IS NOT NULL))
) STRICT;

CREATE TABLE delegations (
    delegation_id  TEXT PRIMARY KEY,
    delegator_id   TEXT NOT NULL REFERENCES employees(emp_id),
    delegate_id    TEXT NOT NULL REFERENCES employees(emp_id),
    scope          TEXT NOT NULL CHECK (scope IN ('PO_L1', 'PO_L2')),
    start_date     TEXT NOT NULL,             -- inclusive, YYYY-MM-DD
    end_date       TEXT NOT NULL,             -- inclusive, YYYY-MM-DD
    CHECK (start_date <= end_date),
    CHECK (delegator_id <> delegate_id)
) STRICT;

CREATE TABLE vendors (
    vendor_id       TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    category        TEXT NOT NULL,
    invoice_format  TEXT NOT NULL
) STRICT;

CREATE TABLE purchase_orders (
    po_id            TEXT PRIMARY KEY,
    requester_id     TEXT NOT NULL REFERENCES employees(emp_id),
    vendor_id        TEXT NOT NULL REFERENCES vendors(vendor_id),
    amount_paise     INTEGER NOT NULL CHECK (amount_paise > 0),
    description      TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    required_levels  TEXT NOT NULL CHECK (required_levels IN ('L1', 'L1,L2')),
    status           TEXT NOT NULL CHECK (status IN ('PENDING_APPROVAL', 'APPROVED', 'REJECTED')),
    decided_at       TEXT
) STRICT;

CREATE TABLE po_approvals (
    approval_id     TEXT PRIMARY KEY,
    po_id           TEXT NOT NULL REFERENCES purchase_orders(po_id),
    level           TEXT NOT NULL CHECK (level IN ('L1', 'L2')),
    approver_id     TEXT NOT NULL REFERENCES employees(emp_id),  -- the designated approver
    acting_user_id  TEXT NOT NULL REFERENCES employees(emp_id),  -- who actually approved
    approved_at     TEXT NOT NULL,
    UNIQUE (po_id, level)
) STRICT;

CREATE TABLE invoices (
    invoice_id    TEXT PRIMARY KEY,
    vendor_id     TEXT NOT NULL,
    po_id         TEXT NOT NULL,
    invoice_no    TEXT NOT NULL,               -- the vendor's own number, exactly as submitted
    amount_text   TEXT NOT NULL,
    amount_paise  INTEGER,
    submitted_at  TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('PAID', 'REJECTED')),
    reason_code   TEXT,
    paid_at       TEXT,
    CHECK ((status = 'PAID') = (paid_at IS NOT NULL))
) STRICT;

CREATE TABLE api_logs (
    log_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts               TEXT NOT NULL,
    service          TEXT NOT NULL,
    endpoint         TEXT NOT NULL,
    request_ref      TEXT,                     -- RF-n / PO-n / INVC-n of the request
    idempotency_key  TEXT,
    http_status      INTEGER NOT NULL,
    result_code      TEXT NOT NULL,
    latency_ms       INTEGER NOT NULL,
    config_version   TEXT NOT NULL
) STRICT;

CREATE INDEX idx_orders_customer      ON orders(customer_id);
CREATE INDEX idx_payments_order       ON payments(order_id);
CREATE INDEX idx_refunds_order        ON refunds(order_id);
CREATE INDEX idx_refunds_customer_key ON refunds(customer_id, idempotency_key);
CREATE INDEX idx_chargebacks_order    ON chargebacks(order_id);
CREATE INDEX idx_pos_requester_vendor ON purchase_orders(requester_id, vendor_id, created_at);
CREATE INDEX idx_invoices_vendor      ON invoices(vendor_id);
CREATE INDEX idx_invoices_po          ON invoices(po_id);
CREATE INDEX idx_api_logs_ref         ON api_logs(request_ref);