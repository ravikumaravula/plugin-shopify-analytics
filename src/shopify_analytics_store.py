"""
src/shopify_analytics_store.py: settings, checkpoints and database writes.

Shared by the sync, the hook and the routes. Credentials and settings come
through the SDK only.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from psycopg2.extras import execute_values
from psycopg2.sql import SQL, Composed, Identifier

from nousviz_sdk import get_credentials, get_pg_conn
from nousviz_sdk.settings import get_connection_field, get_setting

from shopify_analytics_client import ShopifyAuthError, ShopifyClient
from shopify_analytics_queries import DATASETS
from shopify_analytics_records import Row, customer_row, order_rows, product_rows

PLUGIN_SLUG = "shopify-analytics"
DEFAULT_FULL_REFRESH_DAYS = 7
MAX_FULL_REFRESH_DAYS = 90


# ── configuration ────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Config:
    shop: str
    client_id: str
    client_secret: str
    access_token: str
    datasets: tuple[str, ...]       # the ones switched on, in sync order
    test_orders: str                # auto, yes or no
    full_refresh_days: int          # 0 = only when asked

    def client(self, **options: Any) -> ShopifyClient:
        return ShopifyClient(self.shop, client_id=self.client_id, client_secret=self.client_secret,
                             access_token=self.access_token, **options)

    def counts_test_orders(self, shop: dict[str, Any]) -> bool:
        """Test orders are left out, as in Shopify's reports, except on a
        development store, where every order is a test order."""
        return self.test_orders == "yes" or (self.test_orders == "auto" and shop["is_development"])


def load_config() -> Config:
    """Raises ShopifyAuthError when the connection is not filled in."""
    secrets = get_credentials(PLUGIN_SLUG, ["client_secret", "access_token"])
    shop = _text(get_connection_field(PLUGIN_SLUG, "shop_domain"))
    client_id = _text(get_connection_field(PLUGIN_SLUG, "client_id"))
    client_secret, access_token = _text(secrets["client_secret"]), _text(secrets["access_token"])
    if not shop:
        raise ShopifyAuthError("No store domain saved. Add it on the Settings tab, for example my-store.myshopify.com.")
    if bool(client_id) != bool(client_secret) and not access_token:
        missing = "client secret" if client_id else "client ID"
        raise ShopifyAuthError(f"The {missing} is missing. Signing in needs both the client ID and the client secret.")
    test_orders = _text(get_setting(PLUGIN_SLUG, "include_test_orders")).lower()
    return Config(
        shop=shop, client_id=client_id, client_secret=client_secret, access_token=access_token,
        datasets=tuple(kind for kind in DATASETS if _is_on(get_setting(PLUGIN_SLUG, f"sync_{kind}"))),
        test_orders=test_orders if test_orders in ("yes", "no") else "auto",
        full_refresh_days=_days(get_setting(PLUGIN_SLUG, "full_refresh_days")),
    )


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _is_on(value: Any) -> bool:
    return _text(value).lower() not in ("no", "false", "off", "0")      # unset is on, as the default says


def _days(value: Any) -> int:
    try:
        return max(0, min(MAX_FULL_REFRESH_DAYS, int(float(_text(value)))))
    except (ValueError, OverflowError):
        return DEFAULT_FULL_REFRESH_DAYS


# ── checkpoints ──────────────────────────────────────────────────────────────

def get_state(key: str) -> dict[str, Any]:
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT value FROM shopify_sync_state WHERE key = %s", (key,))
        row = cur.fetchone()
    return row[0] if row else {}


def set_state(key: str, value: dict[str, Any]) -> None:
    with get_pg_conn() as conn:
        _write_state(conn.cursor(), key, value)


def _write_state(cur: Any, key: str, value: dict[str, Any]) -> None:
    cur.execute(
        """INSERT INTO shopify_sync_state (key, value, updated_at) VALUES (%s, %s::jsonb, now())
           ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
        (key, json.dumps(value)))


def cursor_key(kind: str) -> str:
    return f"cursor:{kind}"


def check_shop(shop: dict[str, Any]) -> None:
    """Refuse to mix a second store into the tables."""
    held = get_state("shop")
    if held and held["id"] != shop["id"]:
        raise ShopifyAuthError(
            f"This plugin already holds data from {held['domain']}, but the connection now points at "
            f"{shop['domain']}. Nothing was synced. Point it back, or uninstall the plugin with its data and "
            "install it again for the new store.")


# ── writing records ──────────────────────────────────────────────────────────

def _upsert(cur: Any, table: str, rows: list[Row], stamp: dt.datetime, **fixed: Any) -> None:
    """Insert or update `rows` by id. All rows have the same keys."""
    if not rows:
        return
    unique = {row["id"]: {**row, **fixed, "synced_at": stamp} for row in rows}     # an id may repeat in a page
    columns = list(next(iter(unique.values())))
    statement: Composed = SQL(
        "INSERT INTO {table} ({columns}) VALUES %s ON CONFLICT (id) DO UPDATE SET {updates}"
    ).format(
        table=Identifier(table),
        columns=SQL(", ").join(map(Identifier, columns)),
        updates=SQL(", ").join(SQL("{0} = EXCLUDED.{0}").format(Identifier(c)) for c in columns if c != "id"),
    )
    execute_values(cur, statement, [tuple(row.values()) for row in unique.values()], page_size=500)


def write_page(kind: str, nodes: list[dict[str, Any]], zone: ZoneInfo, cursor: dict[str, Any]) -> None:
    """One page and its checkpoint, together or not at all. A record's lines,
    ledger entries or variants are replaced, so none can be left over. Every row
    of one read gets the same synced_at, the read's start: mark_deleted uses it."""
    stamp = dt.datetime.fromisoformat(cursor["started"])
    with get_pg_conn() as conn:
        cur = conn.cursor()
        if kind == "orders":
            records = [order_rows(node, zone) for node in nodes]
            ids = [order["id"] for order, _, _ in records]
            cur.execute("DELETE FROM shopify_order_lines WHERE order_id = ANY(%s)", (ids,))
            cur.execute("DELETE FROM shopify_sales WHERE order_id = ANY(%s)", (ids,))
            _upsert(cur, "shopify_orders", [order for order, _, _ in records], stamp, is_deleted=False)
            _upsert(cur, "shopify_order_lines", [line for _, lines, _ in records for line in lines], stamp)
            _upsert(cur, "shopify_sales", [sale for _, _, sales in records for sale in sales], stamp)
        elif kind == "products":
            products = [product_rows(node) for node in nodes]
            cur.execute("DELETE FROM shopify_variants WHERE product_id = ANY(%s)", ([p["id"] for p, _ in products],))
            _upsert(cur, "shopify_products", [product for product, _ in products], stamp, is_deleted=False)
            _upsert(cur, "shopify_variants", [v for _, variants in products for v in variants], stamp)
        else:
            _upsert(cur, "shopify_customers", [customer_row(node) for node in nodes], stamp, is_deleted=False)
        _write_state(cur, cursor_key(kind), cursor)


_MARK_DELETED = {
    "orders": "UPDATE shopify_orders SET is_deleted = true WHERE synced_at <> %s AND created_at >= %s AND NOT is_deleted",
    "customers": "UPDATE shopify_customers SET is_deleted = true WHERE synced_at <> %s AND created_at >= %s AND NOT is_deleted",
    "products": "UPDATE shopify_products SET is_deleted = true WHERE synced_at <> %s AND created_at >= %s AND NOT is_deleted",
}


def mark_deleted(kind: str, started: dt.datetime, visible_from: dt.datetime | None) -> None:
    """After a COMPLETE full read that began at `started`: flag the records it
    did not return, which are those without its stamp. The two are compared for
    equality, never as times, because a server's clock can step back. Records
    created before `visible_from` are not judged: they may just be outside what
    Shopify lets the app see."""
    oldest = visible_from or dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    with get_pg_conn() as conn:
        conn.cursor().execute(_MARK_DELETED[kind], (started, oldest))


def refresh_in_reports(include_test: bool) -> None:
    """`in_reports` is what every dashboard filters on: not deleted, and not a
    test order unless those are included."""
    with get_pg_conn() as conn:
        conn.cursor().execute(
            """UPDATE shopify_orders SET in_reports = NOT in_reports
               WHERE in_reports IS DISTINCT FROM (NOT is_deleted AND (%s OR NOT is_test))""", (include_test,))


# ── how the sync went ────────────────────────────────────────────────────────

_COUNT_STORED = {
    "orders": "SELECT count(*) FROM shopify_orders WHERE NOT is_deleted AND created_at >= %s AND created_at < %s",
    "customers": "SELECT count(*) FROM shopify_customers WHERE NOT is_deleted AND created_at >= %s AND created_at < %s",
    "products": "SELECT count(*) FROM shopify_products WHERE NOT is_deleted AND created_at >= %s AND created_at < %s",
}


def count_stored(kind: str, start: dt.datetime, end: dt.datetime) -> int:
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute(_COUNT_STORED[kind], (start, end))
        return cur.fetchone()[0]


def save_status(kind: str, status: str, message: str = "", *, mode: str | None = None, rows_read: int = 0,
                period: str | None = None, shopify_count: int | None = None, stored_count: int | None = None) -> None:
    """The last success time is kept when a later run fails."""
    with get_pg_conn() as conn:
        conn.cursor().execute(
            """INSERT INTO shopify_sync_status AS s (dataset, status, message, mode, rows_read, last_success_at,
                                                     checked_period, shopify_count, stored_count, updated_at)
               VALUES (%s, %s, %s, %s, %s, CASE WHEN %s THEN now() END, %s, %s, %s, now())
               ON CONFLICT (dataset) DO UPDATE SET
                   status = EXCLUDED.status, message = EXCLUDED.message, mode = EXCLUDED.mode,
                   rows_read = EXCLUDED.rows_read,
                   last_success_at = coalesce(EXCLUDED.last_success_at, s.last_success_at),
                   checked_period = EXCLUDED.checked_period, shopify_count = EXCLUDED.shopify_count,
                   stored_count = EXCLUDED.stored_count, updated_at = now()""",
            (kind, status, message, mode, rows_read, status == "ok", period, shopify_count, stored_count))


def read_status() -> dict[str, dict[str, Any]]:
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute("""SELECT dataset, status, message, last_success_at, shopify_count, stored_count
                       FROM shopify_sync_status ORDER BY dataset""")
        rows = cur.fetchall()
    return {r[0]: {"status": r[1], "message": r[2], "last_success_at": r[3] and r[3].isoformat(),
                   "shopify_count": r[4], "stored_count": r[5]} for r in rows}
