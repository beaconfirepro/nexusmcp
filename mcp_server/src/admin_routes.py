"""
Admin pages served by this server — replace the Nexus web app on Base44.
On only when ADMIN_EMAILS is set; every route needs the owner's Microsoft sign-in
(src/admin_auth.py).

Pages:
  - GET  /admin/                — Status, Accounts and APIs (admin_ui/index.html)
  - GET  /admin/approve         — Approve or Deny what the server was asked to do
  - POST /admin/approve           (an AI client connecting, an account being added or
                                  removed; see src/bridge.py for the signed request)

JSON API for the page (same-origin; writes need the X-Nexus-Admin header):
  - GET    /admin/api/me
  - GET    /admin/api/overview                  — health, server URL, provider status
  - GET    /admin/api/connections               — custom APIs, without secrets
  - POST   /admin/api/connections               — create or update one (by slug)
  - DELETE /admin/api/connections/{slug}
  - POST   /admin/api/connections/{slug}/test   — GET a path with the stored key
  - POST   /admin/api/connections/import        — copy APIs over from the Base44 app
"""
import asyncio
import html
import logging
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse

from src.admin_auth import check_csrf, csrf_token, current_admin, login_redirect, unauthorized_json
from src.bridge import BridgeError, verify_request
from src.bridge_routes import complete_approved, complete_denied
from src.clients import get_client, get_connection_store
from src.config import VERSION
from src.connection_store import InvalidConnection, public_view

logger = logging.getLogger("mcp_server.admin_routes")

_UI_FILE = Path(__file__).resolve().parent.parent / "admin_ui" / "index.html"
_WRITE_HEADER = "x-nexus-admin"

_APPROVE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nexus — Approve</title>
<style>
body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #0f172a; color: #e2e8f0;
       display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }}
.card {{ background: #1e293b; border: 1px solid #334155; border-radius: 16px; padding: 2rem; max-width: 440px; width: 100%; }}
h1 {{ font-size: 1.3rem; margin: 0 0 .75rem; }}
p {{ color: #cbd5e1; font-size: .95rem; }}
.who {{ color: #94a3b8; font-size: .8rem; }}
.row {{ display: flex; gap: .75rem; margin-top: 1.5rem; }}
button {{ flex: 1; padding: .7rem; border: 0; border-radius: 8px; font-size: 1rem; font-weight: 600; cursor: pointer; }}
.ok {{ background: #3b82f6; color: #fff; }} .no {{ background: #334155; color: #e2e8f0; }}
</style></head>
<body><div class="card">
<h1>Approve this?</h1>
<p>{purpose}</p>
<p class="who">Signed in as {email}</p>
<form method="POST" action="/admin/approve">
  <input type="hidden" name="request" value="{request}">
  <input type="hidden" name="csrf" value="{csrf}">
  <div class="row">
    <button class="no" type="submit" name="decision" value="deny">Deny</button>
    <button class="ok" type="submit" name="decision" value="approve">Approve</button>
  </div>
</form>
</div></body></html>"""


def _refused(message: str, status_code: int) -> HTMLResponse:
    return HTMLResponse(
        f"<!DOCTYPE html><meta charset='utf-8'><title>Nexus</title>"
        f"<p style='font-family:sans-serif;padding:2rem'>{html.escape(message)}</p>",
        status_code=status_code,
    )


def _off() -> HTMLResponse:
    return _refused("The admin pages are off on this server (ADMIN_EMAILS is not set).", 404)


# ── Pages ──

async def admin_page(request: Request):
    s = request.app.state.settings
    if not s.admin_enabled:
        return _off()
    if current_admin(request) is None:
        return login_redirect(request)
    return HTMLResponse(_UI_FILE.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


async def approve(request: Request):
    s = request.app.state.settings
    if not s.admin_enabled:
        return _off()
    admin = current_admin(request)
    if admin is None:
        return login_redirect(request)

    if request.method == "GET":
        req = request.query_params.get("request", "")
        try:
            verify_request(req, s.JWT_SIGNING_KEY)
        except BridgeError:
            return _refused("This approval link is invalid or has expired. Please start again.", 400)
        purpose = request.query_params.get("purpose", "") or "Approve this request to Nexus."
        return HTMLResponse(
            _APPROVE.format(purpose=html.escape(purpose[:300]), email=html.escape(admin["email"]),
                            request=html.escape(req, quote=True), csrf=csrf_token(s, admin)),
            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
        )

    form = await request.form()
    if not check_csrf(s, admin, str(form.get("csrf", ""))):
        return _refused("This approval form expired. Please start again.", 400)
    try:
        claims = verify_request(str(form.get("request", "")), s.JWT_SIGNING_KEY)
    except BridgeError:
        return _refused("This approval link is invalid or has expired. Please start again.", 400)

    if form.get("decision") != "approve":
        logger.info("Admin %s denied %s", admin["email"], claims.get("kind"))
        return complete_denied(claims)

    logger.info("Admin %s approved %s", admin["email"], claims.get("kind"))
    try:
        return await complete_approved(request, claims, owner=admin["email"])
    except BridgeError:
        return _refused("This approval link is invalid or has expired. Please start again.", 400)


# ── JSON API ──

def _guard(request: Request, write: bool = False):
    """The signed-in owner, or the response to send instead."""
    s = request.app.state.settings
    if not s.admin_enabled:
        return None, JSONResponse({"error": "admin_off"}, status_code=404)
    admin = current_admin(request)
    if admin is None:
        return None, unauthorized_json()
    # A custom header cannot be sent cross-site without a CORS preflight, which
    # this server never answers: a forged form post from another site fails here.
    if write and request.headers.get(_WRITE_HEADER) != "1":
        return None, JSONResponse({"error": "missing_header"}, status_code=403)
    return admin, None


def _store_or_error():
    store = get_connection_store()
    if store is None:
        return None, JSONResponse({"error": "store_off"}, status_code=404)
    return store, None


async def api_me(request: Request):
    admin, err = _guard(request)
    if err:
        return err
    return JSONResponse({"email": admin["email"], "name": admin["name"]})


async def api_overview(request: Request):
    admin, err = _guard(request)
    if err:
        return err
    from src.status import get_all_provider_status  # heavy import, only when asked

    s = request.app.state.settings
    try:
        status = await get_all_provider_status(s)
    except Exception as e:
        logger.exception("Provider status failed")
        status = {"error": str(e)[:300]}
    return JSONResponse({
        "health": {"status": "ok", "version": VERSION},
        "mcp_url": f"{s.MCP_BASE_URL.rstrip('/')}/mcp",
        "base44_fallback": s.base44_enabled,
        "status": status,
    })


async def api_connections(request: Request):
    """GET: list. POST: create or update by slug ({..., secret} — blank keeps the stored key)."""
    admin, err = _guard(request, write=request.method != "GET")
    if err:
        return err
    store, err = _store_or_error()
    if err:
        return err

    if request.method == "GET":
        rows = [public_view(r) for r in await asyncio.to_thread(store.list)]
        have = {r["slug"] for r in rows}
        base44 = []
        if request.app.state.settings.base44_enabled:
            try:
                base44 = [public_view(c, source="base44") for c in
                          await get_client("custom").list_base44_connections() if c["slug"] not in have]
            except Exception as e:
                logger.warning("Base44 API list unavailable: %s", e)
        return JSONResponse({"connections": rows + base44})

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "Send JSON."}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "Send a JSON object."}, status_code=400)
    try:
        row = await asyncio.to_thread(store.save, body, str(body.get("secret") or "").strip() or None)
    except InvalidConnection as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    logger.info("Admin %s saved API %s", admin["email"], row["slug"])
    return JSONResponse({"connection": public_view(row)})


async def api_connection_delete(request: Request):
    admin, err = _guard(request, write=True)
    if err:
        return err
    store, err = _store_or_error()
    if err:
        return err
    slug = request.path_params["slug"]
    if not await asyncio.to_thread(store.delete, slug):
        return JSONResponse({"error": "not_found"}, status_code=404)
    logger.info("Admin %s deleted API %s", admin["email"], slug)
    return JSONResponse({"deleted": slug})


async def api_connection_test(request: Request):
    """GET one path on the API with its stored key; returns the status and the start of the body."""
    admin, err = _guard(request, write=True)
    if err:
        return err
    store, err = _store_or_error()
    if err:
        return err
    conn = await asyncio.to_thread(store.get, request.path_params["slug"])
    if conn is None:
        return JSONResponse({"error": "not_found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:
        body = {}
    path = str((body or {}).get("path") or "/").strip() or "/"
    if not path.startswith("/"):
        path = "/" + path

    import httpx

    client = get_client("custom")
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as http:
            resp = await http.get(f"{conn['base_url'].rstrip('/')}{path}", headers=client._auth_headers(conn))
        return JSONResponse({"status": resp.status_code, "body": resp.text[:500]})
    except Exception as e:
        return JSONResponse({"status": None, "error": str(e)[:300]})


async def api_connection_import(request: Request):
    """Copy every API from the Base44 app that the table does not have yet, keys included."""
    admin, err = _guard(request, write=True)
    if err:
        return err
    store, err = _store_or_error()
    if err:
        return err
    if not request.app.state.settings.base44_enabled:
        return JSONResponse({"error": "Base44 is not configured on this server."}, status_code=400)
    try:
        legacy = await get_client("custom").list_base44_connections()
    except Exception as e:
        return JSONResponse({"error": f"Could not read the Base44 app: {str(e)[:200]}"}, status_code=502)

    have = {r["slug"] for r in await asyncio.to_thread(store.list)}
    imported, skipped = [], []
    for c in legacy:
        if c["slug"] in have:
            skipped.append(c["slug"])
            continue
        try:
            await asyncio.to_thread(store.save, {**c, "enabled": True}, c.get("secret") or None)
            imported.append(c["slug"])
        except InvalidConnection as e:
            skipped.append(f"{c['slug']} ({e})")
    logger.info("Admin %s imported APIs from Base44: %s", admin["email"], imported)
    return JSONResponse({"imported": imported, "skipped": skipped})
