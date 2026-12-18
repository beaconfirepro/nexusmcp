"""Admin pages that replace the Base44 web app: sign-in, approvals, API list."""
import asyncio
import json
import time
import urllib.parse

import jwt
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from conftest import FakeTable, call, make_settings


@pytest.fixture
def env(monkeypatch):
    from src import admin_auth, admin_routes, clients, oauth_routes
    from src.connection_store import ConnectionStore
    from src.providers.custom import CustomApiClient

    settings = make_settings(NEXUS_APP_URL="https://nexus-beacon.base44.app", NEXUS_BRIDGE_SECRET="bridge")
    table = FakeTable()
    store = ConnectionStore(settings, table_client=table)
    custom = CustomApiClient(app_url=settings.NEXUS_APP_URL, bridge_secret="bridge", store=store)
    legacy = [{"slug": "helm", "name": "Helm", "base_url": "https://dev.helm.example.com/api/v1",
               "auth_type": "bearer", "header_name": "", "secret": "helm_secret", "description": ""}]

    async def fake_base44():
        return [dict(c) for c in legacy]

    monkeypatch.setattr(custom, "list_base44_connections", fake_base44)
    monkeypatch.setattr(clients, "_connection_store", store)
    monkeypatch.setitem(clients._clients, "custom", custom)

    app = Starlette(routes=[
        Route("/authorize", oauth_routes.authorize, methods=["GET"]),
        Route("/admin/", admin_routes.admin_page, methods=["GET"]),
        Route("/admin/login", admin_auth.login, methods=["GET"]),
        Route("/admin/auth/callback", admin_auth.callback, methods=["GET"]),
        Route("/admin/approve", admin_routes.approve, methods=["GET", "POST"]),
        Route("/admin/api/me", admin_routes.api_me, methods=["GET"]),
        Route("/admin/api/connections", admin_routes.api_connections, methods=["GET", "POST"]),
        Route("/admin/api/connections/import", admin_routes.api_connection_import, methods=["POST"]),
        Route("/admin/api/connections/{slug}", admin_routes.api_connection_delete, methods=["DELETE"]),
    ])
    app.state.settings = settings
    session = admin_auth.issue_session(settings, "owner@example.com", "Owner")
    return {"app": app, "settings": settings, "table": table, "store": store, "custom": custom,
            "legacy": legacy, "cookies": {admin_auth.SESSION_COOKIE: session}}


# ── Config ──

def test_settings_need_admin_or_base44(monkeypatch):
    from src.config import load_settings
    for k, v in {"STATUS_TOKEN": "s", "MCP_BASE_URL": "https://x", "JWT_SIGNING_KEY": "k", "CONNECTEAM_KEY": "c",
                 "HUBSPOT_MAIN": "h", "HELM_API_KEY": "h", "HELM_BASE_URL": "https://h", "QBO_CLIENT_ID": "q",
                 "QBO_CLIENT_SECRET": "q", "QBO_ENV": "sandbox", "GRAPH_CLIENT_ID": "g", "GRAPH_CLIENT_SECRET": "g",
                 "TENANT_ID": "t", "GOOGLE_CLIENT_ID": "g", "GOOGLE_CLIENT_SECRET": "g", "AZURE_CLIENT_ID": "a",
                 "TOKEN_STORE_ACCOUNT": "a"}.items():
        monkeypatch.setenv(k, v)
    for k in ("ADMIN_EMAILS", "NEXUS_APP_URL", "NEXUS_BRIDGE_SECRET"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError):
        load_settings()

    monkeypatch.setenv("NEXUS_APP_URL", "https://nexus-beacon.base44.app")
    monkeypatch.setenv("NEXUS_BRIDGE_SECRET", "b")
    s = load_settings()
    assert s.base44_enabled and not s.admin_enabled
    assert s.admin_url == "https://nexus-beacon.base44.app/accounts"

    monkeypatch.setenv("ADMIN_EMAILS", " Owner@Example.com , second@example.com")
    s = load_settings()
    assert s.ADMIN_EMAILS == ("owner@example.com", "second@example.com")
    assert s.admin_enabled and s.admin_url == "https://x/admin/#accounts"
    assert s.API_CONNECTIONS_TABLE == "apiconnections"


def test_sign_in_goes_to_base44_until_admin_is_set():
    from src.bridge import redirect_to_sign_in
    legacy = make_settings(ADMIN_EMAILS=(), NEXUS_APP_URL="https://nexus-beacon.base44.app", NEXUS_BRIDGE_SECRET="b")
    assert redirect_to_sign_in(legacy, {"kind": "x"}, "p").headers["location"].startswith(
        "https://nexus-beacon.base44.app/mcp-authorize?")
    assert redirect_to_sign_in(make_settings(), {"kind": "x"}, "p").headers["location"].startswith(
        "https://nexus.example.com/admin/approve?")


# ── Sign-in ──

def _id_token(settings, **over):
    claims = {"aud": settings.GRAPH_CLIENT_ID, "tid": settings.TENANT_ID,
              "iss": f"https://login.microsoftonline.com/{settings.TENANT_ID}/v2.0",
              "nonce": "n1", "exp": int(time.time()) + 300, "preferred_username": "Owner@Example.com",
              "name": "Owner"}
    claims.update(over)
    return jwt.encode(claims, "anything", algorithm="HS256")


@pytest.mark.parametrize("bad", [{"aud": "other"}, {"tid": "other"}, {"iss": "https://evil/v2.0"},
                                 {"nonce": "n2"}, {"exp": int(time.time()) - 3600}])
def test_id_token_checks(bad):
    from src.admin_auth import id_token_claims
    s = make_settings()
    assert id_token_claims(s, _id_token(s), "n1")["name"] == "Owner"
    with pytest.raises(ValueError):
        id_token_claims(s, _id_token(s, **bad), "n1")


def _login(env, next_path="/admin/"):
    r = call(env["app"], "GET", "/admin/login?" + urllib.parse.urlencode({"next": next_path}))
    assert r.status == 302
    loc = urllib.parse.urlparse(r.header("location"))
    assert loc.netloc == "login.microsoftonline.com"
    q = dict(urllib.parse.parse_qsl(loc.query))
    assert q["redirect_uri"] == "https://nexus.example.com/admin/auth/callback"
    assert q["client_id"] == "graph-client" and q["code_challenge_method"] == "S256"
    return q, r.cookies()


def test_sign_in_flow(env, monkeypatch):
    from src import admin_auth
    q, cookies = _login(env, "/admin/approve?request=abc")
    login_ctx = jwt.decode(cookies["nexus_admin_login"], options={"verify_signature": False})

    async def fake_exchange(settings, code, verifier):
        assert code == "code1" and verifier == login_ctx["verifier"]
        return {"id_token": _id_token(settings, nonce=q["nonce"])}

    monkeypatch.setattr(admin_auth, "exchange_code", fake_exchange)
    r = call(env["app"], "GET", f"/admin/auth/callback?code=code1&state={q['state']}", cookies=cookies)
    assert r.status == 302 and r.header("location") == "/admin/approve?request=abc"
    session = r.cookies()["nexus_admin"]
    me = call(env["app"], "GET", "/admin/api/me", cookies={"nexus_admin": session})
    assert me.json()["email"] == "owner@example.com"


def test_sign_in_refuses_unlisted_account_and_bad_state(env, monkeypatch):
    from src import admin_auth
    q, cookies = _login(env)

    async def fake_exchange(settings, code, verifier):
        return {"id_token": _id_token(settings, nonce=q["nonce"], preferred_username="someone@example.com")}

    monkeypatch.setattr(admin_auth, "exchange_code", fake_exchange)
    assert call(env["app"], "GET", f"/admin/auth/callback?code=c&state=wrong", cookies=cookies).status == 400
    r = call(env["app"], "GET", f"/admin/auth/callback?code=c&state={q['state']}", cookies=cookies)
    assert r.status == 403 and "nexus_admin" not in r.cookies()


def test_open_redirect_blocked(env):
    _, cookies = _login(env, "https://evil.example.com/")
    assert jwt.decode(cookies["nexus_admin_login"], options={"verify_signature": False})["next"] == "/admin/"


def test_session_ends_when_owner_is_removed(env):
    from src import admin_auth
    other = make_settings(ADMIN_EMAILS=("new@example.com",))
    env["app"].state.settings = other
    assert call(env["app"], "GET", "/admin/api/me", cookies=env["cookies"]).status == 401
    # A session cookie is not an MCP access token (different audience).
    from src.oauth_server import verify_access_token
    token = env["cookies"][admin_auth.SESSION_COOKIE]
    assert verify_access_token(token, "https://nexus.example.com", "https://nexus.example.com/mcp",
                               other.JWT_SIGNING_KEY) is None


def test_pages_need_sign_in(env):
    r = call(env["app"], "GET", "/admin/")
    assert r.status == 302 and r.header("location").startswith("/admin/login?next=")
    r = call(env["app"], "GET", "/admin/", cookies=env["cookies"])
    assert r.status == 200 and "<title>Nexus</title>" in r.text


# ── Approvals ──

def _start_authorize(env):
    r = call(env["app"], "GET", "/authorize?" + urllib.parse.urlencode({
        "client_id": "claude", "redirect_uri": "https://claude.ai/cb", "response_type": "code",
        "code_challenge": "x" * 43, "state": "s1"}))
    assert r.status == 302
    loc = urllib.parse.urlparse(r.header("location"))
    assert loc.path == "/admin/approve"
    return dict(urllib.parse.parse_qsl(loc.query))["request"]


def _csrf(env):
    from src.admin_auth import csrf_token, current_admin
    from starlette.requests import Request
    scope = {"type": "http", "headers": [(b"cookie", f"nexus_admin={env['cookies']['nexus_admin']}".encode())],
             "app": env["app"]}
    return csrf_token(env["settings"], current_admin(Request(scope)))


def test_approve_issues_code(env):
    req = _start_authorize(env)
    page = call(env["app"], "GET", "/admin/approve?" + urllib.parse.urlencode({"request": req, "purpose": "Connect <b>"}),
                cookies=env["cookies"])
    assert page.status == 200 and "Connect &lt;b&gt;" in page.text and "owner@example.com" in page.text

    form = {"request": req, "decision": "approve"}
    no_csrf = call(env["app"], "POST", "/admin/approve", body=urllib.parse.urlencode(form),
                   headers={"content-type": "application/x-www-form-urlencoded"}, cookies=env["cookies"])
    assert no_csrf.status == 400

    form["csrf"] = _csrf(env)
    r = call(env["app"], "POST", "/admin/approve", body=urllib.parse.urlencode(form),
             headers={"content-type": "application/x-www-form-urlencoded"}, cookies=env["cookies"])
    assert r.status == 302
    loc = urllib.parse.urlparse(r.header("location"))
    q = dict(urllib.parse.parse_qsl(loc.query))
    assert loc.netloc == "claude.ai" and q["code"] and q["state"] == "s1"


def test_deny_and_signed_out(env):
    req = _start_authorize(env)
    r = call(env["app"], "GET", "/admin/approve?request=" + req)
    assert r.status == 302 and r.header("location").startswith("/admin/login")
    r = call(env["app"], "POST", "/admin/approve",
             body=urllib.parse.urlencode({"request": req, "decision": "deny", "csrf": _csrf(env)}),
             headers={"content-type": "application/x-www-form-urlencoded"}, cookies=env["cookies"])
    assert r.status == 302 and "error=access_denied" in r.header("location")
    bad = call(env["app"], "GET", "/admin/approve?request=forged", cookies=env["cookies"])
    assert bad.status == 400


# ── APIs ──

def _post(env, path, payload, header=True):
    headers = {"content-type": "application/json"}
    if header:
        headers["x-nexus-admin"] = "1"
    return call(env["app"], "POST", path, body=json.dumps(payload), headers=headers, cookies=env["cookies"])


def test_api_crud_never_returns_keys(env):
    conn = {"slug": "acme", "name": "Acme", "base_url": "https://api.acme.example/v1/", "auth_type": "header",
            "header_name": "X-API-KEY", "secret": "topsecret", "enabled": True}
    assert _post(env, "/admin/api/connections", conn, header=False).status == 403
    r = _post(env, "/admin/api/connections", conn)
    assert r.status == 200 and r.json()["connection"]["has_secret"] is True
    assert "topsecret" not in r.text

    # Edit without a key keeps the stored key.
    r = _post(env, "/admin/api/connections", {**conn, "name": "Acme 2", "secret": ""})
    assert r.json()["connection"]["name"] == "Acme 2"
    assert env["store"].get("acme")["secret"] == "topsecret"
    assert env["store"].get("acme")["base_url"] == "https://api.acme.example/v1"

    listing = call(env["app"], "GET", "/admin/api/connections", cookies=env["cookies"])
    assert "topsecret" not in listing.text and "helm_secret" not in listing.text
    sources = {c["slug"]: c["source"] for c in listing.json()["connections"]}
    assert sources == {"acme": "nexus", "helm": "base44"}

    assert _post(env, "/admin/api/connections", {**conn, "slug": "Bad Slug"}).status == 400
    assert _post(env, "/admin/api/connections", {**conn, "slug": "plain", "base_url": "http://x"}).status == 400

    d = call(env["app"], "DELETE", "/admin/api/connections/acme", headers={"x-nexus-admin": "1"}, cookies=env["cookies"])
    assert d.status == 200 and env["store"].get("acme") is None


def test_import_from_base44(env):
    r = _post(env, "/admin/api/connections/import", {})
    assert r.json() == {"imported": ["helm"], "skipped": []}
    row = env["store"].get("helm")
    assert row["secret"] == "helm_secret" and row["base_url"] == "https://dev.helm.example.com/api/v1"
    assert _post(env, "/admin/api/connections/import", {}).json() == {"imported": [], "skipped": ["helm"]}


# ── What the api_request tool sees ──

def test_tool_list_prefers_table_and_survives_base44_outage(env, monkeypatch):
    custom, store = env["custom"], env["store"]
    assert [c["slug"] for c in asyncio.run(custom.list_connections())] == ["helm"]  # Base44 fills in

    store.save({"slug": "helm", "name": "Helm (Nexus)", "base_url": "https://helm.example.com/api/v1",
                "auth_type": "bearer"}, "new_key")
    store.save({"slug": "off_one", "name": "Off", "base_url": "https://off.example.com", "auth_type": "none",
                "enabled": False})
    got = asyncio.run(custom.list_connections())
    assert [(c["slug"], c["secret"]) for c in got] == [("helm", "new_key")]

    async def down():
        raise RuntimeError("Base44 gone")

    monkeypatch.setattr(custom, "list_base44_connections", down)
    assert [c["slug"] for c in asyncio.run(custom.list_connections())] == ["helm"]


def test_base44_only_mode_unchanged(monkeypatch):
    from src.providers.custom import CustomApiClient
    client = CustomApiClient(app_url="https://nexus-beacon.base44.app", bridge_secret="b")
    calls = []

    async def fake_request(method, path, **kw):
        calls.append((method, path, kw["headers"]))
        return {"connections": [{"slug": "helm"}]}

    monkeypatch.setattr(client, "request", fake_request)
    assert asyncio.run(client.list_connections()) == [{"slug": "helm"}]
    assert calls == [("GET", "/nexusApiConnections", {"Authorization": "Bearer b"})]


def test_approve_runs_async_steps(env, monkeypatch):
    """An approved step that is itself async (adding a Helm key checks it with Helm first)."""
    from src import bridge_routes
    from src.bridge import sign_request
    seen = []

    async def fake_finish(request, alias, name):
        from starlette.responses import HTMLResponse
        seen.append((alias, name))
        return HTMLResponse("added")

    monkeypatch.setattr(bridge_routes, "finish_add_helm_key", fake_finish)
    req = sign_request({"kind": "add_helm_key", "alias": "prod", "name": "Helm: PROD"}, env["settings"].JWT_SIGNING_KEY)
    r = call(env["app"], "POST", "/admin/approve",
             body=urllib.parse.urlencode({"request": req, "decision": "approve", "csrf": _csrf(env)}),
             headers={"content-type": "application/x-www-form-urlencoded"}, cookies=env["cookies"])
    assert r.status == 200 and r.text == "added" and seen == [("prod", "Helm: PROD")]
