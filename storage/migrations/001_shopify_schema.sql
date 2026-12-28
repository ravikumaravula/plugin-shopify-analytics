-- shopify-analytics 001: core tables
--
-- One row per Shopify record, keyed by Shopify's own id, so a repeated sync
-- updates rows instead of duplicating them. Money is in the store's currency.
-- No customer name, email, phone or street address is stored.

CREATE TABLE IF NOT EXISTS shopify_orders (
    id                 BIGINT        PRIMARY KEY,
    name               TEXT          NOT NULL,
    customer_id        BIGINT,
    created_at         TIMESTAMPTZ   NOT NULL,
    processed_at       TIMESTAMPTZ   NOT NULL,
    order_date         DATE          NOT NULL,
    updated_at         TIMESTAMPTZ   NOT NULL,
    cancelled_at       TIMESTAMPTZ,
    financial_status   TEXT,
    fulfillment_status TEXT,
    source             TEXT,
    channel            TEXT,
    ship_country       TEXT,
    currency           TEXT          NOT NULL,
    customer_currency  TEXT,
    taxes_included     BOOLEAN       NOT NULL,
    subtotal           NUMERIC(18,4),
    discounts          NUMERIC(18,4),
    shipping           NUMERIC(18,4),
    tax                NUMERIC(18,4),
    total              NUMERIC(18,4) NOT NULL,
    refunded           NUMERIC(18,4) NOT NULL,
    current_total      NUMERIC(18,4) NOT NULL,
    ledger_total       NUMERIC(18,4) NOT NULL,
    is_test            BOOLEAN       NOT NULL,
    is_deleted         BOOLEAN       NOT NULL DEFAULT false,
    in_reports         BOOLEAN       NOT NULL DEFAULT false,
    synced_at          TIMESTAMPTZ   NOT NULL
);
CREATE INDEX IF NOT EXISTS shopify_orders_date_idx     ON shopify_orders (order_date) WHERE in_reports;
CREATE INDEX IF NOT EXISTS shopify_orders_customer_idx ON shopify_orders (customer_id, order_date) WHERE in_reports;
CREATE INDEX IF NOT EXISTS shopify_orders_created_idx  ON shopify_orders (created_at);

CREATE TABLE IF NOT EXISTS shopify_order_lines (
    id               BIGINT        PRIMARY KEY,
    order_id         BIGINT        NOT NULL,
    product_id       BIGINT,
    variant_id       BIGINT,
    title            TEXT          NOT NULL,
    variant_title    TEXT,
    sku              TEXT,
    vendor           TEXT,
    quantity         INTEGER       NOT NULL,
    current_quantity INTEGER       NOT NULL,
    unit_price       NUMERIC(18,4) NOT NULL,
    line_total       NUMERIC(18,4) NOT NULL,
    is_gift_card     BOOLEAN       NOT NULL,
    synced_at        TIMESTAMPTZ   NOT NULL
);
CREATE INDEX IF NOT EXISTS shopify_order_lines_order_idx   ON shopify_order_lines (order_id);
CREATE INDEX IF NOT EXISTS shopify_order_lines_product_idx ON shopify_order_lines (product_id);

-- Shopify's sales ledger: an entry per sale, edit and return, each on its own
-- day. net_sales = gross_sales - discounts - returns;
-- total_sales = net_sales + shipping + fees + taxes.
CREATE TABLE IF NOT EXISTS shopify_sales (
    id           TEXT          PRIMARY KEY,
    order_id     BIGINT        NOT NULL,
    line_id      BIGINT,
    happened_at  TIMESTAMPTZ   NOT NULL,
    sale_date    DATE          NOT NULL,
    action       TEXT          NOT NULL,
    line_type    TEXT          NOT NULL,
    quantity     INTEGER,
    gross_sales  NUMERIC(18,4) NOT NULL,
    discounts    NUMERIC(18,4) NOT NULL,
    returns      NUMERIC(18,4) NOT NULL,
    net_sales    NUMERIC(18,4) NOT NULL,
    shipping     NUMERIC(18,4) NOT NULL,
    fees         NUMERIC(18,4) NOT NULL,
    taxes        NUMERIC(18,4) NOT NULL,
    total_sales  NUMERIC(18,4) NOT NULL,
    total_amount NUMERIC(18,4) NOT NULL,
    synced_at    TIMESTAMPTZ   NOT NULL
);
CREATE INDEX IF NOT EXISTS shopify_sales_date_idx  ON shopify_sales (sale_date);
CREATE INDEX IF NOT EXISTS shopify_sales_order_idx ON shopify_sales (order_id);

CREATE TABLE IF NOT EXISTS shopify_customers (
    id            BIGINT        PRIMARY KEY,
    created_at    TIMESTAMPTZ   NOT NULL,
    updated_at    TIMESTAMPTZ   NOT NULL,
    account_state TEXT          NOT NULL,
    country       TEXT,
    order_count   INTEGER       NOT NULL,
    amount_spent  NUMERIC(18,4) NOT NULL,
    currency      TEXT          NOT NULL,
    is_deleted    BOOLEAN       NOT NULL DEFAULT false,
    synced_at     TIMESTAMPTZ   NOT NULL
);
CREATE INDEX IF NOT EXISTS shopify_customers_created_idx ON shopify_customers (created_at);

CREATE TABLE IF NOT EXISTS shopify_products (
    id            BIGINT      PRIMARY KEY,
    title         TEXT        NOT NULL,
    handle        TEXT        NOT NULL,
    vendor        TEXT,
    product_type  TEXT,
    status        TEXT        NOT NULL,
    inventory     INTEGER     NOT NULL,
    variant_count INTEGER     NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL,
    published_at  TIMESTAMPTZ,
    is_deleted    BOOLEAN     NOT NULL DEFAULT false,
    synced_at     TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS shopify_variants (
    id         BIGINT        PRIMARY KEY,
    product_id BIGINT        NOT NULL,
    title      TEXT          NOT NULL,
    sku        TEXT,
    price      NUMERIC(18,4) NOT NULL,
    inventory  INTEGER,
    synced_at  TIMESTAMPTZ   NOT NULL
);
CREATE INDEX IF NOT EXISTS shopify_variants_product_idx ON shopify_variants (product_id);

-- One row per dataset: how its last sync went, and how its row count compares
-- with Shopify's own count. Shown on the Data health page.
CREATE TABLE IF NOT EXISTS shopify_sync_status (
    dataset         TEXT        PRIMARY KEY,
    status          TEXT        NOT NULL,
    message         TEXT        NOT NULL DEFAULT '',
    mode            TEXT,
    rows_read       INTEGER     NOT NULL DEFAULT 0,
    last_success_at TIMESTAMPTZ,
    checked_period  TEXT,
    shopify_count   INTEGER,
    stored_count    INTEGER,
    updated_at      TIMESTAMPTZ NOT NULL
);

-- Small key/value checkpoint: the store, and where each dataset's sync is.
CREATE TABLE IF NOT EXISTS shopify_sync_state (
    key        TEXT        PRIMARY KEY,
    value      JSONB       NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
