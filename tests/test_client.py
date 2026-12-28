"""The client: signing in, waiting, page sizes, paging and error messages. No database."""

from __future__ import annotations

import json

import httpx
import pytest
from fake_shopify import CLIENT_ID, CLIENT_SECRET, FakeShopify

import shopify_analytics_client as client_mod
from shopify_analytics_client import (
    FULL, INCREMENTAL, ShopifyAccessError, ShopifyAuthError, ShopifyClient, ShopifyError, ShopifyWindowError,
    normalise_shop)

LINKS = {"withCustomers": True, "withProducts": True}


def connect(fake: FakeShopify, **credentials: str) -> ShopifyClient:
    credentials = credentials or {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}
    return ShopifyClient("nousviz-demo", **credentials, transport=fake, sleep=fake.sleep, clock=fake.clock)


def read(client: ShopifyClient, kind: str, mode: str = FULL, position: str | None = None) -> list[dict]:
    variables = LINKS if kind == "orders" else {}
    return [node for nodes, _ in client.pages(kind, mode, position, variables) for node in nodes]


# ── store address and signing in ─────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "my-store", "my-store.myshopify.com", " HTTPS://My-Store.myshopify.com/admin ", "admin.shopify.com/store/my-store/orders",
    "https://admin.shopify.com/store/my-store"])
def test_store_address_is_understood_in_every_common_form(text):
    assert normalise_shop(text) == "my-store.myshopify.com"


@pytest.mark.parametrize("text", [
    "www.example.com", "my-store.myshopify.com.evil.com", "evil.com/my-store.myshopify.com", "a@b", "", "my store",
    "evil.com#.myshopify.com", "evil.com?.myshopify.com"])
def test_credentials_can_only_go_to_a_myshopify_host(text):
    with pytest.raises(ShopifyAuthError, match="not a Shopify store domain"):
        normalise_shop(text)


def test_signs_in_with_client_credentials_once(shopify):
    client = connect(shopify)
    assert client.shop_info()["domain"] == "nousviz-demo.myshopify.com"
    client.probe("orders")
    assert shopify.sign_ins == 1


def test_a_permanent_token_is_used_as_it_is(shopify):
    shopify.permanent_token = "permanent"
    assert connect(shopify, access_token="permanent").shop_info()["currency"] == "USD"
    assert shopify.sign_ins == 0


@pytest.mark.parametrize(("code", "help_text"), [
    ("shop_not_permitted", "same Shopify organization"), ("app_not_installed", "not installed"),
    ("application_cannot_be_found", "no app has this client ID")])
def test_a_refused_sign_in_says_what_to_do(shopify, code, help_text):
    shopify.sign_in_error = code
    with pytest.raises(ShopifyAuthError, match=help_text):
        connect(shopify).shop_info()


def test_a_wrong_secret_is_reported_without_repeating_it(shopify):
    with pytest.raises(ShopifyAuthError, match="client secret is wrong") as caught:
        connect(shopify, client_id=CLIENT_ID, client_secret="hunter2").shop_info()
    assert "hunter2" not in str(caught.value)


def test_a_token_that_expires_during_a_run_is_renewed_once(shopify):
    client = connect(shopify)
    client.shop_info()
    shopify.tokens.clear()
    client.probe("orders")
    assert shopify.sign_ins == 2


def test_a_revoked_permanent_token_stops_the_run(shopify):
    with pytest.raises(ShopifyAuthError, match="revoked or mistyped"):
        connect(shopify, access_token="old").shop_info()


@pytest.mark.parametrize(("status", "help_text"), [(402, "frozen"), (404, "no store at this address"), (423, "locked")])
def test_store_level_refusals_are_explained(shopify, status, help_text):
    client = connect(shopify)
    client.shop_info()
    shopify.replies = [httpx.Response(status)]
    with pytest.raises(ShopifyAuthError, match=help_text):
        client.probe("orders")


# ── what the app may read ────────────────────────────────────────────────────

def test_a_missing_scope_is_an_access_error(shopify):
    shopify.scopes.remove("read_customers")
    with pytest.raises(ShopifyAccessError, match="read_customers"):
        connect(shopify).probe("customers")


def test_missing_customer_data_approval_says_where_to_ask(shopify):
    shopify.not_approved.add("Order")
    with pytest.raises(ShopifyAccessError, match="Protected customer data access"):
        connect(shopify).probe("orders")


def test_a_withheld_field_is_a_warning_and_the_rest_is_kept(shopify):
    shopify.withheld_fields.add("Customer.defaultAddress")
    client = connect(shopify)
    customers = read(client, "customers")
    assert len(customers) == len(shopify.store["customers"])
    assert all(c["defaultAddress"] is None for c in customers)
    assert len(client.warnings) == 1 and "defaultAddress" in next(iter(client.warnings))


# ── limits and failures ──────────────────────────────────────────────────────

def test_never_throttled_because_it_waits_for_points_first(shopify):
    client = connect(shopify)
    read(client, "orders")
    assert client.waits > 0 and shopify.throttled == 0


def test_a_throttled_query_is_sent_again(shopify):
    client = connect(shopify)
    shopify.points = 0                                      # another copy of the app used them up
    shopify.points_at = shopify.now
    assert client.shop_info()["currency"] == "USD"
    assert shopify.throttled > 0


def test_too_expensive_pages_get_smaller(shopify):
    client = connect(shopify)
    assert len(read(client, "orders")) == len(shopify.store["orders"])
    assert client.page_sizes["orders"] == 3                 # what fits at the highest price a page can have


def test_server_errors_make_pages_smaller_until_they_work(shopify):
    shopify.too_heavy_above = 40
    client = connect(shopify)
    assert len(read(client, "customers")) == len(shopify.store["customers"])
    assert client.page_sizes["customers"] == 31


def test_a_passing_problem_is_retried(shopify):
    client = connect(shopify)
    client.shop_info()
    shopify.replies = [httpx.Response(429, headers={"Retry-After": "7"}), httpx.ConnectError("reset"), httpx.Response(503)]
    before = shopify.now
    client.probe("orders")
    assert shopify.now - before >= 7


def test_a_lasting_outage_ends_with_a_clear_error(shopify):
    client = connect(shopify)
    client.shop_info()
    shopify.replies = [httpx.ConnectError("down")] * 50
    with pytest.raises(ShopifyError, match="Gave up on orders"):
        client.probe("orders")


def test_a_newer_api_version_in_the_reply_is_reported(shopify):
    client = connect(shopify)
    client.shop_info()
    shopify.replies = [httpx.Response(200, json={"data": {"orders": {"nodes": []}}},
                                      headers={"X-Shopify-API-Version": "2027-10"})]
    client.probe("orders")
    assert any("2027-10" in w for w in client.warnings)


@pytest.mark.parametrize("body", [b"<html>", json.dumps({"errors": "Not Found"}).encode(), b'{"errors": [{"message": "x"}]}'])
def test_unexpected_replies_are_errors_not_crashes(shopify, body):
    client = connect(shopify)
    client.shop_info()
    shopify.replies = [httpx.Response(200, content=body)]
    with pytest.raises(ShopifyError):
        client.probe("orders")


# ── paging ───────────────────────────────────────────────────────────────────

def test_a_long_order_and_a_long_ledger_are_read_completely(shopify):
    longest = max(shopify.store["orders"], key=lambda o: len(o["lineItems"]))
    longest["agreements"] += [
        {"__typename": "OrderEditAgreement", "happenedAt": longest["updatedAt"], "reason": "ORDER_EDIT",
         "sales": [{**longest["agreements"][0]["sales"][0], "id": f"gid://shopify/Sale/{n}{i}"} for i in range(n * 9)]}
        for n in range(1, 7)]
    got = next(o for o in read(connect(shopify), "orders") if o["id"] == longest["id"])
    assert [x["id"] for x in got["lineItems"]["nodes"]] == [x["id"] for x in longest["lineItems"]]
    assert [[s["id"] for s in e["node"]["sales"]["nodes"]] for e in got["agreements"]["edges"]] == [
        [s["id"] for s in a["sales"]] for a in longest["agreements"]]


def test_a_product_with_many_variants_is_read_completely(shopify):
    product = shopify.store["products"][0]
    product["variants"] = [{**product["variants"][0], "id": f"gid://shopify/ProductVariant/{i}"} for i in range(1, 321)]
    got = next(p for p in read(connect(shopify), "products") if p["id"] == product["id"])
    assert len({v["id"] for v in got["variants"]["nodes"]}) == 320


@pytest.mark.parametrize("mode", [FULL, INCREMENTAL])
def test_lists_longer_than_shopifys_limit_are_read_in_windows(shopify, monkeypatch, mode):
    monkeypatch.setattr(client_mod, "WINDOW", 40)
    shopify.list_limit = 50
    client = connect(shopify)
    client.page_sizes["customers"] = 20
    start = None if mode == FULL else "2000-01-01T00:00:00Z"
    ids = {c["id"] for c in read(client, "customers", mode, start)}
    assert ids == {c["id"] for c in shopify.store["customers"]}


def test_too_many_changes_at_one_instant_are_noticed(shopify, monkeypatch):
    monkeypatch.setattr(client_mod, "WINDOW", 40)
    for customer in shopify.store["customers"]:
        customer["updatedAt"] = "2026-01-01T00:00:00Z"
    client = connect(shopify)
    client.page_sizes["customers"] = 20
    with pytest.raises(ShopifyWindowError):
        read(client, "customers", INCREMENTAL, "2026-01-01T00:00:00Z")


def test_a_repeated_cursor_stops_instead_of_looping(shopify):
    client = connect(shopify)
    client.shop_info()
    page = {"data": {"customers": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "same"}}}}
    shopify.replies = [httpx.Response(200, json=page)] * 9
    with pytest.raises(ShopifyError, match="same page"):
        read(client, "customers")
