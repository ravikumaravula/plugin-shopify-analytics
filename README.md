# Shopify Analytics for NousViz

Shopify sales analytics in [NousViz](https://github.com/nousviz/nousviz-app): a store's orders, sales ledger,
customers and products in Postgres, with sales, product and customer dashboards. Read-only. It uses Shopify's own
report definitions, so the figures can be checked against Shopify's reports, and it stores no customer names or emails.

![Sales dashboard, showing the made-up demo store](docs/screenshots/overview.png)

More screenshots: [Products](docs/screenshots/products.png), [Customers](docs/screenshots/customers.png),
[Data health](docs/screenshots/health.png), [Settings](docs/screenshots/settings.png).

> **How it was tested.** With a made-up demo store, not a live one: no Shopify store was available. The demo answers
> the plugin's real queries through a GraphQL engine running Shopify's own published schema (Admin API 2026-10), so
> replies have Shopify's shape. [What to check on the first live store](#on-the-first-live-store) lists what this
> cannot prove.

## Set up

**1. Make the app in Shopify.** Someone who manages the store does this in the
[Dev Dashboard](https://dev.shopify.com/dashboard):

1. Create an app **in the same Shopify organization as the store**. The sign-in this plugin uses requires that.
2. In its version, set the scopes `read_orders`, `read_all_orders`, `read_customers`, `read_products` and release it.
3. In the app's Settings, under Access requests, request **Protected customer data access**. Orders and customers
   are not readable without it. No access to names, emails, phones or addresses is needed.
4. Install the app on the store, and copy the **client ID** and **client secret** from its Settings.

An older custom app made in the Shopify admin works too: use its Admin API access token instead of steps 1 to 4.

**2. Install the plugin.** NousViz → Marketplace → Install from URL →
`https://github.com/ravikumaravula/plugin-shopify-analytics.git`, plugin ID `shopify-analytics`.

**3. Connect.** On the plugin's Settings tab fill in the store domain, client ID and client secret, and save. Click
**Test connection**: it names every dataset the app may not read and why. Then click **Run sync**. After that it
syncs every 6 hours.

| Setting | Default | |
|---|---|---|
| Sync orders and sales / customers / products | yes | A dataset that is off is not requested from Shopify |
| Count test orders | auto | Left out, as in Shopify's reports, except on a development store |
| Full refresh every (days) | 7 | Between full refreshes only changes are read. Only a full refresh notices deleted records |

## Pages

- **Sales**: net sales, orders, average order value and returns; sales per day, channel and country; a month table
  with the columns of Shopify's *Total sales over time* report.
- **Products**: best sellers with returns, products without sales, and what is about to run out.
- **Customers**: new and returning customers per week, and how many new ones order again within 30, 60 and 90 days.
- **Data health**: each dataset's last sync and message, Shopify's record count next to the stored count, and any order
  whose sales entries do not add up to its total.

## Checking the figures against Shopify

1. Data health: *In Shopify* and *Stored* are equal, and the last table is empty.
2. Compare a finished month on the Sales page with Shopify's *Total sales over time* for that month. For any other
   period:

```sql
SELECT sum(s.gross_sales) AS gross_sales, sum(s.discounts) AS discounts, sum(s.returns) AS returns,
       sum(s.net_sales) AS net_sales, sum(s.taxes) AS taxes, sum(s.total_sales) AS total_sales
FROM shopify_sales s JOIN shopify_orders o ON o.id = s.order_id
WHERE o.in_reports AND s.sale_date BETWEEN '2026-11-01' AND '2026-11-30';
```

Syncing again never duplicates anything: rows are keyed by Shopify's ids and replaced.

## Assumptions

- A sale counts on the order's day and a return on the day it was processed, in the store's time zone.
- Canceled and unpaid orders count, as in Shopify; test and deleted orders do not. Gift cards and tips are not sales.
- Amounts are in the store's own currency. Nothing is converted.
- One NousViz holds one store. Pointing the plugin at another store stops with a message instead of mixing them.

## Known limitations

- Without `read_all_orders`, Shopify shows an app only the last 60 days of orders.
- Records deleted in Shopify stay in the figures until the next full refresh.
- Customer names and emails, store visits, abandoned checkouts, product costs, discount code names and payouts are
  not synced.
- A large first sync can take several runs; each continues where the last one stopped.

Scopes, rate limits, error messages and sync details: [docs/api-limits-and-permissions.md](docs/api-limits-and-permissions.md).

## Try it without a Shopify store

Install the plugin, then from the nousviz-app folder:

```bash
.venv/bin/pip install graphql-core
.venv/bin/python plugins/installed/shopify-analytics/demo/load.py            # fill the dashboards
.venv/bin/python plugins/installed/shopify-analytics/demo/load.py --remove   # empty them again
```

This runs the real sync against [demo/fake_shopify.py](demo/fake_shopify.py) and the 420 orders, 190 customers and 19
products in [demo/store.json](demo/store.json). It contacts nothing outside your machine, and refuses to run on a
database that holds a real store. Remove the demo before connecting one.

## Tests

```bash
pip install -r requirements-dev.txt
SHOPIFY_TEST_DSN=postgresql://postgres@127.0.0.1:5432/empty_test_db pytest
```

The tests drop and recreate the `shopify_*` tables, so name an empty database. Without `SHOPIFY_TEST_DSN` the database
tests are skipped. They cover reconciliation against the demo store, repeated and interrupted syncs, deletions, rate
limits, paging, missing scopes and every dashboard query.

**Accounts, keys and paid services needed:** none for the demo and the tests. For live use, a Shopify store and the app
described above; the plugin itself uses no paid service.

## On the first live store

These follow Shopify's documentation but could not be seen on a real store:

- That returns arrive as negative amounts in the sales ledger. If not, the last table on Data health fills up.
- How many points an orders page really costs, and so how long a large first sync takes.
- That a full month agrees with Shopify's own report to the cent.

MIT licence.
