"""
Browser-based Google account connection — lets the owner add Gmail + Google
Calendar logins (aliases) without running scripts/seed_oauth.py locally.

Endpoints:
  - GET  /connect/google            — form: alias (or ?alias=, from the web app's
                                      "Add an account" button, which skips the form)
  - POST /connect/google            — check alias, send the owner to sign in on the Nexus web app
  - (via /authorize/bridge)         — approved: redirect to Google sign-in
  - GET  /connect/google/callback   — exchange code, store refresh token under the alias

Gated by the owner's sign-in on the Nexus web app (same as /authorize, see
src/bridge.py). The server is stateless, so the PKCE verifier and state travel
in a short-lived signed, HttpOnly cookie.

Requires this redirect URI on the Google OAuth client:
  <MCP_BASE_URL>/connect/google/callback

access_type=offline and prompt=consent are always sent so Google returns a
refresh token even when the account has granted these scopes before.
https://developers.google.com/identity/protocols/oauth2/web-server
"""
import base64
import hashlib
import html
import logging
import re
import secrets
import time
import urllib.parse

import httpx
import jwt
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse

from src.bridge import redirect_to_sign_in
from src.clients import get_oauth_config, get_token_store
from src.connect_routes import _base, _page

logger = logging.getLogger("mcp_server.google_connect_routes")

_COOKIE = "g_connect"
_COOKIE_PATH = "/connect/google"
_COOKIE_TTL = 600
_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

_FORM = """<h1>🔗 Connect Google account</h1>
<p class="sub">Adds Gmail + Google Calendar for one Google account. Pick the alias you will pass
as <code>account</code> (e.g. <code>google:work2</code>), then sign in with that account.</p>
<form method="POST" action="{action}">
  <label for="alias">Alias</label>
  <input type="text" id="alias" name="alias" value="{alias}" placeholder="work2" pattern="[a-z0-9][a-z0-9_-]{{0,31}}" required />
  <button type="submit">Sign in to Nexus, then Google</button>
</form>
{error}"""


def _redirect_uri(request: Request) -> str:
    return f"{_base(request)}/connect/google/callback"


def _form(request: Request, alias: str = "", error: str = "", status_code: int = 200) -> HTMLResponse:
    err = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return _page(
        _FORM.format(action=f"{_base(request)}/connect/google", alias=html.escape(alias), error=err),
        status_code,
        title="NexusMCP — Connect Google Account",
    )


async def connect_google(request: Request):
    s = request.app.state.settings

    # The web app's "Add an account" button sends the alias in the link (?alias=);
    # without one, show the form.
    if request.method == "GET":
        alias = request.query_params.get("alias", "").strip().lower()
        if not alias:
            return _form(request)
    else:
        form = await request.form()
        alias = str(form.get("alias", "")).strip().lower()
    if not _ALIAS_RE.match(alias):
        return _form(request, alias, "Alias must be 1-32 chars: lowercase letters, digits, '-' or '_'.", 400)

    return redirect_to_sign_in(
        s, {"kind": "connect_google", "alias": alias},
        purpose=f"Connect a Google account (Gmail + Calendar) to Nexus as google:{alias}",
    )


def start_google_sign_in(request: Request, alias: str) -> RedirectResponse:
    """The owner approved on the Nexus web app: go on to Google sign-in."""
    s = request.app.state.settings
    code_verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(16)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode()).digest()
    ).decode().rstrip("=")

    cfg = get_oauth_config("google")
    params = urllib.parse.urlencode({
        "client_id": s.GOOGLE_CLIENT_ID,
        "scope": cfg.scope,
        "redirect_uri": _redirect_uri(request),
        "response_type": "code",
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    })

    cookie = jwt.encode(
        {"alias": alias, "v": code_verifier, "state": state, "exp": int(time.time()) + _COOKIE_TTL},
        s.JWT_SIGNING_KEY, algorithm="HS256",
    )
    resp = RedirectResponse(f"{s.google_auth_url}?{params}", status_code=302)
    resp.set_cookie(
        _COOKIE, cookie, max_age=_COOKIE_TTL, httponly=True, samesite="lax",
        secure=_base(request).startswith("https://"), path=_COOKIE_PATH,
    )
    return resp


async def connect_google_callback(request: Request):
    s = request.app.state.settings
    q = request.query_params

    if q.get("error"):
        msg = f"{q.get('error')}: {q.get('error_description', '')}"
        return _form(request, error=f"Google sign-in failed — {msg[:300]}", status_code=400)

    try:
        ctx = jwt.decode(request.cookies.get(_COOKIE, ""), s.JWT_SIGNING_KEY, algorithms=["HS256"])
    except Exception:
        return _form(request, error="Your session expired. Please start again.", status_code=400)

    if not q.get("code") or not secrets.compare_digest(q.get("state", ""), ctx["state"]):
        return _form(request, error="Invalid sign-in response (state mismatch). Please start again.", status_code=400)

    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.post(s.google_token_url, data={
            "client_id": s.GOOGLE_CLIENT_ID,
            "client_secret": s.GOOGLE_CLIENT_SECRET,
            "grant_type": "authorization_code",
            "code": q["code"],
            "redirect_uri": _redirect_uri(request),
            "code_verifier": ctx["v"],
        })
        if resp.status_code != 200:
            logger.error("Google token exchange failed: %s %s", resp.status_code, resp.text[:300])
            return _form(
                request,
                error=(
                    f"Token exchange failed ({resp.status_code}). Check that "
                    f"{_redirect_uri(request)} is an authorized redirect URI on the Google OAuth client."
                ),
                status_code=502,
            )
        tok = resp.json()
        if not tok.get("refresh_token"):
            return _form(
                request,
                error="No refresh token returned. Remove this app's access at myaccount.google.com/permissions and try again.",
                status_code=502,
            )

        who = ""
        me = await http.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            headers={"Authorization": f"Bearer {tok['access_token']}"},
        )
        if me.status_code == 200:
            who = me.json().get("email") or ""

    alias = ctx["alias"]
    store = get_token_store()
    store.save_token("google", alias, tok["refresh_token"], tok.get("access_token"), tok.get("expires_in"))
    logger.info("Connected google:%s via browser (%s)", alias, who or "unknown user")

    aliases = ", ".join(f"<code>google:{html.escape(a)}</code>" for a in sorted(store.list_aliases("google")))
    resp = _page(
        f'<h1>✅ Connected</h1><p class="ok">{html.escape(who or "Account")} is now '
        f'<code>google:{html.escape(alias)}</code> — Gmail and Google Calendar.</p>'
        f'<p class="sub">All Google accounts: {aliases}</p>'
        f'<a href="{_base(request)}/connect/google">Connect another account</a>',
        title="NexusMCP — Connect Google Account",
    )
    resp.delete_cookie(_COOKIE, path=_COOKIE_PATH)
    return resp