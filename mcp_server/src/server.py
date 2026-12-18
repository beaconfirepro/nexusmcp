"""
Main server module — ties everything together.

Creates the FastMCP ASGI app, wraps it with Starlette to add:
  - GET /health: lightweight, UNAUTHENTICATED health check (no outbound calls)
  - GET /status: live provider status, protected by STATUS_TOKEN (separate read-only token)
  - OAuth 2.1 Authorization Server: /authorize, /token, /register, /.well-known/*
  - /admin/*: the owner's admin pages, behind Microsoft sign-in (src/admin_*.py)
  - OAuthBearerAuthMiddleware: validates JWT access tokens on /mcp

The MCP endpoint is at /mcp, protected by OAuth 2.1 JWT access tokens.
OAuth endpoints (/authorize, /token, /register, /.well-known/*) are open.
GET /status is protected by STATUS_TOKEN — it can never invoke MCP tools.

Identity separation (critical):
  - Managed identity (AZURE_CLIENT_ID) → Azure Table Storage ONLY
  - OAuth JWT access token → who may call /mcp
  - Status token → read-only provider status (cannot invoke MCP tools)
  - Outbound OAuth → how the server talks to providers (separate from all above)
"""
import logging

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from src.auth import OAuthBearerAuthMiddleware
from src.clients import init_clients
from src.config import VERSION, load_settings
from src.mcp_instance import mcp
from src.oauth_routes import (
    authorization_server_metadata,
    protected_resource_metadata,
    register as oauth_register,
    authorize,
    token as oauth_token,
)
from src.connect_routes import connect_microsoft, connect_microsoft_callback
from src.google_connect_routes import connect_google, connect_google_callback
from src.account_routes import add_helm_key, connect_qbo, connect_qbo_callback, remove_account
from src.bridge_routes import authorize_bridge
from src import admin_auth, admin_routes
from src.status import get_all_provider_status

logger = logging.getLogger("mcp_server")

# ── Load config + init clients at startup (fail fast if env vars missing) ──
settings = load_settings()
init_clients(settings)
logger.info("Settings loaded and provider clients initialized.")

# ── Import tool modules to register their @mcp.tool() decorators ──
# Each module imports mcp from src.mcp_instance and registers tools at import time.
import tools.connecteam  # noqa: F401, E402
import tools.qbo  # noqa: F401, E402
import tools.hubspot  # noqa: F401, E402
import tools.helm  # noqa: F401, E402
import tools.custom  # noqa: F401, E402
import tools.graph  # noqa: F401, E402
import tools.google  # noqa: F401, E402
import tools.diagnostics  # noqa: F401, E402

# ── Get the FastMCP streamable HTTP ASGI app ──
# stateless_http=True is set in mcp_instance.py — no session state between requests.
# http_app() is the newer method; streamable_http_app() is the older name (deprecated in later v1.x).
# https://py.sdk.modelcontextprotocol.io/server/
try:
    mcp_app = mcp.http_app()
except AttributeError:
    mcp_app = mcp.streamable_http_app()

# ── CORS headers for /status (the status page is a different origin) ──
_STATUS_CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, OPTIONS",
    "Access-Control-Allow-Headers": "Authorization",
}


# ── Health check endpoint (UNAUTHENTICATED, no outbound calls) ──
async def health(request):
    """Lightweight liveness probe — returns 200 as soon as process is up + config loaded.
    Does NOT make any outbound provider calls (that would be slow, burn rate limits,
    trigger token refreshes, and misbehave under scale-to-zero).
    https://learn.microsoft.com/en-us/azure/container-apps/health-probes
    """
    return JSONResponse({"status": "ok", "version": VERSION})


# ── Provider status endpoint (requires STATUS_TOKEN, checked by middleware) ──
async def status(request):
    """Live provider status — configuration, seeding, reachability, scopes, expiry.
    Protected by STATUS_TOKEN (separate from INBOUND_TOKEN). Never leaks secrets.
    """
    if request.method == "OPTIONS":
        return JSONResponse({}, status_code=204, headers=_STATUS_CORS)
    result = await get_all_provider_status(settings)
    return JSONResponse(result, headers=_STATUS_CORS)


# ── Build the outer Starlette app with auth middleware ──
# MCP app is mounted at / — it handles its own routing at /mcp internally.
# /health and /status are defined before the mount so they're matched first.
app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/status", status, methods=["GET", "OPTIONS"]),
        Route("/.well-known/oauth-authorization-server", authorization_server_metadata, methods=["GET"]),
        Route("/.well-known/oauth-protected-resource", protected_resource_metadata, methods=["GET"]),
        Route("/register", oauth_register, methods=["POST"]),
        Route("/authorize", authorize, methods=["GET"]),
        Route("/authorize/bridge", authorize_bridge, methods=["GET"]),
        Route("/token", oauth_token, methods=["POST"]),
        Route("/connect/microsoft", connect_microsoft, methods=["GET", "POST"]),
        Route("/connect/microsoft/callback", connect_microsoft_callback, methods=["GET"]),
        Route("/connect/qbo", connect_qbo, methods=["GET", "POST"]),
        Route("/connect/qbo/callback", connect_qbo_callback, methods=["GET"]),
        Route("/connect/google", connect_google, methods=["GET", "POST"]),
        Route("/connect/google/callback", connect_google_callback, methods=["GET"]),
        Route("/accounts/helm-key", add_helm_key, methods=["GET", "POST"]),
        Route("/accounts/remove", remove_account, methods=["GET"]),
        # Admin pages (replace the Base44 web app; on when ADMIN_EMAILS is set)
        Route("/admin", admin_routes.admin_page, methods=["GET"]),
        Route("/admin/", admin_routes.admin_page, methods=["GET"]),
        Route("/admin/login", admin_auth.login, methods=["GET"]),
        Route("/admin/auth/callback", admin_auth.callback, methods=["GET"]),
        Route("/admin/logout", admin_auth.logout, methods=["GET", "POST"]),
        Route("/admin/signed-out", admin_auth.signed_out, methods=["GET"]),
        Route("/admin/approve", admin_routes.approve, methods=["GET", "POST"]),
        Route("/admin/api/me", admin_routes.api_me, methods=["GET"]),
        Route("/admin/api/overview", admin_routes.api_overview, methods=["GET"]),
        Route("/admin/api/connections", admin_routes.api_connections, methods=["GET", "POST"]),
        Route("/admin/api/connections/import", admin_routes.api_connection_import, methods=["POST"]),
        Route("/admin/api/connections/{slug}", admin_routes.api_connection_delete, methods=["DELETE"]),
        Route("/admin/api/connections/{slug}/test", admin_routes.api_connection_test, methods=["POST"]),
        Mount("/", app=mcp_app),
    ],
    lifespan=mcp_app.router.lifespan_context,
    middleware=[
        Middleware(
            OAuthBearerAuthMiddleware,
            status_token=settings.STATUS_TOKEN,
            jwt_signing_key=settings.JWT_SIGNING_KEY,
            issuer=settings.MCP_BASE_URL.rstrip("/"),
            audience=f"{settings.MCP_BASE_URL.rstrip('/')}/mcp",
        ),
    ],
)

app.state.settings = settings

logger.info(
    "MCP server ready. MCP: /mcp (OAuth) | Health: /health | Status: /status | OAuth: /authorize /token /register"
    " | Admin: %s", "/admin (Microsoft sign-in)" if settings.admin_enabled else "off (Base44 web app)",
)