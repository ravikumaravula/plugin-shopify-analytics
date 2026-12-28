"""
src/shopify_analytics_queries.py: every GraphQL document the plugin sends.

Written for the Admin API version below and checked in the tests against
Shopify's own schema for it (demo/admin_schema.graphql). Read-only:
there is no mutation here. No customer name, email, phone or street address
is requested.

Shopify allows one query at most 1,000 points and does not publish exactly how
a nested list adds to that, so the nested lists are short: if every possible
record counted in full, three orders would still fit. Longer orders are
completed with the follow-up queries below.
"""

from __future__ import annotations

from dataclasses import dataclass

# Shopify supports each version for at least 12 months; this one until 2027-10-16.
# To move to a newer one: change it, run demo/update_schema.py, run the tests.
API_VERSION = "2026-10"

SHOP = """
query Shop {
  shop { id name myshopifyDomain currencyCode ianaTimezone plan { partnerDevelopment publicDisplayName } }
  currentAppInstallation { accessScopes { handle } }
}
"""

_LINE_FIELDS = """
fragment LineFields on LineItem {
  id title variantTitle sku vendor quantity currentQuantity isGiftCard
  originalUnitPriceSet { shopMoney { amount } }
  product @include(if: $withProducts) { id }
  variant @include(if: $withProducts) { id }
}
"""

# A sale is one entry of an order's ledger: Shopify adds entries when an order
# is placed, edited, returned or refunded, each with its own date.
_SALE_FIELDS = """
fragment SaleFields on Sale {
  id actionType lineType quantity
  totalAmount { shopMoney { amount } }
  totalTaxAmount { shopMoney { amount } }
  totalDiscountAmountBeforeTaxes { shopMoney { amount } }
  ... on ProductSale { lineItem { id } }
  ... on GiftCardSale { lineItem { id } }
  ... on TipSale { lineItem { id } }
}
"""

ORDERS = """
query Orders($first: Int!, $after: String, $query: String, $sortKey: OrderSortKeys!,
             $withCustomers: Boolean!, $withProducts: Boolean!) {
  orders(first: $first, after: $after, query: $query, sortKey: $sortKey) {
    nodes {
      id name createdAt processedAt updatedAt cancelledAt test sourceName
      displayFinancialStatus displayFulfillmentStatus currencyCode presentmentCurrencyCode taxesIncluded
      attribution { displayName }
      customer @include(if: $withCustomers) { id }
      shippingAddress { countryCodeV2 }
      subtotalPriceSet { shopMoney { amount } }
      totalDiscountsSet { shopMoney { amount } }
      totalShippingPriceSet { shopMoney { amount } }
      totalTaxSet { shopMoney { amount } }
      totalPriceSet { shopMoney { amount } }
      totalRefundedSet { shopMoney { amount } }
      currentTotalPriceSet { shopMoney { amount } }
      lineItems(first: 10) { nodes { ...LineFields } pageInfo { hasNextPage endCursor } }
      agreements(first: 3) {
        edges { cursor node { happenedAt reason sales(first: 10) { nodes { ...SaleFields } pageInfo { hasNextPage endCursor } } } }
        pageInfo { hasNextPage endCursor }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""" + _LINE_FIELDS + _SALE_FIELDS

# The rest of a long order: more lines, more ledger agreements, more entries of one agreement.
ORDER_LINES = """
query OrderLines($id: ID!, $after: String, $withProducts: Boolean!) {
  order(id: $id) {
    lineItems(first: 100, after: $after) { nodes { ...LineFields } pageInfo { hasNextPage endCursor } }
  }
}
""" + _LINE_FIELDS

ORDER_AGREEMENTS = """
query OrderAgreements($id: ID!, $after: String, $first: Int!, $salesAfter: String) {
  order(id: $id) {
    agreements(first: $first, after: $after) {
      edges {
        cursor
        node { happenedAt reason sales(first: 20, after: $salesAfter) { nodes { ...SaleFields } pageInfo { hasNextPage endCursor } } }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
""" + _SALE_FIELDS

CUSTOMERS = """
query Customers($first: Int!, $after: String, $query: String, $sortKey: CustomerSortKeys!) {
  customers(first: $first, after: $after, query: $query, sortKey: $sortKey) {
    nodes {
      id createdAt updatedAt state numberOfOrders
      amountSpent { amount currencyCode }
      defaultAddress { countryCodeV2 }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_VARIANT_FIELDS = """
fragment VariantFields on ProductVariant { id title sku price inventoryQuantity }
"""

PRODUCTS = """
query Products($first: Int!, $after: String, $query: String, $sortKey: ProductSortKeys!) {
  products(first: $first, after: $after, query: $query, sortKey: $sortKey) {
    nodes {
      id title handle vendor productType status totalInventory createdAt updatedAt publishedAt
      variants(first: 50) { nodes { ...VariantFields } pageInfo { hasNextPage endCursor } }
    }
    pageInfo { hasNextPage endCursor }
  }
}
""" + _VARIANT_FIELDS

PRODUCT_VARIANTS = """
query ProductVariants($id: ID!, $after: String) {
  product(id: $id) {
    variants(first: 100, after: $after) { nodes { ...VariantFields } pageInfo { hasNextPage endCursor } }
  }
}
""" + _VARIANT_FIELDS

# `limit: null` asks for an exact count; without it Shopify stops at 10,000.
COUNT_ORDERS = "query CountOrders($query: String) { count: ordersCount(query: $query, limit: null) { count precision } }"
COUNT_CUSTOMERS = "query CountCustomers($query: String) { count: customersCount(query: $query, limit: null) { count precision } }"
COUNT_PRODUCTS = "query CountProducts($query: String) { count: productsCount(query: $query, limit: null) { count precision } }"

PROBE_ORDERS = "query ProbeOrders { orders(first: 1) { nodes { id } } }"
PROBE_CUSTOMERS = "query ProbeCustomers { customers(first: 1) { nodes { id } } }"
PROBE_PRODUCTS = "query ProbeProducts { products(first: 1) { nodes { id } } }"


@dataclass(frozen=True)
class Dataset:
    scope: str          # the access scope it needs
    query: str          # one page of it
    count: str          # how many Shopify has
    probe: str          # the smallest request that shows whether it may be read
    page_size: int      # first try; halved when Shopify says a page is too expensive


# Products and customers come first so an order's links resolve in the same run.
DATASETS: dict[str, Dataset] = {
    "products": Dataset("read_products", PRODUCTS, COUNT_PRODUCTS, PROBE_PRODUCTS, 50),
    "customers": Dataset("read_customers", CUSTOMERS, COUNT_CUSTOMERS, PROBE_CUSTOMERS, 250),
    "orders": Dataset("read_orders", ORDERS, COUNT_ORDERS, PROBE_ORDERS, 25),
}

ALL_ORDERS_SCOPE = "read_all_orders"
