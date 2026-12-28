"""
src/shopify_analytics_records.py: Shopify records to table rows. No I/O.

Money is always the store's own currency (Shopify's `shopMoney`), as Decimal.
Dates are days in the store's time zone, like Shopify's own reports.

Sales figures follow Shopify's report definitions:
    net sales   = gross sales - discounts - returns
    total sales = net sales + shipping + fees + taxes
Gift card sales and tips are not sales; their ledger entries keep their amount
in total_amount but add nothing to the figures.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from shopify_analytics_client import numeric_id

Row = dict[str, Any]
ZERO = Decimal(0)
SALES_COLUMNS = ("gross_sales", "discounts", "returns", "net_sales", "shipping", "fees", "taxes", "total_sales")


def _money(bag: dict[str, Any] | None) -> Decimal | None:
    return None if bag is None else Decimal(bag["shopMoney"]["amount"])


def _link(node: dict[str, Any] | None) -> int | None:
    return numeric_id(node["id"]) if node else None


def _day(moment: str, zone: ZoneInfo) -> dt.date:
    return dt.datetime.fromisoformat(moment.replace("Z", "+00:00")).astimezone(zone).date()


def sales_figures(action: str, line_type: str, total: Decimal, tax: Decimal, discount: Decimal) -> dict[str, Decimal]:
    """One ledger entry split into report figures. `total` is after discount
    and tax, and negative for a return."""
    figures = dict.fromkeys(SALES_COLUMNS, ZERO)
    before_tax = total - tax
    if line_type == "PRODUCT" and action != "RETURN":
        figures.update(gross_sales=before_tax + discount, discounts=discount, net_sales=before_tax)
    elif line_type in ("PRODUCT", "ADJUSTMENT"):
        figures.update(returns=-before_tax, net_sales=before_tax)
    elif line_type == "SHIPPING":
        figures["shipping"] = before_tax
    elif line_type in ("DUTY", "FEE", "ADDITIONAL_FEE"):
        figures["fees"] = before_tax
    else:                                                           # GIFT_CARD, TIP, UNKNOWN
        return figures
    figures.update(taxes=tax, total_sales=total)
    return figures


def order_rows(node: dict[str, Any], zone: ZoneInfo) -> tuple[Row, list[Row], list[Row]]:
    """The order, its lines and its ledger entries."""
    order_id = numeric_id(node["id"])
    order_date = _day(node["processedAt"], zone)
    lines = [{
        "id": numeric_id(line["id"]), "order_id": order_id,
        "product_id": _link(line.get("product")), "variant_id": _link(line.get("variant")),
        "title": line["title"], "variant_title": line["variantTitle"], "sku": line["sku"] or None,
        "vendor": line["vendor"], "quantity": line["quantity"], "current_quantity": line["currentQuantity"],
        "unit_price": _money(line["originalUnitPriceSet"]), "line_total": _money(line["originalUnitPriceSet"]) * line["quantity"],
        "is_gift_card": line["isGiftCard"],
    } for line in node["lineItems"]["nodes"]]

    sales = []
    for edge in node["agreements"]["edges"]:
        happened_at = edge["node"]["happenedAt"]
        # Shopify reports the purchase on the order's date, and later changes on their own.
        sale_date = order_date if edge["node"]["reason"] == "ORDER" else _day(happened_at, zone)
        for sale in edge["node"]["sales"]["nodes"]:
            total, tax = _money(sale["totalAmount"]), _money(sale["totalTaxAmount"])
            sales.append({
                "id": sale["id"], "order_id": order_id, "line_id": _link(sale.get("lineItem")),
                "happened_at": happened_at, "sale_date": sale_date, "action": sale["actionType"],
                "line_type": sale["lineType"], "quantity": sale["quantity"], "total_amount": total,
                **sales_figures(sale["actionType"], sale["lineType"], total, tax,
                                _money(sale["totalDiscountAmountBeforeTaxes"])),
            })

    order = {
        "id": order_id, "name": node["name"], "customer_id": _link(node.get("customer")),
        "created_at": node["createdAt"], "processed_at": node["processedAt"],
        "order_date": order_date, "updated_at": node["updatedAt"],
        "cancelled_at": node["cancelledAt"], "financial_status": node["displayFinancialStatus"],
        "fulfillment_status": node["displayFulfillmentStatus"], "source": node["sourceName"],
        "channel": (node["attribution"] or {}).get("displayName"),
        "ship_country": (node["shippingAddress"] or {}).get("countryCodeV2"),
        "currency": node["currencyCode"], "customer_currency": node["presentmentCurrencyCode"],
        "taxes_included": node["taxesIncluded"], "subtotal": _money(node["subtotalPriceSet"]),
        "discounts": _money(node["totalDiscountsSet"]), "shipping": _money(node["totalShippingPriceSet"]),
        "tax": _money(node["totalTaxSet"]), "total": _money(node["totalPriceSet"]),
        "refunded": _money(node["totalRefundedSet"]), "current_total": _money(node["currentTotalPriceSet"]),
        "ledger_total": sum((s["total_amount"] for s in sales), ZERO), "is_test": node["test"],
    }
    return order, lines, sales


def customer_row(node: dict[str, Any]) -> Row:
    return {
        "id": numeric_id(node["id"]), "created_at": node["createdAt"], "updated_at": node["updatedAt"],
        "account_state": node["state"], "country": (node["defaultAddress"] or {}).get("countryCodeV2"),
        "order_count": int(node["numberOfOrders"]), "amount_spent": Decimal(node["amountSpent"]["amount"]),
        "currency": node["amountSpent"]["currencyCode"],
    }


def product_rows(node: dict[str, Any]) -> tuple[Row, list[Row]]:
    """The product and its variants."""
    product_id = numeric_id(node["id"])
    variants = [{
        "id": numeric_id(v["id"]), "product_id": product_id, "title": v["title"], "sku": v["sku"] or None,
        "price": Decimal(v["price"]), "inventory": v["inventoryQuantity"],
    } for v in node["variants"]["nodes"]]
    return {
        "id": product_id, "title": node["title"], "handle": node["handle"], "vendor": node["vendor"] or None,
        "product_type": node["productType"] or None, "status": node["status"], "inventory": node["totalInventory"],
        "variant_count": len(variants), "created_at": node["createdAt"], "updated_at": node["updatedAt"],
        "published_at": node["publishedAt"],
    }, variants
