# API limits and permissions

Written for Shopify's GraphQL Admin API version **2026-10**, which Shopify serves until 16 October 2027. If Shopify
ever answers with another version, the sync logs a warning. To move to a newer version: change `API_VERSION` in
`src/shopify_analytics_queries.py`, run `python demo/update_schema.py` (it checks every query against Shopify's schema
and rejects deprecated fields), and run the tests.

## Signing in

| Credentials | How it works |
|---|---|
| Client ID and client secret | Exchanged for a token that lasts 24 hours, at every sync. Shopify calls this the client credentials grant. The app and the store must be in the same Shopify organization |
| Admin API access token | Used as it is. Only custom apps made in the Shopify admin have one, and new ones can no longer be made there |

If both are saved, the client ID and secret are used. Credentials are stored encrypted by NousViz, are never logged, and
are only ever sent to a `*.myshopify.com` address.

## Scopes

| Scope | For | Without it |
|---|---|---|
| `read_orders` | Orders, lines, sales | Orders are skipped |
| `read_all_orders` | Orders older than 60 days | Only the last 60 days are read. Older orders already stored are kept |
| `read_customers` | Customers, and the customer of an order | Customers are skipped, and orders have no customer |
| `read_products` | Products, variants, and the product of an order line | Products are skipped, and lines have a title but no product |

Orders and customers are also *protected customer data*: the app needs approval in the Dev Dashboard (Settings, Access
requests). When the scopes change, the next sync reads all orders again so that old rows match what the app may see.

## When something is wrong

| What happened | What you see |
|---|---|
| Wrong credentials, app not installed, app in another organization, store frozen or locked | The run fails at once and says which it is. Nothing is changed |
| A scope or approval is missing | That dataset shows **no access** on Data health with what to do; the others sync |
| No dataset may be read | The run fails |
| Shopify withholds single fields | They stay empty, and a warning is logged |
| A dataset fails half way | It shows **error**, the others sync, the run is marked failed, and the next run continues from the last stored page |

## Limits, and what the plugin does

| Shopify's limit | What the plugin does |
|---|---|
| Points: a bucket of 2,000 refilled with 100 a second on the Standard plan, more on higher plans | Reads the points left from every reply and waits until the next query is affordable |
| At most 1,000 points for one query | Asks for smaller pages when a page is refused. Nested lists are short; long orders are completed with extra queries |
| HTTP 429 and network errors | Retries up to 6 times, waiting as long as Shopify asks, or 2, 4, 8... seconds |
| Server errors and time-outs on heavy pages | Halves the page size and tries again |
| 25,000 records per list | Starts a new list after 20,000, from the last record seen |

Shopify does not publish what an orders page costs. At the highest reading of its rules, on a Standard plan, a page holds
3 orders and about 1,000 orders fit in one hour-long run; Shopify's own examples suggest it is usually far cheaper.
`rate_limit_waits` and `requests` in the job's details show what a run really needed. Shopify's bulk operations would
avoid these limits, but must be enabled per app and again after 31 idle days, so this version does not use them.

## How a sync works

- **Full read**: every record in id order. The first sync, every 7 days (a setting), after *Full resync*, and when scopes
  or the store's time zone change. Records it no longer finds are marked deleted and leave the figures.
- **Incremental read**: records updated since the last read began, less 15 minutes for changes that reach Shopify's search
  late.
- A page and its position are saved in one transaction. A cancelled, failed or timed-out run is continued by the next.
- An order's lines and ledger entries are replaced together, so edits leave nothing behind.
- After each read the stored count is compared with Shopify's: orders of the last 30 days, and all customers and
  products.

## What is stored

Orders, order lines, ledger entries, products, variants, and for customers an id, dates, country, account state, number of
orders and amount spent. Names, emails, phones, street addresses, notes and IP addresses are never requested.
