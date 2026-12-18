"""
Owner sign-in for this server's admin pages — Microsoft (Entra ID) OpenID Connect.
Replaces Base44's sign-in. On only when ADMIN_EMAILS is set.

Uses the Entra app registration the server already has for Microsoft Graph
(GRAPH_CLIENT_ID / GRAPH_CLIENT_SECRET / TENANT_ID), with one more redirect URI:
  <MCP_BASE_URL>/admin/auth/callback
Only accounts in that tenant whose sign-in name or email is in ADMIN_EMAILS get a
session. Multi-factor sign-in comes from the tenant's own Microsoft 365 policy.

Endpoints:
  - GET /admin/login           — start Microsoft sign-in (?next=/admin/...)
  - GET /admin/auth/callback   — finish it, set the session cookie
  - GET /admin/logout          — clear the session cookie

The session is a short JWT in an HttpOnly cookie, signed with JWT_SIGNING_KEY
under its own audience, so it can never pass as an MCP access token.
"""
import base64
import hashlib
import hmac
import html
import logging
import secrets
import time
import urllib.parse

import jwt
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

logger = logging.getLogger("mcp_server.admin_auth")

SESSION_COOKIE = "nexus_admin"
SESSION_TTL = 8 * 3600
_SESSION_AUD = "nexus-admin-session"
_LOGIN_COOKIE = "nexus_admin_login"
_LOGIN_TTL = 600
_LOGIN_AUD = "nexus-admin-login"
_SCOPE = "openid profile email"


def _base(settings) -> str:
    return settings.MCP_BASE_URL.rstrip("/")


def redirect_uri(settings) -> str:
    return f"{_base(settings)}/admin/auth/callback"


def _secure(settings) -> bool:
    return _base(settings).startswith("https://")


def _safe_next(value: str | None) -> str:
    """Only send the owner back to an admin page on this server (no open redirect)."""
    if value and value.startswith("/admin") and not value.startswith("//") and "\\" not in value:
        return value
    return "/admin/"


def _page(title: str, message: str, status_code: int) -> HTMLResponse:
    return HTMLResponse(
        "<!DOCTYPE html><meta charset='utf-8'><title>Nexus</title>"
        "<body style='font-family:sans-serif;padding:2rem;max-width:36rem'>"
        f"<h1 style='font-size:1.3rem'>{html.escape(title)}</h1><p>{html.escape(message)}</p>"
        "<p><a href='/admin/login'>Sign in again</a></p></body>",
        status_code=status_code,
    )


# ── Session ──

def issue_session(settings, email: str, name: str = "") -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": email, "name": name, "aud": _SESSION_AUD, "iat": now, "exp": now + SESSION_TTL,
         "jti": secrets.token_urlsafe(12)},
        settings.JWT_SIGNING_KEY, algorithm="HS256",
    )


def current_admin(request: Request) -> dict | None:
    """The signed-in owner ({email, name}), or None. Re-checks ADMIN_EMAILS on every
    request, so removing someone from the list ends their session at once."""
    s = request.app.state.settings
    if not s.admin_enabled:
        return None
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token:
        return None
    try:
        claims = jwt.decode(token, s.JWT_SIGNING_KEY, algorithms=["HS256"], audience=_SESSION_AUD)
    except jwt.PyJWTError:
        return None
    email = str(claims.get("sub", "")).lower()
    if email not in s.ADMIN_EMAILS:
        return None
    return {"email": email, "name": claims.get("name", ""), "jti": claims.get("jti", "")}


def csrf_token(settings, admin: dict) -> str:
    """Ties a form post to this session (double protection beside SameSite=Lax)."""
    msg = f"csrf:{admin['email']}:{admin['jti']}".encode()
    return hmac.new(settings.JWT_SIGNING_KEY.encode(), msg, hashlib.sha256).hexdigest()


def check_csrf(settings, admin: dict, value: str) -> bool:
    return hmac.compare_digest(csrf_token(settings, admin), value or "")


def login_redirect(request: Request) -> RedirectResponse:
    """Send a browser that is not signed in to Microsoft sign-in, then back here."""
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/admin/login?{urllib.parse.urlencode({'next': target})}", status_code=302)


def unauthorized_json() -> JSONResponse:
    return JSONResponse({"error": "sign_in_required"}, status_code=401)


# ── Microsoft sign-in ──

def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def login(request: Request):
    s = request.app.state.settings
    if not s.admin_enabled:
        return _page("Admin pages are off", "Set ADMIN_EMAILS on the server to turn them on.", 404)

    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    nonce = secrets.token_urlsafe(16)
    params = urllib.parse.urlencode({
        "client_id": s.GRAPH_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": redirect_uri(s),
        "response_mode": "query",
        "scope": _SCOPE,
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    })
    now = int(time.time())
    cookie = jwt.encode(
        {"state": state, "nonce": nonce, "verifier": verifier,
         "next": _safe_next(request.query_params.get("next")),
         "aud": _LOGIN_AUD, "exp": now + _LOGIN_TTL},
        s.JWT_SIGNING_KEY, algorithm="HS256",
    )
    resp = RedirectResponse(f"{s.graph_auth_url}?{params}", status_code=302)
    resp.set_cookie(_LOGIN_COOKIE, cookie, max_age=_LOGIN_TTL, httponly=True,
                    samesite="lax", secure=_secure(s), path="/admin")
    return resp


async def exchange_code(settings, code: str, verifier: str) -> dict:
    """Swap the authorization code for tokens at Microsoft's token endpoint."""
    import httpx  # imported here so tests can run without it

    async with httpx.AsyncClient(timeout=30) as http:
        resp = await http.post(settings.graph_token_url, data={
            "grant_type": "authorization_code",
            "client_id": settings.GRAPH_CLIENT_ID,
            "client_secret": settings.GRAPH_CLIENT_SECRET,
            "code": code,
            "redirect_uri": redirect_uri(settings),
            "code_verifier": verifier,
            "scope": _SCOPE,
        })
    if resp.status_code != 200:
        logger.error("Admin sign-in token exchange failed: %s", resp.status_code)
        raise ValueError(f"token exchange failed ({resp.status_code})")
    return resp.json()


def id_token_claims(settings, id_token: str, nonce: str) -> dict:
    """Check the ID token's claims.

    The token comes straight from Microsoft's token endpoint over TLS, in exchange
    for this app's client secret, so its signature check may be skipped (OpenID
    Connect Core 1.0, section 3.1.3.7, rule 6). Audience, tenant, issuer, nonce
    and expiry are still checked here."""
    claims = jwt.decode(id_token, options={"verify_signature": False})
    now = time.time()
    if claims.get("aud") != settings.GRAPH_CLIENT_ID:
        raise ValueError("ID token is for another app")
    if claims.get("tid") != settings.TENANT_ID:
        raise ValueError("ID token is from another tenant")
    if claims.get("iss") != f"https://login.microsoftonline.com/{settings.TENANT_ID}/v2.0":
        raise ValueError("ID token has an unexpected issuer")
    if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        raise ValueError("ID token nonce does not match")
    if float(claims.get("exp", 0)) < now - 60:
        raise ValueError("ID token has expired")
    return claims


async def callback(request: Request):
    s = request.app.state.settings
    if not s.admin_enabled:
        return _page("Admin pages are off", "Set ADMIN_EMAILS on the server to turn them on.", 404)
    q = request.query_params

    if q.get("error"):
        logger.warning("Admin sign-in refused by Microsoft: %s", q.get("error"))
        return _page("Sign-in did not finish", f"Microsoft said: {q.get('error_description', q['error'])[:300]}", 400)

    try:
        ctx = jwt.decode(request.cookies.get(_LOGIN_COOKIE, ""), s.JWT_SIGNING_KEY,
                         algorithms=["HS256"], audience=_LOGIN_AUD)
    except jwt.PyJWTError:
        return _page("Sign-in expired", "Your sign-in took too long or started in another browser.", 400)
    if not q.get("code") or not secrets.compare_digest(q.get("state", ""), ctx["state"]):
        return _page("Sign-in did not finish", "The sign-in response did not match. Please try again.", 400)

    try:
        tokens = await exchange_code(s, q["code"], ctx["verifier"])
        claims = id_token_claims(s, tokens.get("id_token", ""), ctx["nonce"])
    except Exception as e:
        logger.warning("Admin sign-in refused: %s", e)
        return _page("Sign-in did not finish", "Microsoft's answer could not be checked. Please try again.", 400)

    email = str(claims.get("preferred_username") or claims.get("email") or "").lower()
    if email not in s.ADMIN_EMAILS:
        logger.warning("Admin sign-in refused for %s: not in ADMIN_EMAILS", email or "(no email)")
        return _page("No access", f"{email or 'This account'} is not an owner of this Nexus server.", 403)

    logger.info("Admin signed in: %s", email)
    resp = RedirectResponse(ctx["next"], status_code=302)
    resp.set_cookie(SESSION_COOKIE, issue_session(s, email, str(claims.get("name", ""))),
                    max_age=SESSION_TTL, httponly=True, samesite="lax", secure=_secure(s), path="/")
    resp.delete_cookie(_LOGIN_COOKIE, path="/admin")
    return resp


async def logout(request: Request):
    resp = RedirectResponse("/admin/signed-out", status_code=302)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


async def signed_out(request: Request):
    return HTMLResponse(
        "<!DOCTYPE html><meta charset='utf-8'><title>Nexus</title>"
        "<body style='font-family:sans-serif;padding:2rem'><p>You are signed out of Nexus.</p>"
        "<p><a href='/admin/login'>Sign in</a></p></body>"
    )
