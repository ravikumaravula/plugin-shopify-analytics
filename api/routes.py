"""
api/routes.py: HTTP routes for shopify-analytics.

Mounted at /api/plugins/shopify-analytics/*. The Settings tab's buttons call
the three POST routes, which need a signed-in user. No route is named after a
word the core answers first (connections, settings, sync).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException, Request

from nousviz_sdk import get_pg_conn, log_event

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PLUGIN_ROOT / "src"))

from shopify_analytics_client import ShopifyAccessError, ShopifyError  # noqa: E402
from shopify_analytics_queries import ALL_ORDERS_SCOPE  # noqa: E402
from shopify_analytics_store import check_shop, load_config, read_status  # noqa: E402

PLUGIN_SLUG = "shopify-analytics"
BASE = f"/plugins/{PLUGIN_SLUG}"
VERSION = str(yaml.safe_load((_PLUGIN_ROOT / "plugin.yaml").read_text(encoding="utf-8"))["version"])

router = APIRouter()


def _require_user(request: Request) -> str:
    identity = getattr(request.state, "user_identity", None)
    if not identity:
        raise HTTPException(status_code=401, detail="Authentication required")
    return identity


@router.get(f"{BASE}/health-check")
def health_check() -> dict[str, Any]:
    """The installed version and how each dataset's last sync went."""
    try:
        datasets = read_status()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=500, detail=f"Health check failed: {exc.__class__.__name__}") from exc
    return {"plugin": PLUGIN_SLUG, "version": VERSION, "datasets": datasets,
            "ok": all(d["status"] in ("ok", "off") for d in datasets.values())}


@router.post(f"{BASE}/test-connection")
def test_connection(_user: str = Depends(_require_user)) -> dict[str, Any]:
    """Sign in and try one small read per dataset that is switched on."""
    started = time.monotonic()
    refused: dict[str, str] = {}
    try:
        config = load_config()
        with config.client() as client:
            shop = client.shop_info()
            check_shop(shop)
            for kind in config.datasets:
                try:
                    client.probe(kind)
                except ShopifyAccessError as exc:
                    refused[kind] = str(exc)
    except ShopifyError as exc:
        _record_test(started, error=str(exc))
        return {"ok": False, "level": "error", "toast": str(exc)}
    if refused and len(refused) == len(config.datasets):
        message = f"Connected to {shop['name']}, but nothing can be read. {' '.join(refused.values())}"
        _record_test(started, error=message)
        return {"ok": False, "level": "error", "toast": message}

    _record_test(started, store=shop["domain"], scopes=shop["scopes"], refused=refused)
    notes = list(refused.values())
    if "orders" in config.datasets and "orders" not in refused and ALL_ORDERS_SCOPE not in shop["scopes"]:
        notes.append(f"Only the last 60 days of orders are visible: add the {ALL_ORDERS_SCOPE} scope for older ones.")
    readable = ", ".join(kind for kind in config.datasets if kind not in refused)
    return {"ok": True, "level": "warning" if notes else "info", "refetch": True,
            "toast": " ".join([f"Connected to {shop['name']}. Readable: {readable}.", *notes])}


def _record_test(started: float, **detail: Any) -> None:
    """A job_runs row, which ticks the setup checklist's test step."""
    status = "error" if "error" in detail else "success"
    if status == "error":
        log_event("error", "Shopify test connection failed", detail=detail)
    with get_pg_conn() as conn:
        conn.cursor().execute(
            """INSERT INTO job_runs (job_id, status, source, started_at, completed_at, duration_ms, details)
               VALUES (%s, %s, 'manual', now(), now(), %s, %s::jsonb)""",
            (f"hook:{PLUGIN_SLUG}:test_connection", status, int((time.monotonic() - started) * 1000),
             json.dumps(detail)))


def _queue_sync(*, start_over: bool) -> dict[str, Any]:
    """Queue a run for the jobs worker, unless one is queued or running."""
    job_id = f"sync:{PLUGIN_SLUG}"
    with get_pg_conn() as conn:
        cur = conn.cursor()
        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (job_id,))        # two clicks queue one run
        cur.execute("""SELECT EXISTS (SELECT 1 FROM job_runs WHERE job_id = %s
                                      AND status IN ('queued', 'running', 'cancelling', 'paused'))""", (job_id,))
        if cur.fetchone()[0]:
            return {"level": "warning", "toast": "A sync is already queued or running. Try again when it has finished."}
        if start_over:
            cur.execute("DELETE FROM shopify_sync_state WHERE key LIKE 'cursor:%'")
        cur.execute("""INSERT INTO job_runs (job_id, status, source, started_at, details)
                       VALUES (%s, 'queued', 'manual', now(), %s::jsonb) RETURNING id""",
                    (job_id, json.dumps({"via": "plugin_action", "full": start_over})))
        run_id = cur.fetchone()[0]
    return {"level": "info", "toast": f"{'Full resync' if start_over else 'Sync'} queued (job #{run_id}).",
            "navigate": f"/plugin/{PLUGIN_SLUG}/health"}


@router.post(f"{BASE}/sync-now")
def sync_now(_user: str = Depends(_require_user)) -> dict[str, Any]:
    """Queue a sync."""
    return _queue_sync(start_over=False)


@router.post(f"{BASE}/full-resync")
def full_resync(_user: str = Depends(_require_user)) -> dict[str, Any]:
    """Queue a sync that reads every record again."""
    return _queue_sync(start_over=True)
