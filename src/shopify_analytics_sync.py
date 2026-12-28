"""
src/shopify_analytics_sync.py: the sync (every 6 hours and on Run sync).

Products, customers and orders are each read in one of two ways:
  full         every record, in id order. The first sync, again every
               `full_refresh_days`, and whenever the app's access has changed.
               The only read that notices records deleted in Shopify.
  incremental  only records updated since the last run.

Every page is stored together with its position, so a run that is cancelled,
fails or runs out of time is continued by the next one, not started again.
Writes replace by Shopify id: reading a record twice never duplicates it.

A dataset the app may not read is skipped and reported. Any other problem with
a dataset is reported too, the remaining datasets still sync, and the run ends
as failed.
"""

from __future__ import annotations

import datetime as dt
import logging
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from nousviz_sdk import log_event  # noqa: E402
from nousviz_sdk.jobs import check_cancelled, heartbeat  # noqa: E402
from nousviz_sdk.sync import BaseSyncScript  # noqa: E402

import shopify_analytics_store as store  # noqa: E402
from shopify_analytics_client import (  # noqa: E402
    FULL, INCREMENTAL, ShopifyAccessError, ShopifyAuthError, ShopifyClient, ShopifyError, ShopifyWindowError)
from shopify_analytics_queries import ALL_ORDERS_SCOPE, DATASETS  # noqa: E402

# A change can take a moment to reach Shopify's search, so each incremental
# read starts a little before the previous one began.
OVERLAP = dt.timedelta(minutes=15)
# Without read_all_orders an app sees orders created in the last 60 days. One
# day less is judged for deletions, so an order just ageing out is not flagged.
VISIBLE_ORDERS = dt.timedelta(days=59)
# Orders are compared with Shopify's count over a recent period, which every app
# can see in full; customers and products as a whole.
CHECKED_ORDERS = dt.timedelta(days=30)
EVER = dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)

logging.getLogger("httpx").setLevel(logging.WARNING)        # one line per request would bury the errors


class Cancelled(Exception):
    """The operator pressed Cancel."""


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def stamp(moment: dt.datetime) -> str:
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def has_scope(scopes: list[str], scope: str) -> bool:
    return scope in scopes or scope.replace("read_", "write_", 1) in scopes     # write access includes read


def access_view(kind: str, shop: dict[str, Any]) -> list[str]:
    """What shapes the rows a full read stores. When it changes, what is stored
    no longer matches what the app can see, so everything is read again."""
    if kind != "orders":
        return []
    extra = [s for s in (ALL_ORDERS_SCOPE, "read_customers", "read_products") if has_scope(shop["scopes"], s)]
    return [*extra, shop["time_zone"]]


def plan(cursor: dict[str, Any], view: list[str], now: dt.datetime, full_refresh_days: int) -> dict[str, Any]:
    """The cursor to run with: an unfinished read to continue, an incremental
    read, or a new full read."""
    if cursor.get("view") == view:
        if cursor.get("mode"):
            return cursor
        due = full_refresh_days and now - dt.datetime.fromisoformat(cursor["last_full"]) >= dt.timedelta(
            days=full_refresh_days)
        if not due:
            return {**cursor, "mode": INCREMENTAL, "position": cursor["watermark"], "started": now.isoformat()}
    return {"view": view, "mode": FULL, "position": None, "started": now.isoformat()}


def finished(cursor: dict[str, Any]) -> dict[str, Any]:
    """The cursor after a completed read: changes since it began come next."""
    started = dt.datetime.fromisoformat(cursor["started"])
    return {"view": cursor["view"], "watermark": stamp(started - OVERLAP),
            "last_full": cursor["started"] if cursor["mode"] == FULL else cursor["last_full"]}


class ShopifyAnalyticsSync(BaseSyncScript):
    plugin_id = store.PLUGIN_SLUG

    def run(self, since: Any = None) -> dict[str, Any]:
        """`since` is ignored: each dataset keeps its own position."""
        config = store.load_config()
        if not config.datasets:
            raise ShopifyError("Every dataset is switched off on the Settings tab. Turn on at least one.")
        rows = dict.fromkeys(config.datasets, 0)
        skipped: dict[str, str] = {}
        failed: dict[str, str] = {}
        cancelled = False
        with config.client() as client:
            shop = client.shop_info()
            store.check_shop(shop)
            store.set_state("shop", shop)
            for kind in DATASETS:
                if kind not in config.datasets:
                    store.save_status(kind, "off", "Switched off on the Settings tab.")
                    store.set_state(store.cursor_key(kind), {})     # start afresh if it is switched on again
                    continue
                try:
                    if check_cancelled():
                        raise Cancelled
                    self._sync_dataset(client, kind, shop, config, rows)
                except Cancelled:
                    cancelled = True
                    break
                except ShopifyAuthError:
                    raise
                except ShopifyAccessError as exc:
                    skipped[kind] = str(exc)
                    store.save_status(kind, "no access", str(exc))
                    log_event("warn", f"Shopify {kind} skipped", detail={"reason": str(exc)})
                except ShopifyError as exc:
                    failed[kind] = str(exc)
                    store.save_status(kind, "error", str(exc), rows_read=rows[kind])
                    log_event("error", f"Shopify {kind} sync failed", detail={"error": str(exc)})
            store.refresh_in_reports(config.counts_test_orders(shop))
            details = {"store": shop["domain"], "rows": rows, "skipped": skipped, "failed": failed,
                       "cancelled": cancelled, "requests": client.requests, "rate_limit_waits": client.waits,
                       "warnings": list(client.warnings)}
        self.log_sync_result(rows_synced=sum(rows.values()), rows_failed=len(failed), details=details)
        for warning in details["warnings"]:
            log_event("warn", "Shopify withheld part of the data", detail={"reason": warning})
        problems = [*failed.values(), *skipped.values()]
        if failed or len(skipped) == len(config.datasets):
            raise ShopifyError(" ".join(problems))
        return {"rows_synced": sum(rows.values()), "errors": problems}

    def _sync_dataset(self, client: ShopifyClient, kind: str, shop: dict[str, Any], config: store.Config,
                      rows: dict[str, int]) -> None:
        scope = DATASETS[kind].scope
        if not has_scope(shop["scopes"], scope):
            raise ShopifyAccessError(f"The app does not have the {scope} scope, so {kind} cannot be read. Add it to a "
                                     "new version of the app in the Dev Dashboard and approve it on the store.")
        view = access_view(kind, shop)
        cursor = plan(store.get_state(store.cursor_key(kind)), view, utc_now(), config.full_refresh_days)
        try:
            self._read(client, kind, shop, cursor, rows)
        except ShopifyWindowError:                                  # a mass update: read in id order instead
            cursor = plan({}, view, utc_now(), 0)
            self._read(client, kind, shop, cursor, rows)

        sees_everything = kind != "orders" or ALL_ORDERS_SCOPE in view
        if cursor["mode"] == FULL:
            store.mark_deleted(kind, dt.datetime.fromisoformat(cursor["started"]),
                               None if sees_everything else utc_now() - VISIBLE_ORDERS)
        store.set_state(store.cursor_key(kind), finished(cursor))
        self._check(client, kind, cursor, rows[kind], sees_everything)

    def _read(self, client: ShopifyClient, kind: str, shop: dict[str, Any], cursor: dict[str, Any],
              rows: dict[str, int]) -> None:
        """Store every page; `cursor` moves forward with each."""
        variables = {} if kind != "orders" else {
            "withCustomers": has_scope(shop["scopes"], "read_customers"),
            "withProducts": has_scope(shop["scopes"], "read_products"),
        }
        zone = ZoneInfo(shop["time_zone"])
        for nodes, position in client.pages(kind, cursor["mode"], cursor["position"], variables):
            cursor["position"] = position
            store.write_page(kind, nodes, zone, cursor)
            rows[kind] += len(nodes)
            heartbeat(progress={"phase": kind, "mode": cursor["mode"], "rows": rows[kind]})
            if check_cancelled():
                raise Cancelled

    def _check(self, client: ShopifyClient, kind: str, cursor: dict[str, Any], rows_read: int,
               sees_everything: bool) -> None:
        """Compare the number stored with Shopify's own count, for records
        created before this read began."""
        end = dt.datetime.fromisoformat(cursor["started"]).replace(microsecond=0)
        start, period = (end - CHECKED_ORDERS, "last 30 days") if kind == "orders" else (EVER, "all")
        try:
            theirs = client.count(kind, f"created_at:>='{stamp(start)}' AND created_at:<'{stamp(end)}'")
        except ShopifyAuthError:
            raise
        except ShopifyError as exc:                                 # the data is stored; only the check is missing
            log_event("warn", f"Could not compare the number of {kind} with Shopify", detail={"error": str(exc)})
            theirs = None
        ours = store.count_stored(kind, start, end)
        message = "" if sees_everything else (
            "Shopify shows this app only the last 60 days of orders. Add the read_all_orders scope for older ones.")
        if theirs is not None and theirs != ours:
            message = (f"Shopify counts {theirs:,}, stored {ours:,}. The next full refresh evens out "
                       f"deleted records; run a full resync if a difference stays. {message}").strip()
        store.save_status(kind, "ok", message, mode=cursor["mode"], rows_read=rows_read,
                          period=period, shopify_count=theirs, stored_count=ours)


if __name__ == "__main__":
    ShopifyAnalyticsSync().main()
