"""
demo/build_store.py: write demo/store.json, the made-up store used for testing.

Every record has the shape of the Shopify object it stands for (field names,
global ids, enum values, decimal strings), so the fake Shopify can answer the
plugin's queries from it. The amounts of an order are derived from its sales
ledger, as in Shopify, so the figures reconcile. Nothing in it is real.

    python demo/build_store.py
"""

from __future__ import annotations

import datetime as dt
import json
import random
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent / "store.json"
END = dt.datetime(2026, 12, 28, 12, tzinfo=dt.timezone.utc)     # the fake moves all dates so that this is today
DAYS, ORDERS, CUSTOMERS = 270, 420, 190
CENT, TAX_RATE = Decimal("0.01"), Decimal("0.08")

CATALOGUE = [      # title, type, price, variants
    ("Trail Runner Shoes", "Shoes", 128, ["7", "8", "9", "10", "11"]), ("City Sneakers", "Shoes", 94, ["7", "8", "9", "10"]),
    ("Merino Hiking Socks", "Accessories", 18, ["S", "M", "L"]), ("Everyday Tee", "Tops", 32, ["S", "M", "L", "XL"]),
    ("Linen Shirt", "Tops", 68, ["S", "M", "L", "XL"]), ("Fleece Pullover", "Tops", 88, ["S", "M", "L", "XL"]),
    ("Rain Shell Jacket", "Outerwear", 189, ["S", "M", "L", "XL"]), ("Down Vest", "Outerwear", 145, ["S", "M", "L"]),
    ("Canvas Tote", "Bags", 38, []), ("Commuter Backpack", "Bags", 115, ["Black", "Olive"]), ("Weekender Duffel", "Bags", 162, []),
    ("Wool Beanie", "Accessories", 26, ["Grey", "Navy"]), ("Leather Belt", "Accessories", 45, ["S", "M", "L"]),
    ("Insulated Bottle", "Accessories", 34, ["500 ml", "750 ml"]), ("Chino Shorts", "Bottoms", 56, ["30", "32", "34", "36"]),
    ("Stretch Jeans", "Bottoms", 98, ["30", "32", "34", "36"]), ("Travel Pants", "Bottoms", 104, ["30", "32", "34", "36"]),
    ("Sun Hat", "Accessories", 36, []),
]
CHANNELS = [("web", "Online Store", 78), ("pos", "Point of Sale", 14), ("shopify_draft_order", "Draft Orders", 8)]
COUNTRIES = [("US", 62), ("CA", 14), ("GB", 9), ("DE", 6), ("AU", 5), ("FR", 4)]

rng = random.Random(20261228)


def pick(weighted):
    return rng.choices(weighted, [w[-1] for w in weighted])[0]


def cents(value) -> Decimal:
    return Decimal(value).quantize(CENT, ROUND_HALF_UP)


def money(value) -> dict:
    return {"shopMoney": {"amount": str(cents(value))}}


def iso(moment: dt.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def gid(kind: str, number: int) -> str:
    return f"gid://shopify/{kind}/{number}"


class Ids:
    """Shopify's ids are long, unique and grow with time."""

    def __init__(self) -> None:
        self.last = 7_400_000_000_000

    def __call__(self) -> int:
        self.last += rng.randint(3, 900)
        return self.last


new_id = Ids()


def build_products() -> list[dict]:
    products = []
    for number, (title, kind, price, options) in enumerate([*CATALOGUE, ("Gift Card", "Gift Cards", 50, [])]):
        created = END - dt.timedelta(days=DAYS + 200 - number * 4)
        changed = END - dt.timedelta(days=rng.randint(1, 60), hours=rng.randint(0, 20))
        stock = [rng.choice([0, 2, 5, 9, 14, 25, 60]) for _ in options or [""]]
        if title in ("Wool Beanie", "Sun Hat"):
            stock = [0 for _ in stock]
        products.append({
            "id": gid("Product", new_id()), "title": title, "handle": title.lower().replace(" ", "-"),
            "vendor": rng.choice(["Northfield", "Harbor & Pine"]), "productType": kind,
            "status": "DRAFT" if title == "Leather Belt" else "ACTIVE", "totalInventory": sum(stock),
            "createdAt": iso(created), "updatedAt": iso(changed), "publishedAt": iso(created + dt.timedelta(hours=3)),
            "variants": [{
                "id": gid("ProductVariant", new_id()), "title": option or "Default Title",
                "sku": f"{title[:3].upper()}-{number:02d}-{i + 1}", "price": str(cents(price)), "inventoryQuantity": left,
            } for i, (option, left) in enumerate(zip(options or [""], stock, strict=True))],
        })
    return products


def build_customers() -> list[dict]:
    joined = sorted(END - dt.timedelta(minutes=int(rng.random() ** 1.2 * DAYS * 1440) + 200) for _ in range(CUSTOMERS))
    return [{
        "id": gid("Customer", new_id()), "createdAt": iso(at), "updatedAt": iso(at),
        "state": rng.choices(["DISABLED", "ENABLED", "INVITED"], [70, 26, 4])[0], "numberOfOrders": "0",
        "amountSpent": {"amount": "0.00", "currencyCode": "USD"},
        "defaultAddress": None if rng.random() < 0.05 else {"countryCodeV2": pick(COUNTRIES)[0]},
    } for at in joined]


def sale(kind: str, action: str, line_type: str, total, tax=0, discount=0, quantity=None, line=None) -> dict:
    return {"__typename": kind, "id": gid("Sale", new_id()), "actionType": action, "lineType": line_type,
            "quantity": quantity, "totalAmount": money(total), "totalTaxAmount": money(tax),
            "totalDiscountAmountBeforeTaxes": money(discount), **({"lineItem": {"id": line}} if line else {})}


def agreement(reason: str, at: dt.datetime, sales: list[dict]) -> dict:
    kind = {"ORDER": "OrderAgreement", "REFUND": "RefundAgreement", "ORDER_EDIT": "OrderEditAgreement"}[reason]
    return {"__typename": kind, "happenedAt": iso(at), "reason": reason, "sales": sales}


def amount(entry: dict, field: str = "totalAmount") -> Decimal:
    return Decimal(entry[field]["shopMoney"]["amount"])


def build_order(number: int, at: dt.datetime, customer: dict | None, products: list[dict]) -> dict:
    source, channel, _ = pick(CHANNELS)
    pool = [p for p in products if p["status"] == "ACTIVE" and p["title"] != "Gift Card"]
    many = 34 if number == 1200 else rng.choices([1, 2, 3, 4], [52, 28, 14, 6])[0]      # one order spans several pages
    rate = rng.choices([Decimal(0), Decimal("0.10"), Decimal("0.20")], [70, 20, 10])[0]
    lines, entries = [], []

    def add_line(product: dict, quantity: int, gift: bool = False) -> None:
        variant = rng.choice(product["variants"])
        price = Decimal(variant["price"])
        line_id = gid("LineItem", new_id())
        full = price * quantity
        discount = Decimal(0) if gift else cents(full * rate)
        tax = Decimal(0) if gift else cents((full - discount) * TAX_RATE)
        lines.append({
            "id": line_id, "title": product["title"],
            "variantTitle": None if variant["title"] == "Default Title" else variant["title"], "sku": variant["sku"],
            "vendor": product["vendor"], "quantity": quantity, "currentQuantity": quantity, "isGiftCard": gift,
            "originalUnitPriceSet": money(price),
            "product": {"id": product["id"]}, "variant": {"id": variant["id"]}})
        entries.append(sale("GiftCardSale" if gift else "ProductSale", "ORDER", "GIFT_CARD" if gift else "PRODUCT",
                            full - discount + tax, tax, discount, quantity, line_id))

    for _ in range(many):
        # Cheaper products sell more, and a few sell far more than the rest.
        add_line(rng.choices(pool, [300 / float(p["variants"][0]["price"]) + (6 if i < 4 else 0)
                                    for i, p in enumerate(pool)])[0], rng.choices([1, 2, 3], [80, 15, 5])[0])
    if rng.random() < 0.03:
        add_line(products[-1], 1, gift=True)
    if source == "web":
        fee = Decimal("0.00") if sum(amount(e) for e in entries) > 150 else Decimal("7.95")
        entries.append(sale("ShippingLineSale", "ORDER", "SHIPPING", fee, 0))
    if source == "pos" and rng.random() < 0.15:
        entries.append(sale("TipSale", "ORDER", "TIP", 5, 0, 0, None, lines[0]["id"]))

    agreements, updated = [agreement("ORDER", at, entries)], at + dt.timedelta(days=rng.randint(0, 3), minutes=9)
    placed = sum(amount(e) for e in entries)
    refunded, cancelled = Decimal(0), None

    def give_back(line: dict, original: dict, quantity: int) -> dict:
        share = Decimal(quantity) / line["quantity"]
        line["currentQuantity"] -= quantity
        return sale("ProductSale", "RETURN", "PRODUCT", -cents(amount(original) * share),
                    -cents(amount(original, "totalTaxAmount") * share), 0, -quantity, line["id"])

    fate = rng.random()
    products_sold = [(li, e) for li, e in zip(lines, entries, strict=False) if e["lineType"] == "PRODUCT"]
    if fate < 0.09 and at < END - dt.timedelta(days=6):                                 # some items come back
        when = at + dt.timedelta(days=rng.randint(2, 6), hours=rng.randint(0, 9))
        line, original = rng.choice(products_sold)
        back = [give_back(line, original, rng.randint(1, line["quantity"]))]
        agreements.append(agreement("REFUND", when, back))
        refunded, updated = -sum(amount(e) for e in back), when
    elif fate < 0.12:                                                                   # canceled and refunded in full
        cancelled = updated = at + dt.timedelta(hours=rng.randint(1, 5))
        back = [give_back(line, original, line["quantity"]) for line, original in products_sold]
        back += [sale("ShippingLineSale", "RETURN", "SHIPPING", -amount(e)) for e in entries if e["lineType"] == "SHIPPING"]
        agreements.append(agreement("REFUND", cancelled, back))
        refunded = -sum(amount(e) for e in back)
    elif fate < 0.13:                                                                   # a goodwill refund
        updated = at + dt.timedelta(days=1)
        agreements.append(agreement("REFUND", updated, [sale("AdjustmentSale", "RETURN", "ADJUSTMENT", -10)]))
        refunded = Decimal(10)
    updated = min(updated, END - dt.timedelta(minutes=5))

    def total(line_types, field="totalAmount") -> Decimal:
        return sum((amount(e, field) for e in entries if e["lineType"] in line_types), Decimal(0))

    everything = {e["lineType"] for e in entries}
    current = placed - refunded
    recent = at > END - dt.timedelta(days=2)
    country = pick(COUNTRIES)[0] if not customer or not customer["defaultAddress"] else customer["defaultAddress"]["countryCodeV2"]
    return {
        "id": gid("Order", new_id()), "name": f"#{number}", "createdAt": iso(at), "processedAt": iso(at),
        "updatedAt": iso(updated), "cancelledAt": iso(cancelled) if cancelled else None, "test": number in (1007, 1410),
        "sourceName": source, "attribution": {"displayName": channel}, "currencyCode": "USD",
        "presentmentCurrencyCode": {"CA": "CAD", "GB": "GBP"}.get(country, "USD"), "taxesIncluded": False,
        "displayFinancialStatus": "REFUNDED" if cancelled else "PARTIALLY_REFUNDED" if refunded
        else "PENDING" if source == "shopify_draft_order" and recent else "PAID",
        "displayFulfillmentStatus": "UNFULFILLED" if cancelled or recent else "FULFILLED",
        "customer": {"id": customer["id"]} if customer else None,
        "shippingAddress": None if source == "pos" else {"countryCodeV2": country},
        "subtotalPriceSet": money(total({"PRODUCT", "GIFT_CARD"}) - total({"PRODUCT"}, "totalTaxAmount")),
        "totalDiscountsSet": money(total(everything, "totalDiscountAmountBeforeTaxes")),
        "totalShippingPriceSet": money(total({"SHIPPING"})), "totalTaxSet": money(total(everything, "totalTaxAmount")),
        "totalPriceSet": money(placed), "totalRefundedSet": money(refunded), "currentTotalPriceSet": money(current),
        "lineItems": lines, "agreements": agreements,
    }


def build() -> dict:
    products, customers = build_products(), build_customers()
    # A growing store: more orders per day towards the end.
    moments = sorted(END - dt.timedelta(minutes=int((1 - rng.random() ** 0.62) * DAYS * 1440) + 30) for _ in range(ORDERS))
    orders, bought = [], defaultdict(list)
    waiting = sorted(customers, key=lambda c: c["createdAt"], reverse=True)
    loyal: list[dict] = []
    for number, at in enumerate(moments, start=1001):
        customer = None
        if waiting and waiting[-1]["createdAt"] <= iso(at):
            customer = waiting.pop()
            if rng.random() < 0.45:
                loyal.append(customer)
        elif loyal and rng.random() < 0.93:
            customer = rng.choice(loyal[-60:])
        order = build_order(number, at, customer, products)
        orders.append(order)
        if customer:
            bought[customer["id"]].append(order)
    for customer in customers:
        mine = bought[customer["id"]]
        if mine:
            customer["numberOfOrders"] = str(len(mine))
            customer["amountSpent"]["amount"] = str(sum(Decimal(o["currentTotalPriceSet"]["shopMoney"]["amount"]) for o in mine))
            customer["updatedAt"] = max(o["updatedAt"] for o in mine)
    return {
        "today": iso(END),
        "shop": {"id": gid("Shop", 6_100_000_001), "name": "Northfield Demo", "myshopifyDomain": "nousviz-demo.myshopify.com",
                 "currencyCode": "USD", "ianaTimezone": "America/New_York",
                 "plan": {"partnerDevelopment": False, "publicDisplayName": "Basic"}},
        "products": products, "customers": customers, "orders": orders,
    }


def main() -> None:
    store = build()
    lists = [f'"{kind}": [\n' + ",\n".join(json.dumps(r, separators=(",", ":")) for r in store[kind]) + "\n]"
             for kind in ("products", "customers", "orders")]               # one record per line, for readable diffs
    head = [f'"{key}": {json.dumps(store[key])}' for key in ("today", "shop")]
    OUTPUT.write_text("{\n" + ",\n".join(head + lists) + "\n}\n", encoding="utf-8")
    print(f"wrote {OUTPUT.name}: {len(store['orders'])} orders, {len(store['customers'])} customers, "
          f"{len(store['products'])} products")


if __name__ == "__main__":
    main()
