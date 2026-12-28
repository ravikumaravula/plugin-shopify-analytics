"""Shopify records to rows: the money and the dates. No database."""

from __future__ import annotations

from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from shopify_analytics_records import SALES_COLUMNS, sales_figures


@pytest.mark.parametrize(("action", "line_type", "total", "tax", "discount", "expected"), [
    # 2 x 50.00 with 20.00 off and 6.40 tax
    ("ORDER", "PRODUCT", "86.40", "6.40", "20", dict(gross_sales=100, discounts=20, net_sales=80, taxes="6.40", total_sales="86.40")),
    ("RETURN", "PRODUCT", "-43.20", "-3.20", "0", dict(returns=40, net_sales=-40, taxes="-3.20", total_sales="-43.20")),
    ("UPDATE", "PRODUCT", "-10.80", "-0.80", "10", dict(discounts=10, net_sales=-10, taxes="-0.80", total_sales="-10.80")),
    ("RETURN", "ADJUSTMENT", "-10", "0", "0", dict(returns=10, net_sales=-10, total_sales=-10)),
    ("ORDER", "SHIPPING", "8.40", "0.40", "0", dict(shipping=8, taxes="0.40", total_sales="8.40")),
    ("ORDER", "DUTY", "12", "0", "0", dict(fees=12, total_sales=12)),
    ("ORDER", "GIFT_CARD", "50", "0", "0", {}),
    ("ORDER", "TIP", "5", "0", "0", {}),
])
def test_a_ledger_entry_becomes_report_figures(action, line_type, total, tax, discount, expected):
    got = sales_figures(action, line_type, Decimal(total), Decimal(tax), Decimal(discount))
    assert got == {name: Decimal(expected.get(name, 0)) for name in SALES_COLUMNS}
    assert got["net_sales"] == got["gross_sales"] - got["discounts"] - got["returns"]
    assert got["total_sales"] == got["net_sales"] + got["shipping"] + got["fees"] + got["taxes"]


def test_days_are_the_stores_days(shopify):
    from shopify_analytics_records import order_rows
    node = dict(shopify.store["orders"][0], processedAt="2026-03-01T03:30:00Z",
                lineItems={"nodes": []}, agreements={"edges": [
                    {"node": {"reason": reason, "happenedAt": "2026-03-02T04:59:00Z", "sales": {"nodes": [
                        shopify.store["orders"][0]["agreements"][0]["sales"][0]]}}} for reason in ("ORDER", "REFUND")]})
    order, _, sales = order_rows(node, ZoneInfo("America/New_York"))
    assert str(order["order_date"]) == "2026-02-28"
    assert [str(s["sale_date"]) for s in sales] == ["2026-02-28", "2026-03-01"]     # the refund on its own day
