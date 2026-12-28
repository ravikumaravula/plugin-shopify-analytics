"""
src/shopify_analytics_client.py: the only place that talks to Shopify.

Signs in, sends read-only GraphQL queries, and turns every way Shopify can say
no into an exception whose message an operator can act on.

  sign-in    client ID and secret are exchanged for a 24-hour token (client
             credentials grant); or a permanent Admin API token is used as is.
  rate limit Shopify charges each query points from a bucket that refills. The
             client waits for the points a query needs instead of being refused.
  page size  a page Shopify finds too expensive is asked for again at half size.
  paging     follows cursors. Shopify stops a list at 25,000 records, so after
             WINDOW records the list is restarted from the last one seen.
"""

from __future__ import annotations

import re
import time
from typing import Any
from collections.abc import Callable, Iterator

import httpx

import shopify_analytics_queries as q

MAX_ATTEMPTS = 6
HEAVY_ATTEMPTS = 2         # server errors in a row before a smaller page is tried
MAX_WAIT = 60.0
MAX_QUERY_COST = 1000.0    # Shopify's limit for one query; assumed until a query's cost is known
WINDOW = 20_000            # restart a list well before Shopify's 25,000 limit

FULL, INCREMENTAL = "full", "incremental"


class ShopifyError(Exception):
    """A problem the operator can act on; the message is shown as it is."""


class ShopifyAuthError(ShopifyError):
    """The store or the credentials were refused. The run stops at once."""


class ShopifyAccessError(ShopifyError):
    """Signed in, but this app may not read this kind of record."""


class ShopifyTooHeavyError(ShopifyError):
    """Shopify could not finish the query; a smaller page may work."""


class ShopifyWindowError(ShopifyError):
    """Too many records changed at one instant to page through by time."""


# What Shopify's token endpoint answers, and what to do about it.
_SIGN_IN_HELP = {
    "shop_not_permitted": "the app and the store are not in the same Shopify organization, which the client ID and "
                          "secret sign-in needs. Create the app in the store's own organization, or use an Admin API "
                          "access token instead",
    "app_not_installed": "the app is not installed on this store. Install it from the Dev Dashboard",
    "application_cannot_be_found": "no app has this client ID. Copy it again from the app's Settings in the Dev Dashboard",
    "invalid_client": "the client ID or client secret is wrong. Copy both again from the app's Settings in the Dev Dashboard",
}
_STATUS_HELP = {
    402: "the store is frozen until its Shopify bill is paid",
    403: "Shopify has blocked access to this store",
    404: "there is no store at this address. Check the store domain",
    423: "the store is locked. Try again later or contact Shopify",
}


def normalise_shop(value: str) -> str:
    """`my-store.myshopify.com` from any form an operator may paste. Only
    myshopify.com hosts are accepted, so credentials can go nowhere else."""
    text = value.strip().lower()
    text = re.sub(r"^https?://", "", text)
    admin = re.match(r"admin\.shopify\.com/store/([a-z0-9-]+)", text)
    name = admin.group(1) if admin else text.split("/", 1)[0].removesuffix(".myshopify.com")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ShopifyAuthError(
            f"\"{value.strip()[:80]}\" is not a Shopify store domain. Use the one ending in .myshopify.com "
            "(Shopify admin, Settings, Domains), not the store's public web address.")
    return f"{name}.myshopify.com"


def numeric_id(gid: str) -> int:
    """7 from `gid://shopify/Order/7`."""
    return int(gid.rsplit("/", 1)[-1].split("?", 1)[0])


class ShopifyClient:
    def __init__(self, shop: str, *, client_id: str = "", client_secret: str = "", access_token: str = "",
                 transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.shop = normalise_shop(shop)
        self._grant = {"grant_type": "client_credentials", "client_id": client_id, "client_secret": client_secret}
        self._can_sign_in = bool(client_id and client_secret)
        if not self._can_sign_in and not access_token:
            raise ShopifyAuthError("No Shopify credentials saved. Add the app's client ID and client secret "
                                   "(or an Admin API access token) on the Settings tab.")
        self._token = "" if self._can_sign_in else access_token
        self._sleep, self._clock = sleep, clock
        self._http = httpx.Client(base_url=f"https://{self.shop}", timeout=60.0, transport=transport,
                                  follow_redirects=False,
                                  headers={"Accept": "application/json", "User-Agent": "nousviz-shopify-analytics"})
        self._bucket: tuple[float, float, float] | None = None      # points left, refill per second, when
        self._costs: dict[str, float] = {}                          # points each query asked for last time
        self.page_sizes = {kind: d.page_size for kind, d in q.DATASETS.items()}
        self.requests = 0
        self.waits = 0
        self.warnings: dict[str, None] = {}                         # ordered set of fields Shopify withheld

    def __enter__(self) -> ShopifyClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._http.close()

    # ── signing in ───────────────────────────────────────────────────────────

    def _sign_in(self) -> None:
        reply = self._send("/admin/oauth/access_token", what="the sign-in", data=self._grant)
        try:
            token = reply.json().get("access_token") if reply.status_code == 200 else None
        except (ValueError, AttributeError):
            token = None
        if not token:
            known = next((text for code, text in _SIGN_IN_HELP.items() if code in reply.text), None)
            raise ShopifyAuthError(f"Shopify refused the sign-in to {self.shop}: "
                                   f"{known or _STATUS_HELP.get(reply.status_code) or f'HTTP {reply.status_code}'}.")
        self._token = token

    # ── transport ────────────────────────────────────────────────────────────

    def _wait(self, seconds: float) -> None:
        self.waits += 1
        self._sleep(min(max(seconds, 0.5), MAX_WAIT))

    def _send(self, path: str, *, what: str, **body: Any) -> httpx.Response:
        """One request; network errors, 429 and 5xx are retried here."""
        problem, heavy = "", 0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self.requests += 1
            try:
                reply = self._http.post(path, headers={"X-Shopify-Access-Token": self._token} if "json" in body else {},
                                        **body)
            except httpx.TimeoutException:
                problem, heavy = "Shopify did not answer in time", heavy + 1
            except httpx.TransportError as exc:
                problem = f"the connection failed ({exc.__class__.__name__})"
            else:
                if reply.status_code == 429:
                    problem = "Shopify's rate limit (HTTP 429)"
                    try:
                        self._wait(float(reply.headers.get("Retry-After", "")))
                    except ValueError:
                        self._wait(2 ** attempt)
                    continue
                if reply.status_code < 500:
                    return reply
                problem, heavy = f"a Shopify server error (HTTP {reply.status_code})", heavy + 1
            if heavy >= HEAVY_ATTEMPTS:
                raise ShopifyTooHeavyError(f"Could not read {what}: {problem}.")
            self._wait(2 ** attempt)
        raise ShopifyError(f"Gave up on {what} after {MAX_ATTEMPTS} tries: {problem}.")

    def _wait_for_points(self, query: str) -> None:
        if self._bucket is None:
            return
        left, refill, when = self._bucket
        short = self._costs.get(query, MAX_QUERY_COST) - (left + (self._clock() - when) * refill)
        if short > 0 and refill > 0:
            self._wait(short / refill + 0.1)                        # just after the refill, not on it

    def _note_cost(self, query: str, body: dict[str, Any]) -> None:
        cost = (body.get("extensions") or {}).get("cost") or {}
        status = cost.get("throttleStatus") or {}
        if status:
            self._bucket = (float(status["currentlyAvailable"]), float(status["restoreRate"]), self._clock())
            self._costs[query] = float(cost.get("requestedQueryCost") or 0)

    def execute(self, query: str, variables: dict[str, Any] | None = None, *, what: str) -> dict[str, Any]:
        """The `data` of one query. A field Shopify withholds inside otherwise
        good data becomes a warning; anything else wrong raises."""
        signed_in_again = False
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if not self._token:
                self._sign_in()
            self._wait_for_points(query)
            reply = self._send(f"/admin/api/{q.API_VERSION}/graphql.json", what=what,
                               json={"query": query, "variables": variables or {}})
            if reply.status_code == 401:
                if self._can_sign_in and not signed_in_again:       # the 24-hour token ran out during the run
                    self._token, signed_in_again = "", True
                    continue
                raise ShopifyAuthError("Shopify rejected the access token (HTTP 401). It was revoked or mistyped, or "
                                       "the app was uninstalled. Save new credentials on the Settings tab.")
            if reply.status_code != 200:
                help_text = _STATUS_HELP.get(reply.status_code)
                if help_text:
                    raise ShopifyAuthError(f"Shopify answered HTTP {reply.status_code} for {self.shop}: {help_text}.")
                raise ShopifyError(f"Shopify answered HTTP {reply.status_code} for {what}.")
            try:
                body = reply.json()
            except ValueError:
                raise ShopifyError(f"Shopify's reply for {what} was not JSON.") from None
            self._note_cost(query, body)
            served = reply.headers.get("X-Shopify-API-Version")
            if served and served != q.API_VERSION:
                self.warnings[f"Shopify answered with API version {served} instead of {q.API_VERSION}: "
                              "the plugin needs an update."] = None
            errors = body.get("errors") or []
            if not errors:
                return body["data"]
            if self._error_codes(errors) == {"THROTTLED"}:
                self._wait(2 ** attempt if self._bucket is None else 1)
                continue
            return self._partial(body.get("data"), errors, what)
        raise ShopifyError(f"Gave up on {what}: Shopify kept answering that the rate limit is reached.")

    @staticmethod
    def _error_codes(errors: Any) -> set[str]:
        if not isinstance(errors, list):
            return {""}
        return {str((e.get("extensions") or {}).get("code") or "") for e in errors}

    def _partial(self, data: dict[str, Any] | None, errors: Any, what: str) -> dict[str, Any]:
        """Good data with some fields withheld, or the exception that fits."""
        codes = self._error_codes(errors)
        texts = [str(e.get("message", "")) for e in errors] if isinstance(errors, list) else [str(errors)]
        first = " ".join(texts[0].split())[:300]
        withheld = all("not approved" in t for t in texts) or codes == {"ACCESS_DENIED"}
        if withheld:
            if data and all(v is not None for v in data.values()):
                self.warnings.update(dict.fromkeys(" ".join(t.split())[:200] for t in texts))
                return data
            if "not approved" in first:
                raise ShopifyAccessError(
                    f"Shopify has not approved this app to read {what}. In the Dev Dashboard open the app, Settings, "
                    f"Access requests, and request Protected customer data access. Shopify said: {first}")
            raise ShopifyAccessError(f"This app may not read {what}. Shopify said: {first}")
        if codes & {"MAX_COST_EXCEEDED", "INTERNAL_SERVER_ERROR"}:
            raise ShopifyTooHeavyError(f"Could not read {what}. Shopify said: {first}")
        if "SHOP_INACTIVE" in codes:
            raise ShopifyAuthError(f"The store {self.shop} is not active.")
        raise ShopifyError(f"Shopify refused the query for {what}: {first}")

    # ── what the plugin reads ────────────────────────────────────────────────

    def shop_info(self) -> dict[str, Any]:
        """The store, and which scopes it granted this app."""
        data = self.execute(q.SHOP, what="the store's details")
        shop, plan = data["shop"], data["shop"]["plan"]
        return {
            "id": numeric_id(shop["id"]), "name": shop["name"], "domain": shop["myshopifyDomain"],
            "currency": shop["currencyCode"], "time_zone": shop["ianaTimezone"], "plan": plan["publicDisplayName"],
            "is_development": plan["partnerDevelopment"] or plan["publicDisplayName"] == "Development",
            "scopes": sorted(s["handle"] for s in data["currentAppInstallation"]["accessScopes"]),
        }

    def probe(self, kind: str) -> None:
        """Raise ShopifyAccessError when `kind` may not be read."""
        self.execute(q.DATASETS[kind].probe, what=kind)

    def count(self, kind: str, search: str) -> int | None:
        """How many records match, or None when Shopify gives only a minimum."""
        found = self.execute(q.DATASETS[kind].count, {"query": search}, what=f"the number of {kind}")["count"]
        return found["count"] if found and found["precision"] == "EXACT" else None

    def pages(self, kind: str, mode: str, position: str | None,
              variables: dict[str, Any]) -> Iterator[tuple[list[dict[str, Any]], str]]:
        """Pages of `kind`, each with the position to resume from after it.

        full         every record in id order, after id `position` if given
        incremental  records updated at or after time `position`, oldest first
        """
        sort_key = "ID" if mode == FULL else "UPDATED_AT"
        start, cursor, read = position, None, 0
        while True:
            search = None if start is None else f"id:>{start}" if mode == FULL else f"updated_at:>='{start}'"
            try:
                page = self.execute(q.DATASETS[kind].query, {
                    **variables, "first": self.page_sizes[kind], "after": cursor, "query": search, "sortKey": sort_key,
                }, what=kind)[kind]
            except ShopifyTooHeavyError:
                if self.page_sizes[kind] == 1:
                    raise
                self.page_sizes[kind] //= 2
                continue
            nodes = page["nodes"]
            for node in nodes:
                self._complete(kind, node, variables)
            if nodes:
                position = str(numeric_id(nodes[-1]["id"])) if mode == FULL else nodes[-1]["updatedAt"]
                yield nodes, position
            read += len(nodes)
            if not page["pageInfo"]["hasNextPage"]:
                return
            if page["pageInfo"]["endCursor"] in (None, cursor):
                raise ShopifyError(f"Shopify returned the same page of {kind} twice; stopped.")
            cursor = page["pageInfo"]["endCursor"]
            if read >= WINDOW:
                if position == start:
                    raise ShopifyWindowError(f"More than {WINDOW:,} {kind} were changed at the same moment.")
                start, cursor, read = position, None, 0

    def _complete(self, kind: str, node: dict[str, Any], variables: dict[str, Any]) -> None:
        """Fetch what did not fit in the page: an order's further lines and
        ledger entries, a product's further variants."""
        if kind == "products":
            self._extend(node["variants"], q.PRODUCT_VARIANTS, {"id": node["id"]}, "product", "variants")
        elif kind == "orders":
            self._extend(node["lineItems"], q.ORDER_LINES,
                         {"id": node["id"], "withProducts": variables["withProducts"]}, "order", "lineItems")
            self._complete_ledger(node)

    def _extend(self, connection: dict[str, Any], query: str, variables: dict[str, Any], root: str, field: str) -> None:
        while connection["pageInfo"]["hasNextPage"]:
            after = connection["pageInfo"]["endCursor"]
            owner = self.execute(query, {**variables, "after": after}, what=f"an {root}'s {field}")[root]
            if owner is None:                                       # deleted since the page was read
                return
            connection["nodes"] += owner[field]["nodes"]
            connection["pageInfo"] = owner[field]["pageInfo"]

    def _complete_ledger(self, order: dict[str, Any]) -> None:
        agreements = order["agreements"]

        def more(**variables: Any) -> dict[str, Any] | None:
            found = self.execute(q.ORDER_AGREEMENTS, {"id": order["id"], **variables}, what="an order's sales")["order"]
            return found and found["agreements"]

        while agreements["pageInfo"]["hasNextPage"]:
            extra = more(first=5, after=agreements["pageInfo"]["endCursor"])
            if extra is None:
                return
            agreements["edges"] += extra["edges"]
            agreements["pageInfo"] = extra["pageInfo"]
        before = None                                               # the cursor just before the agreement
        for edge in agreements["edges"]:
            sales = edge["node"]["sales"]
            while sales["pageInfo"]["hasNextPage"]:
                extra = more(first=1, after=before, salesAfter=sales["pageInfo"]["endCursor"])
                if not extra or not extra["edges"]:
                    return
                sales["nodes"] += extra["edges"][0]["node"]["sales"]["nodes"]
                sales["pageInfo"] = extra["edges"][0]["node"]["sales"]["pageInfo"]
            before = edge["cursor"]
