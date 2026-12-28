"""
Shared test setup: stand-ins for the NousViz SDK, a real Postgres, and the fake
Shopify of demo/fake_shopify.py.

SHOPIFY_TEST_DSN names the database for the tests that need one. Its shopify_*
tables are dropped and made again, so use an empty database.
"""

from __future__ import annotations

import contextlib
import os
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
DSN = os.environ.get("SHOPIFY_TEST_DSN", "")
SETTINGS: dict[str, Any] = {}
SECRETS: dict[str, str] = {}
EVENTS: list[tuple[str, str, Any]] = []
CANCEL_AFTER: list[int] = []            # cancel at the n-th check; empty: never


@contextlib.contextmanager
def get_pg_conn() -> Iterator[Any]:
    import psycopg2
    conn = psycopg2.connect(DSN)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _check_cancelled() -> bool:
    if CANCEL_AFTER:
        CANCEL_AFTER[0] -= 1
    return bool(CANCEL_AFTER) and CANCEL_AFTER[0] <= 0


class _BaseSyncScript:
    def log_sync_result(self, **result: Any) -> None:
        self.logged = result


class _HookResult:
    def __init__(self, ok: bool, message: str = "", data: Any = None) -> None:
        self.ok, self.message, self.data = ok, message, data


def _module(name: str, **members: Any) -> None:
    sys.modules[name] = types.ModuleType(name)
    vars(sys.modules[name]).update(members)


_module("nousviz_sdk", get_pg_conn=get_pg_conn, log_event=lambda level, message, detail=None: EVENTS.append(
    (level, message, detail)), get_credentials=lambda plugin, keys: {k: SECRETS.get(k) for k in keys})
_module("nousviz_sdk.settings", get_setting=lambda plugin, key, default=None: SETTINGS.get(key, default),
        get_connection_field=lambda plugin, name, default=None: SETTINGS.get(name, default))
_module("nousviz_sdk.sync", BaseSyncScript=_BaseSyncScript)
_module("nousviz_sdk.jobs", check_cancelled=_check_cancelled, heartbeat=lambda progress=None: None)
_module("nousviz_sdk.hooks", HookResult=_HookResult, HookContext=object)
sys.path[:0] = [str(ROOT), str(ROOT / "src"), str(ROOT / "demo")]

import shopify_analytics_store as store  # noqa: E402
from fake_shopify import CLIENT_ID, CLIENT_SECRET, FakeShopify, load_store  # noqa: E402
from shopify_analytics_client import ShopifyClient  # noqa: E402

MIGRATIONS = ROOT / "storage" / "migrations"


def run_sql_file(name: str) -> None:
    with get_pg_conn() as conn:
        conn.cursor().execute((MIGRATIONS / name).read_text())


def rows(sql: str, args: tuple | None = None) -> list[tuple]:
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute(sql, args)
        return cur.fetchall()


def value(sql: str, args: tuple | None = None) -> Any:
    return rows(sql, args)[0][0]


@pytest.fixture(autouse=True)
def _clean_slate() -> None:
    SETTINGS.clear()
    SETTINGS.update(shop_domain="nousviz-demo", client_id=CLIENT_ID)
    SECRETS.clear()
    SECRETS.update(client_secret=CLIENT_SECRET)
    EVENTS.clear()
    CANCEL_AFTER.clear()


@pytest.fixture
def shopify(monkeypatch: pytest.MonkeyPatch) -> FakeShopify:
    """The demo store; every client the plugin opens talks to it."""
    fake = FakeShopify(load_store())

    class Client(ShopifyClient):
        def __init__(self, shop: str, **options: Any) -> None:
            super().__init__(shop, **options, transport=fake, sleep=fake.sleep, clock=fake.clock)

    monkeypatch.setattr(store, "ShopifyClient", Client)
    return fake


@pytest.fixture
def db() -> None:
    """Empty tables, made by the real migration."""
    if not DSN:
        pytest.skip("set SHOPIFY_TEST_DSN to run the database tests")
    run_sql_file("001_shopify_schema_down.sql")
    run_sql_file("001_shopify_schema.sql")
