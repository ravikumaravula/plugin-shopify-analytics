"""The plugin as NousViz sees it: manifest, routes, hook, migrations, dashboards
and data descriptions. The points of NousViz's plugin checklist, as tests."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys

import pytest
import yaml
from conftest import MIGRATIONS, ROOT, SECRETS, SETTINGS, rows, run_sql_file, value
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from graphql import parse, validate

import api.routes as routes
import shopify_analytics_queries as q
from fake_shopify import SCHEMA
from hooks.lifecycle import on_credentials_saved
from shopify_analytics_sync import ShopifyAnalyticsSync

SLUG = "shopify-analytics"
MANIFEST = yaml.safe_load((ROOT / "plugin.yaml").read_text())
TABLES = set(MANIFEST["databases"]["postgres"]["tables"])
CODE = [p for folder in ("src", "api", "hooks") for p in sorted((ROOT / folder).glob("*.py"))]
CORE = ROOT.parent / "nousviz-app"
SIDEBAR_ICONS = {"LayoutDashboard", "Activity", "BarChart2", "Database", "FileText", "Gift", "Globe", "Link2", "Plug",
                 "Puzzle", "Search", "Settings", "ShieldAlert", "Users", "Zap"}


def dashboard_queries() -> list[tuple[str, dict]]:
    return [(f"{d['name']}: {w['config'].get('title') or w['config'].get('label')}", w)
            for d in MANIFEST["dashboards"] for w in yaml.safe_load((ROOT / d["file"]).read_text())["widgets"]]


def insight_queries() -> list[dict]:
    return yaml.safe_load((ROOT / "insights.yaml").read_text())["queries"]


@pytest.fixture
def api():
    """The routes in a FastAPI app, signed in unless the X-Anonymous header is sent."""
    app = FastAPI()

    @app.middleware("http")
    async def sign_in(request: Request, call_next):
        request.state.user_identity = None if "X-Anonymous" in request.headers else "tester"
        return await call_next(request)

    app.include_router(routes.router, prefix="/api")
    return TestClient(app)


@pytest.fixture
def jobs(db):
    """The part of NousViz's job table the routes write to."""
    with routes.get_pg_conn() as conn:
        conn.cursor().execute("""DROP TABLE IF EXISTS job_runs; CREATE TABLE job_runs (
            id serial PRIMARY KEY, job_id text, status text, source text, started_at timestamptz,
            completed_at timestamptz, duration_ms int, details jsonb)""")


# ── manifest ─────────────────────────────────────────────────────────────────

def test_manifest_basics():
    assert MANIFEST["name"] == SLUG and re.fullmatch(r"\d+\.\d+\.\d+", MANIFEST["version"])
    assert MANIFEST["repository"].endswith(f"/plugin-{SLUG}")
    assert f"## [{MANIFEST['version']}]" in (ROOT / "CHANGELOG.md").read_text()
    assert {n["path"].rsplit("/", 1)[-1] for n in MANIFEST["navigation"]} == {d["name"] for d in MANIFEST["dashboards"]}
    assert {n["icon"] for n in MANIFEST["navigation"]} <= SIDEBAR_ICONS


def test_declared_tables_are_the_ones_the_migration_makes():
    created = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", (MIGRATIONS / "001_shopify_schema.sql").read_text()))
    dropped = set(re.findall(r"DROP TABLE IF EXISTS (\w+)", (MIGRATIONS / "001_shopify_schema_down.sql").read_text()))
    assert created == dropped == TABLES == {d["name"] for d in MANIFEST["datasets"]}


def test_secrets_are_declared_secret_and_settings_can_be_drawn():
    fields = {f["name"]: f for f in MANIFEST["connections"][0]["fields"]}
    assert all(fields[n]["type"] == "password" and fields[n]["secret"] for n in ("client_secret", "access_token"))
    for setting in MANIFEST["settings"]:
        if setting["type"] == "select":
            assert all(isinstance(o, str) for o in setting["options"]) and setting["default"] in setting["options"]


def test_nousviz_accepts_the_manifest():
    python = CORE / ".venv" / "bin" / "python"
    if not python.exists():
        pytest.skip("no nousviz-app checkout next to this repository")
    code = ("import sys, yaml; sys.path.insert(0, sys.argv[1]); from src import plugin_validation as v\n"
            "m = yaml.safe_load(open(sys.argv[2])); v.validate_manifest_extensions(m['name'], m)\n"
            "v.validate_field_types(m['name'], m['connections'])")
    done = subprocess.run([python, "-c", code, CORE / "apps" / "api", ROOT / "plugin.yaml"], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_the_data_descriptions_are_complete():
    python = CORE / ".venv" / "bin" / "python"
    if not python.exists():
        pytest.skip("no nousviz-app checkout next to this repository")
    env = {**os.environ, "PYTHONPATH": str(CORE / "sdk")}
    for command, expected in (("check", "0 error(s), 0 warning(s)"), ("score", "Semantic score: 100/100")):
        done = subprocess.run([python, "-m", "nousviz_sdk.semantics", command, ROOT], capture_output=True, text=True, env=env)
        assert expected in done.stdout, done.stdout + done.stderr


# ── code ─────────────────────────────────────────────────────────────────────

def test_code_uses_only_the_sdk_the_standard_library_and_what_nousviz_ships():
    allowed = {"nousviz_sdk", "fastapi", "httpx", "psycopg2", "yaml"} | {p.stem for p in CODE} | set(sys.stdlib_module_names)
    for path in CODE:
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module] if isinstance(node, ast.ImportFrom) else [])
            assert {n.split(".")[0] for n in names} <= allowed, path.name


def test_sql_is_never_built_from_text():
    for path in CODE:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "execute" and path.stem != "shopify_analytics_client":
                assert isinstance(node.args[0], (ast.Constant, ast.Subscript)), f"{path.name}:{node.lineno}"


@pytest.mark.parametrize("name", [n for n, t in vars(q).items() if n.isupper() and isinstance(t, str) and "query " in t])
def test_every_query_is_valid_and_asks_for_no_personal_data(name):
    text = getattr(q, name)
    assert validate(SCHEMA, parse(text)) == []
    assert not re.search(r"\b(email|phone|firstName|lastName|displayName(?! \}\n)|address1|zip|clientIp|note)\b", text)


def test_no_secret_is_in_the_repository():
    listed = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True)
    for name in listed.stdout.split():
        text = (ROOT / name).read_bytes().decode("utf-8", "ignore")
        assert not re.search(r"shp(at|ss|ca|pa)_[0-9a-fA-F]{32}", text), name


# ── migrations, dashboards, insights ─────────────────────────────────────────

def tables() -> set[str]:
    return {t for (t,) in rows("SELECT table_name FROM information_schema.tables WHERE table_name LIKE 'shopify_%'")}


def test_install_repeat_uninstall_and_reinstall(db):
    run_sql_file("001_shopify_schema.sql")
    assert tables() == TABLES
    run_sql_file("001_shopify_schema_down.sql")
    run_sql_file("001_shopify_schema_down.sql")
    assert tables() == set()
    run_sql_file("001_shopify_schema.sql")
    assert tables() == TABLES


def test_every_dashboard_and_insight_query_works_empty_and_filled(db, shopify):
    def run_all() -> dict[str, list[dict]]:
        found = {}
        import psycopg2.extras
        with routes.get_pg_conn() as conn:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            for name, widget in dashboard_queries():
                cur.execute(widget["config"]["custom_sql"])
                found[name] = cur.fetchall()
            for query in insight_queries():
                cur.execute(query["sql"])
                found[query["id"]] = cur.fetchall()
        return found

    empty = run_all()
    for name, widget in dashboard_queries():
        if widget["type"] == "kpi":
            assert empty[name][0]["value"] == 0, name
    assert all(empty[query["id"]] == [] for query in insight_queries())

    ShopifyAnalyticsSync().run()
    filled = run_all()
    for name, widget in dashboard_queries():
        config = widget["config"]
        if "should be empty" in name:
            assert filled[name] == []
            continue
        assert filled[name], name
        wanted = {"value"} if widget["type"] == "kpi" else (
            {c["field"] for c in config["columns"]} if widget["type"] == "table" else {config["x"], *config["y"]})
        assert wanted <= set(filled[name][0]), name
    assert filled["sales_last_week"] and filled["selling_but_out_of_stock"] and not filled["sync_problem"]


# ── routes and hook ──────────────────────────────────────────────────────────

def test_actions_need_a_signed_in_user(api):
    for path in ("test-connection", "sync-now", "full-resync"):
        assert api.post(f"/api/plugins/{SLUG}/{path}", headers={"X-Anonymous": "1"}).status_code == 401
    declared = {a["endpoint"].split(" ")[1] for a in MANIFEST["actions"]}
    assert declared <= {f"/api{r.path}" for r in routes.router.routes}


def test_health_check(api, jobs, shopify):
    assert api.get(f"/api/plugins/{SLUG}/health-check").json()["ok"] is True
    shopify.scopes.remove("read_customers")
    ShopifyAnalyticsSync().run()
    body = api.get(f"/api/plugins/{SLUG}/health-check").json()
    assert body["ok"] is False and body["version"] == MANIFEST["version"]
    assert body["datasets"]["customers"]["status"] == "no access"


def test_test_connection_reports_what_can_be_read(api, jobs, shopify):
    url = f"/api/plugins/{SLUG}/test-connection"
    assert api.post(url).json() == {"ok": True, "level": "info", "refetch": True,
                                    "toast": "Connected to Northfield Demo. Readable: products, customers, orders."}
    shopify.scopes = ["read_orders", "read_products"]
    body = api.post(url).json()
    assert body["level"] == "warning" and "read_customers" in body["toast"] and "60 days" in body["toast"]
    shopify.scopes = []
    assert api.post(url).json()["level"] == "error"
    SECRETS.update(client_secret="wrong")
    assert "client secret is wrong" in api.post(url).json()["toast"]
    assert rows("SELECT status FROM job_runs WHERE job_id = %s ORDER BY id", (f"hook:{SLUG}:test_connection",)) == [
        ("success",), ("success",), ("error",), ("error",)]


def test_sync_buttons_queue_one_run_at_a_time(api, jobs, shopify):
    ShopifyAnalyticsSync().run()
    assert "queued (job #1)" in api.post(f"/api/plugins/{SLUG}/sync-now").json()["toast"]
    assert api.post(f"/api/plugins/{SLUG}/full-resync").json()["level"] == "warning"
    assert value("SELECT count(*) FROM shopify_sync_state WHERE key LIKE 'cursor:%'") == 3      # left alone
    with routes.get_pg_conn() as conn:
        conn.cursor().execute("UPDATE job_runs SET status = 'success'")
    assert "Full resync queued" in api.post(f"/api/plugins/{SLUG}/full-resync").json()["toast"]
    assert value("SELECT count(*) FROM shopify_sync_state WHERE key LIKE 'cursor:%'") == 0
    assert value("SELECT count(*) FROM job_runs WHERE status = 'queued'") == 1


def test_saving_credentials_tries_them(db, shopify):
    done = on_credentials_saved(None)
    assert done.ok and "Northfield Demo" in done.message and "read_orders" in done.data["scopes"]
    SETTINGS.update(shop_domain="www.example.com")
    done = on_credentials_saved(None)
    assert not done.ok and ".myshopify.com" in done.message
