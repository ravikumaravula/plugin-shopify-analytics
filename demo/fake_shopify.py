"""
demo/fake_shopify.py: a stand-in for Shopify's Admin API, for tests and demos.

It is an httpx transport, so the plugin's own client, paging, waiting and error
handling run unchanged and nothing leaves the machine. Queries are executed by
a real GraphQL engine against Shopify's own schema (admin_schema.graphql, see
update_schema.py), so a reply can only have the shape Shopify's would have, and
a query Shopify would reject is rejected here.

What it copies from Shopify's documentation: the client credentials sign-in,
scopes and protected customer data errors, the 60-day order window, the search
filters the plugin uses, cursors, the 250-per-page and 25,000-per-list limits,
and points with their bucket and refill. Points are charged at the highest
reading of Shopify's rules, because the exact price of a list is not published.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
from graphql import (
    DocumentNode, FragmentDefinitionNode, FragmentSpreadNode, GraphQLError, GraphQLResolveInfo, InlineFragmentNode,
    IntValueNode, OperationDefinitionNode, build_schema, execute_sync, get_named_type,
    parse, validate)

HERE = Path(__file__).resolve().parent
SCHEMA = build_schema((HERE / "admin_schema.graphql").read_text(encoding="utf-8"), assume_valid=True)
ALL_SCOPES = ["read_orders", "read_all_orders", "read_customers", "read_products"]
CLIENT_ID, CLIENT_SECRET = "demo-client-id", "demo-client-secret"
NEEDS = {"orders": "read_orders", "order": "read_orders", "customers": "read_customers", "products": "read_products",
         "product": "read_products"}
FILTER = re.compile(r"(id|created_at|updated_at):(>=|<=|>|<)'?([^'\s]+)'?")
FIELD = {"created_at": "createdAt", "updated_at": "updatedAt"}


def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def number(gid: str) -> int:
    return int(gid.rsplit("/", 1)[-1])


def load_store(today: dt.datetime | None = None) -> dict[str, Any]:
    """demo/store.json with every date moved by whole days, so it ends today."""
    text = (HERE / "store.json").read_text(encoding="utf-8")
    made = dt.datetime.fromisoformat(json.loads(text)["today"].replace("Z", "+00:00"))
    shift = dt.timedelta(days=((today or utc_now()) - made).days)

    def move(match: re.Match) -> str:
        moment = dt.datetime.strptime(match.group(0), "%Y-%m-%dT%H:%M:%SZ") + shift
        return moment.strftime("%Y-%m-%dT%H:%M:%SZ")

    return json.loads(re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", move, text))


class FakeShopify(httpx.BaseTransport):
    """`store` may be changed between requests; the public attributes switch
    problems on."""

    def __init__(self, store: dict[str, Any] | None = None, scopes: list[str] | None = None) -> None:
        self.store = store or load_store()
        self.scopes = list(ALL_SCOPES if scopes is None else scopes)
        self.not_approved: set[str] = set()         # objects whose protected data request was not granted
        self.withheld_fields: set[str] = set()      # fields answered with null and an error
        self.sign_in_error: str | None = None
        self.replies: list[httpx.Response | Exception] = []       # sent once each, before anything else
        self.too_heavy_above: int | None = None     # HTTP 502 for a page of more records than this
        self.list_limit = 25_000
        self.count_offset = 0                       # makes Shopify's count differ
        self.permanent_token: str | None = None
        self.tokens: set[str] = set()
        self.requests: list[tuple[str, dict[str, Any]]] = []      # operation name, variables
        self.sign_ins = self.throttled = 0
        self.now = 0.0                              # seconds; moved by `sleep`
        self.query_limit = 1000                     # points; these three are a Standard plan's
        self.bucket_size, self.refill = 2000.0, 100.0
        self.points, self.points_at = self.bucket_size, 0.0

    # Give these two to the client, so waiting takes no real time.
    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def clock(self) -> float:
        return self.now

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == self.store["shop"]["myshopifyDomain"], f"request to {request.url.host}"
        if self.replies:
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        if request.url.path == "/admin/oauth/access_token":
            return self._sign_in(parse_qs(request.content.decode()))
        version = re.fullmatch(r"/admin/api/(\d{4}-\d\d)/graphql\.json", request.url.path)
        assert version, request.url.path
        token = request.headers.get("X-Shopify-Access-Token")
        if not token or token not in self.tokens | {self.permanent_token}:
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token (unrecognized login or "
                                                       "wrong password)"})
        reply = self._graphql(json.loads(request.content))
        reply.headers["X-Shopify-API-Version"] = version.group(1)
        return reply

    def _sign_in(self, form: dict[str, list[str]]) -> httpx.Response:
        self.sign_ins += 1
        if self.sign_in_error:
            return httpx.Response(400, text=f"Oauth error {self.sign_in_error}: refused")
        if form != {"grant_type": ["client_credentials"], "client_id": [CLIENT_ID], "client_secret": [CLIENT_SECRET]}:
            return httpx.Response(400, json={"error": "invalid_client"})
        token = f"demo-token-{self.sign_ins}"
        self.tokens = {token}
        return httpx.Response(200, json={"access_token": token, "scope": ",".join(self.scopes), "expires_in": 86399})

    # ── GraphQL ──────────────────────────────────────────────────────────────

    def _graphql(self, body: dict[str, Any]) -> httpx.Response:
        query, variables = body["query"], body["variables"]
        document = checked(query)
        operation = next(d for d in document.definitions if isinstance(d, OperationDefinitionNode))
        self.requests.append((operation.name.value, variables))
        fragments = {d.name.value: d for d in document.definitions if isinstance(d, FragmentDefinitionNode)}
        cost = query_cost(operation, fragments, variables)
        if cost > self.query_limit:
            return self._error("MAX_COST_EXCEEDED", f"Query cost is {cost}, which exceeds the single query max cost "
                                                    f"limit ({self.query_limit}).")
        self.points = min(self.bucket_size, self.points + (self.now - self.points_at) * self.refill)
        self.points_at = self.now
        if self.points < cost:
            self.throttled += 1
            return self._error("THROTTLED", "Throttled", self._cost(cost, None))
        if self.too_heavy_above is not None and variables.get("first", 0) > self.too_heavy_above:
            return httpx.Response(502, text="Bad gateway")
        done = execute_sync(SCHEMA, document, {}, self, variables, field_resolver=self._resolve)
        actual = max(1, cost // 2)
        self.points -= actual
        reply: dict[str, Any] = {"data": done.data, "extensions": {"cost": self._cost(cost, actual)}}
        if done.errors:
            reply["errors"] = [e.formatted for e in done.errors]
        return httpx.Response(200, json=reply)

    def _cost(self, requested: int, actual: int | None) -> dict[str, Any]:
        return {"requestedQueryCost": requested, "actualQueryCost": actual,
                "throttleStatus": {"maximumAvailable": self.bucket_size, "currentlyAvailable": int(self.points),
                                   "restoreRate": self.refill}}

    @staticmethod
    def _error(code: str, message: str, cost: dict[str, Any] | None = None) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": message, "extensions": {"code": code}}],
                                         **({"extensions": {"cost": cost}} if cost else {})})

    def _resolve(self, parent: dict[str, Any], info: GraphQLResolveInfo, **args: Any) -> Any:
        field = info.field_name
        if info.parent_type is SCHEMA.query_type:
            return self._root(field, args)
        owner = info.parent_type.name
        if owner == "Order" and field == "customer" and "read_customers" not in self.scopes:
            raise access_denied("customer", "read_customers")
        if f"{owner}.{field}" in self.withheld_fields:
            raise GraphQLError(f"This app is not approved to use the {field} field. See "
                               "https://shopify.dev/docs/apps/launch/protected-customer-data for more details.")
        value = parent[field]
        if get_named_type(info.return_type).name.endswith("Connection"):
            return self._connection(value, args)
        return value

    def _root(self, field: str, args: dict[str, Any]) -> Any:
        if field == "shop":
            return self.store["shop"]
        if field == "currentAppInstallation":
            return {"accessScopes": [{"handle": s} for s in self.scopes]}
        kind = field.removesuffix("Count") if field.endswith("sCount") else field
        if NEEDS[kind] not in self.scopes:
            raise access_denied(field, NEEDS[kind])
        name = kind.rstrip("s").capitalize()
        if name in self.not_approved:
            raise GraphQLError(f"This app is not approved to access the {name} object. See "
                               "https://shopify.dev/docs/apps/launch/protected-customer-data for more details.")
        if "id" in args:
            return next((r for r in self._records(f"{kind}s") if r["id"] == args["id"]), None)
        found = search(self._records(kind), args.get("query"))
        if field.endswith("sCount"):
            return {"count": len(found) + self.count_offset, "precision": "EXACT"}
        by_id = args.get("sortKey", "ID") == "ID"
        found.sort(key=lambda r: number(r["id"]) if by_id else (r["updatedAt"], number(r["id"])))
        return self._connection(found[:self.list_limit], args)

    def _records(self, kind: str) -> list[dict[str, Any]]:
        records = self.store[kind]
        if kind == "orders" and "read_all_orders" not in self.scopes:
            oldest = (utc_now() - dt.timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
            records = [r for r in records if r["createdAt"] >= oldest]
        return list(records)

    @staticmethod
    def _connection(records: list[Any], args: dict[str, Any]) -> dict[str, Any]:
        first = args["first"]
        assert 1 <= first <= 250, f"first: {first}"
        start = int(args["after"].removeprefix("cursor-")) if args.get("after") else 0
        page = records[start:start + first]
        cursors = [f"cursor-{start + i + 1}" for i in range(len(page))]
        return {"nodes": page, "edges": [{"cursor": c, "node": n} for c, n in zip(cursors, page, strict=True)],
                "pageInfo": {"hasNextPage": start + first < len(records), "endCursor": cursors[-1] if cursors else None}}


@lru_cache
def checked(query: str) -> DocumentNode:
    """The parsed query; one Shopify's schema does not allow fails here."""
    document = parse(query)
    problems = validate(SCHEMA, document)
    assert not problems, problems
    return document


def access_denied(field: str, scope: str) -> GraphQLError:
    return GraphQLError(f"Access denied for {field} field. Required access: `{scope}` access scope.",
                        extensions={"code": "ACCESS_DENIED", "requiredAccess": f"`{scope}` access scope."})


def search(records: list[dict[str, Any]], text: str | None) -> list[dict[str, Any]]:
    """The part of Shopify's search syntax the plugin uses; anything else fails."""
    compare = {">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b, "<": lambda a, b: a < b}
    for term in text.split(" AND ") if text else []:
        match = FILTER.fullmatch(term)
        assert match, f"search term {term!r}"
        name, sign, value = match.groups()
        if name == "id":
            records = [r for r in records if compare[sign](number(r["id"]), int(value))]
        else:
            records = [r for r in records if compare[sign](r[FIELD[name]], value)]
    return list(records)


def query_cost(operation: OperationDefinitionNode, fragments: dict[str, FragmentDefinitionNode],
               variables: dict[str, Any]) -> int:
    """One point per object, and a list's records counted in full."""

    def selection(node: Any, parent: Any) -> int:
        total = option = 0
        for item in node.selection_set.selections:
            if isinstance(item, FragmentSpreadNode):
                total += selection(fragments[item.name.value], parent)
            elif isinstance(item, InlineFragmentNode):          # a record is only one of the possible types
                option = max(option, selection(item, SCHEMA.get_type(item.type_condition.name.value)))
            elif item.selection_set:
                kind = get_named_type(parent.fields[item.name.value].type)
                inside = selection(item, kind)
                first = next((a.value for a in item.arguments or () if a.name.value == "first"), None)
                if kind.name.endswith("Connection"):
                    many = int(first.value) if isinstance(first, IntValueNode) else variables[first.name.value]
                    total += many * inside
                else:
                    total += inside + (item.name.value not in ("nodes", "edges", "pageInfo"))
                if item.name.value in ("nodes", "edges"):
                    total += 1
        return total + option

    return selection(operation, SCHEMA.query_type)
