"""
demo/load.py: fill a local NousViz with the demo store, or empty it again.

Runs the plugin's real sync against the fake Shopify and writes to NousViz's
database, so the dashboards can be seen without a Shopify store. Install the
plugin first, then from the nousviz-app folder:

    .venv/bin/pip install graphql-core
    .venv/bin/python plugins/installed/shopify-analytics/demo/load.py
    .venv/bin/python plugins/installed/shopify-analytics/demo/load.py --remove

It refuses to touch a database that holds a real store.
"""

from __future__ import annotations

import contextlib
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg2
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "demo"), str(Path.cwd() / "sdk")]

import shopify_analytics_store as store  # noqa: E402
from fake_shopify import CLIENT_ID, CLIENT_SECRET, FakeShopify  # noqa: E402
from shopify_analytics_client import ShopifyClient  # noqa: E402
from shopify_analytics_queries import DATASETS  # noqa: E402
from shopify_analytics_sync import ShopifyAnalyticsSync  # noqa: E402

ENV = dotenv_values(Path.cwd() / ".env")


@contextlib.contextmanager
def connect() -> Iterator[Any]:
    """The SDK gives a database connection only to processes NousViz starts, so
    this script opens its own from NousViz's .env."""
    conn = psycopg2.connect(host=ENV.get("POSTGRES_HOST") or "localhost", port=ENV.get("POSTGRES_PORT") or 5432,
                            dbname=ENV.get("POSTGRES_DB") or "nousviz", user=ENV.get("POSTGRES_USER") or "nousviz",
                            password=ENV.get("POSTGRES_PASSWORD"))
    try:
        with conn:                      # commits, or rolls back on an error
            yield conn
    finally:
        conn.close()


class DemoConfig(store.Config):
    def client(self) -> ShopifyClient:
        shopify = FakeShopify()
        return super().client(transport=shopify, sleep=shopify.sleep, clock=shopify.clock)


def main() -> None:
    if not ENV:
        sys.exit("Run this from the nousviz-app folder: no .env found here.")
    store.get_pg_conn = connect
    config = DemoConfig(shop="nousviz-demo.myshopify.com", client_id=CLIENT_ID, client_secret=CLIENT_SECRET,
                        access_token="", datasets=tuple(DATASETS), test_orders="auto", full_refresh_days=7)
    held = store.get_state("shop")
    if held and held["domain"] != config.shop:
        sys.exit(f"The database holds data from {held['domain']}. Nothing was changed.")
    if "--remove" in sys.argv:
        with connect() as conn:
            conn.cursor().execute("""TRUNCATE shopify_orders, shopify_order_lines, shopify_sales, shopify_customers,
                                     shopify_products, shopify_variants, shopify_sync_status, shopify_sync_state""")
        print("Removed the demo store.")
        return
    store.load_config = lambda: config
    script = ShopifyAnalyticsSync()
    script.log_sync_result = lambda **_: None       # there is no job to record it on
    result = script.run()
    print(f"Loaded the demo store: {result['rows_synced']} records.")


if __name__ == "__main__":
    main()
