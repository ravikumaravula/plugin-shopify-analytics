"""
hooks/lifecycle.py: lifecycle hooks for shopify-analytics.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_PLUGIN_ROOT / "src"))

from nousviz_sdk.hooks import HookContext, HookResult  # noqa: E402

from shopify_analytics_client import ShopifyError  # noqa: E402
from shopify_analytics_store import check_shop, load_config  # noqa: E402


def on_credentials_saved(ctx: HookContext) -> HookResult:
    """Sign in at once, so wrong credentials show before the first sync."""
    try:
        with load_config().client() as client:
            shop = client.shop_info()
        check_shop(shop)
    except ShopifyError as exc:
        return HookResult(ok=False, message=f"Saved, but: {exc}")
    return HookResult(ok=True, data={"store": shop["domain"], "scopes": shop["scopes"]},
                      message=f"Saved. Connected to {shop['name']}. Click Run sync to fetch its data.")
