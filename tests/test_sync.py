"""The sync against the demo store and a real Postgres: do the figures match
Shopify, does repeating it change anything, and what happens when things fail."""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

import httpx
import pytest
from conftest import CANCEL_AFTER, EVENTS, SETTINGS, rows, value

import shopify_analytics_client as client_mod
import shopify_analytics_store as store
import shopify_analytics_sync as sync_mod
from shopify_analytics_client import ShopifyAuthError, ShopifyError
from shopify_analytics_sync import ShopifyAnalyticsSync

pytestmark = pytest.mark.usefixtures("db")
TABLES = ("orders", "order_lines", "sales", "customers", "products", "variants")


@pytest.fixture(autouse=True)
def full_size_pages(request, shopify) -> None:
    """Shopify's point limits are tested in test_client.py; without them these
    tests take half as long. The first one below keeps them."""
    if "every_record" not in request.node.name:
        shopify.query_limit = shopify.bucket_size = shopify.points = 1_000_000


def sync() -> ShopifyAnalyticsSync:
    script = ShopifyAnalyticsSync()
    script.run()
    return script


def snapshot() -> dict[str, list[tuple]]:
    """Every synced row, without the time it was written."""
    return {t: rows(f"SELECT to_jsonb(t) - 'synced_at' FROM shopify_{t} t ORDER BY id") for t in TABLES}


def status(kind: str) -> dict:
    return store.read_status()[kind]


def amount(bag: dict) -> Decimal:
    return Decimal(bag["shopMoney"]["amount"])


def change(record: dict, **fields) -> None:
    """Edit a record as Shopify would: its updatedAt moves too."""
    record.update(fields, updatedAt=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))


# ── reconciliation ───────────────────────────────────────────────────────────

def test_every_record_and_amount_matches_the_store(shopify):
    sync()
    data = shopify.store
    sales = [s for o in data["orders"] for a in o["agreements"] for s in a["sales"]]
    assert value("SELECT count(*) FROM shopify_orders") == len(data["orders"])
    assert value("SELECT count(*) FROM shopify_order_lines") == sum(len(o["lineItems"]) for o in data["orders"])
    assert value("SELECT count(*) FROM shopify_sales") == len(sales)
    assert value("SELECT count(*) FROM shopify_customers") == len(data["customers"])
    assert value("SELECT count(*) FROM shopify_products") == len(data["products"])
    assert value("SELECT count(*) FROM shopify_variants") == sum(len(p["variants"]) for p in data["products"])
    assert value("SELECT sum(total) FROM shopify_orders") == sum(amount(o["totalPriceSet"]) for o in data["orders"])
    assert value("SELECT sum(total_amount) FROM shopify_sales") == sum(amount(s["totalAmount"]) for s in sales)
    assert value("SELECT count(*) FROM shopify_orders WHERE ledger_total <> current_total") == 0
    assert value("SELECT count(*) FROM shopify_orders WHERE NOT in_reports AND is_test") == 2
    for kind in ("orders", "customers", "products"):
        assert status(kind)["status"] == "ok" and status(kind)["shopify_count"] == status(kind)["stored_count"]


def test_figures_for_a_period_match_figures_taken_straight_from_the_store(shopify):
    """The acceptance check: an agreed period, worked out independently of the plugin's code."""
    sync()
    zone = sync_mod.ZoneInfo("America/New_York")
    end = dt.datetime.now(zone).date() - dt.timedelta(days=10)
    start = end - dt.timedelta(days=89)

    def day(moment: str) -> dt.date:
        return dt.datetime.fromisoformat(moment.replace("Z", "+00:00")).astimezone(zone).date()

    gross = discounts = returns = tax = Decimal(0)
    orders = 0
    for order in shopify.store["orders"]:
        if order["test"]:
            continue
        orders += start <= day(order["processedAt"]) <= end
        for group in order["agreements"]:
            if not start <= day(group["happenedAt"]) <= end:
                continue
            for sale in group["sales"]:
                before_tax = amount(sale["totalAmount"]) - amount(sale["totalTaxAmount"])
                if sale["lineType"] in ("PRODUCT", "ADJUSTMENT") and sale["actionType"] == "RETURN":
                    returns -= before_tax
                elif sale["lineType"] == "PRODUCT":
                    discounts += amount(sale["totalDiscountAmountBeforeTaxes"])
                    gross += before_tax + amount(sale["totalDiscountAmountBeforeTaxes"])
                tax += amount(sale["totalTaxAmount"])
    assert returns > 0 and discounts > 0 and orders > 50
    assert rows("""SELECT sum(s.gross_sales), sum(s.discounts), sum(s.returns), sum(s.net_sales), sum(s.taxes)
                   FROM shopify_sales s JOIN shopify_orders o ON o.id = s.order_id
                   WHERE o.in_reports AND s.sale_date BETWEEN %s AND %s""", (start, end)) == [
        (gross, discounts, returns, gross - discounts - returns, tax)]
    assert value("SELECT count(*) FROM shopify_orders WHERE in_reports AND order_date BETWEEN %s AND %s",
                 (start, end)) == orders


# ── repeating ────────────────────────────────────────────────────────────────

def test_repeated_syncs_change_nothing(shopify):
    sync()
    first = snapshot()
    sync()                                                          # incremental
    assert snapshot() == first
    with store.get_pg_conn() as conn:
        conn.cursor().execute("DELETE FROM shopify_sync_state WHERE key LIKE 'cursor:%'")
    sync()                                                          # full again
    assert snapshot() == first


def test_an_incremental_sync_reads_only_what_changed(shopify):
    sync()
    order = shopify.store["orders"][5]
    refund = {"__typename": "RefundAgreement", "happenedAt": order["updatedAt"], "reason": "REFUND", "sales": [
        {**order["agreements"][0]["sales"][0], "id": "gid://shopify/Sale/99", "actionType": "RETURN"}]}
    change(order, agreements=[*order["agreements"], refund], lineItems=order["lineItems"][:1])
    change(shopify.store["products"][0], title="Renamed")
    script = sync()
    assert script.logged["details"]["rows"]["orders"] < 20
    assert value("SELECT count(*) FROM shopify_sales WHERE id = 'gid://shopify/Sale/99'") == 1
    assert value("SELECT count(*) FROM shopify_order_lines WHERE order_id = %s",
                 (client_mod.numeric_id(order["id"]),)) == 1         # a removed line does not stay behind
    assert value("SELECT count(*) FROM shopify_products WHERE title = 'Renamed'") == 1


def test_a_full_refresh_notices_deleted_records(shopify):
    sync()
    gone = shopify.store["orders"].pop(100)
    shopify.store["customers"].pop(0)
    sync()
    assert value("SELECT count(*) FROM shopify_orders WHERE is_deleted") == 0        # incremental cannot see it
    state = store.get_state("cursor:orders")
    for kind in ("orders", "customers", "products"):
        old = store.get_state(f"cursor:{kind}")
        store.set_state(f"cursor:{kind}", {**old, "last_full": (
            dt.datetime.fromisoformat(state["last_full"]) - dt.timedelta(days=8)).isoformat()})
    sync()                                                          # due after full_refresh_days
    assert rows("SELECT name, in_reports FROM shopify_orders WHERE is_deleted") == [(gone["name"], False)]
    assert value("SELECT count(*) FROM shopify_customers WHERE is_deleted") == 1


# ── interruptions ────────────────────────────────────────────────────────────

def test_a_cancelled_first_sync_is_continued_not_restarted(shopify):
    CANCEL_AFTER.append(9)
    script = sync()
    assert script.logged["details"]["cancelled"] is True
    held = value("SELECT count(*) FROM shopify_orders")
    assert 0 < held < len(shopify.store["orders"])
    CANCEL_AFTER.clear()
    script = sync()
    assert script.logged["details"]["rows"]["orders"] == len(shopify.store["orders"]) - held
    assert value("SELECT count(*) FROM shopify_orders WHERE NOT is_deleted") == len(shopify.store["orders"])


def test_a_failure_in_one_dataset_keeps_the_others_and_fails_the_run(shopify, monkeypatch):
    real = store.write_page

    def broken(kind, *args):
        if kind == "customers":
            raise ShopifyError("Shopify returned the same page of customers twice; stopped.")
        real(kind, *args)

    monkeypatch.setattr(store, "write_page", broken)
    with pytest.raises(ShopifyError, match="customers twice"):
        sync()
    assert status("customers")["status"] == "error"
    assert status("orders")["status"] == status("products")["status"] == "ok"
    assert value("SELECT count(*) FROM shopify_orders") == len(shopify.store["orders"])


def test_a_page_is_stored_completely_or_not_at_all(shopify):
    shopify.store["customers"][120]["amountSpent"]["amount"] = "not a number"
    with pytest.raises(Exception, match="ConversionSyntax"):
        sync()
    assert value("SELECT count(*) FROM shopify_customers") == 0


def test_a_mass_update_falls_back_to_a_full_read(shopify, monkeypatch):
    sync()
    monkeypatch.setattr(client_mod, "WINDOW", 100)
    for customer in shopify.store["customers"]:
        change(customer, state="ENABLED")
    now = shopify.store["customers"][0]["updatedAt"]
    for customer in shopify.store["customers"]:
        customer["updatedAt"] = now
    monkeypatch.setitem(client_mod.q.DATASETS, "customers",
                        client_mod.q.Dataset("read_customers", client_mod.q.CUSTOMERS, client_mod.q.COUNT_CUSTOMERS,
                                             client_mod.q.PROBE_CUSTOMERS, 50))
    sync()
    assert value("SELECT count(*) FROM shopify_customers WHERE account_state <> 'ENABLED'") == 0


# ── access ───────────────────────────────────────────────────────────────────

def test_without_read_all_orders_only_60_days_are_read_and_older_ones_are_not_called_deleted(shopify):
    sync()
    everything = value("SELECT count(*) FROM shopify_orders")
    shopify.scopes.remove("read_all_orders")
    script = sync()                                                 # access changed, so a full read
    assert 0 < script.logged["details"]["rows"]["orders"] < everything
    assert value("SELECT count(*) FROM shopify_orders WHERE is_deleted") == 0
    assert "read_all_orders" in status("orders")["message"]
    shopify.scopes.append("read_all_orders")
    assert sync().logged["details"]["rows"]["orders"] == everything


def test_a_missing_scope_is_skipped_and_reported(shopify):
    shopify.scopes.remove("read_customers")
    script = sync()
    assert "read_customers" in script.logged["details"]["skipped"]["customers"]
    assert status("customers")["status"] == "no access"
    assert any(level == "warn" and "customers skipped" in message for level, message, _ in EVENTS)
    assert value("SELECT count(*) FROM shopify_orders WHERE customer_id IS NOT NULL") == 0
    shopify.scopes.append("read_customers")
    sync()                                                          # the links are filled in for old orders too
    assert value("SELECT count(*) FROM shopify_orders WHERE customer_id IS NOT NULL") > 300


def test_a_run_that_may_read_nothing_fails(shopify):
    shopify.scopes.clear()
    with pytest.raises(ShopifyError, match="read_products scope.*read_customers scope.*read_orders scope"):
        sync()


def test_orders_without_customer_data_approval_are_reported(shopify):
    shopify.not_approved.add("Order")
    sync()
    assert "Protected customer data" in status("orders")["message"]


def test_a_second_store_is_refused(shopify):
    sync()
    before = snapshot()
    shopify.store["shop"]["id"] = "gid://shopify/Shop/7"
    with pytest.raises(ShopifyAuthError, match="already holds data"):
        sync()
    assert snapshot() == before


# ── settings ─────────────────────────────────────────────────────────────────

def test_a_dataset_that_is_off_is_not_requested(shopify):
    SETTINGS.update(sync_customers="no")
    sync()
    assert not [name for name, _ in shopify.requests if "Customers" in name]
    assert status("customers")["status"] == "off"


def test_all_datasets_off_is_an_error(shopify):
    SETTINGS.update(sync_customers="no", sync_orders="no", sync_products="no")
    with pytest.raises(ShopifyError, match="switched off"):
        sync()


@pytest.mark.parametrize(("setting", "development", "counted"), [
    ("auto", False, 0), ("auto", True, 2), ("yes", False, 2), ("no", True, 0)])
def test_test_orders_count_only_when_they_should(shopify, setting, development, counted):
    SETTINGS.update(include_test_orders=setting, sync_customers="no", sync_products="no")
    shopify.store["orders"] = [o for o in shopify.store["orders"] if o["test"]]
    shopify.store["shop"]["plan"]["partnerDevelopment"] = development
    sync()
    assert value("SELECT count(*) FROM shopify_orders WHERE in_reports") == counted


@pytest.mark.parametrize(("given", "days"), [(None, 7), ("0", 0), (3, 3), ("999", 90), ("x", 7), (-1, 0)])
def test_full_refresh_days_is_read_safely(given, days):
    SETTINGS.update(full_refresh_days=given)
    assert store.load_config().full_refresh_days == days


def test_missing_credentials_are_named():
    SETTINGS.pop("client_id")
    with pytest.raises(ShopifyAuthError, match="client ID is missing"):
        store.load_config()
    SETTINGS.pop("shop_domain")
    with pytest.raises(ShopifyAuthError, match="store domain"):
        store.load_config()


def test_nothing_secret_or_personal_is_stored_or_logged(shopify):
    SETTINGS.update(sync_products="no")
    shopify.replies = [httpx.Response(503)]
    sync()
    text = json.dumps([rows("SELECT value FROM shopify_sync_state"), EVENTS], default=str)
    assert "demo-client-secret" not in text and "demo-token" not in text
    columns = {c for (c,) in rows("SELECT column_name FROM information_schema.columns WHERE table_name LIKE 'shopify_%'")}
    assert not columns & {"email", "phone", "first_name", "last_name", "address", "ip"}


def test_a_clock_that_steps_back_during_a_full_read_deletes_nothing(shopify, monkeypatch):
    """Servers correct their clocks. Time must not decide what counts as deleted."""
    sync()
    with store.get_pg_conn() as conn:
        conn.cursor().execute("DELETE FROM shopify_sync_state WHERE key LIKE 'cursor:%'")
    moments = iter(range(10_000))
    start = dt.datetime.now(dt.timezone.utc)
    monkeypatch.setattr(sync_mod, "utc_now", lambda: start - dt.timedelta(seconds=next(moments)))
    sync()
    for table in ("orders", "customers", "products"):
        assert value(f"SELECT count(*) FROM shopify_{table} WHERE is_deleted") == 0


def test_a_count_that_differs_from_shopifys_is_pointed_out(shopify):
    shopify.count_offset = 3
    sync()
    total = len(shopify.store["customers"])
    assert status("customers")["status"] == "ok"
    assert f"Shopify counts {total + 3}, stored {total}" in status("customers")["message"]
