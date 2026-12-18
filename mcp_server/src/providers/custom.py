"""
Custom APIs — the ones an admin adds with "Add an API" on the admin APIs page.

Two sources, read per call so a connection added, changed or disabled takes
effect on the next tool call, with no redeploy:
  - This server's Azure table (src/connection_store.py), when ADMIN_EMAILS is set.
  - Legacy: the Base44 app's ApiConnection entity, through its backend function
    nexusApiConnections, authenticating with NEXUS_BRIDGE_SECRET:
      GET {NEXUS_APP_URL}/api/functions/nexusApiConnections
      -> { connections: [{ slug, name, base_url, auth_type, header_name, secret, description }] }
When both are set, the table wins and Base44 only fills in slugs the table does
not have yet, so nothing breaks while connections are moved over.
"""
import asyncio
import logging

from src.errors import ProviderError
from src.providers.base import BaseProviderClient

logger = logging.getLogger("mcp_server.providers.custom")


class CustomApiClient(BaseProviderClient):
    AUTH_HINT = ("The API rejected the key stored for this connection. Replace it on the APIs page of the "
                 "Nexus admin pages.")

    def __init__(self, app_url: str = "", bridge_secret: str = "", store=None):
        super().__init__("custom", f"{app_url.rstrip('/')}/api/functions" if app_url else "")
        self._app_url = app_url
        self._bridge_secret = bridge_secret
        self._store = store

    async def list_base44_connections(self) -> list[dict]:
        """The legacy list from the Base44 app (enabled connections, with secrets)."""
        if not (self._app_url and self._bridge_secret):
            return []
        result = await self.request(
            "GET", "/nexusApiConnections",
            headers={"Authorization": f"Bearer {self._bridge_secret}"},
        )
        return result["connections"]

    async def list_connections(self) -> list[dict]:
        if self._store is None:
            return await self.list_base44_connections()

        rows = await asyncio.to_thread(self._store.list, True)
        have = {r["slug"] for r in rows}
        if self._app_url and self._bridge_secret:
            try:
                rows += [c for c in await self.list_base44_connections() if c["slug"] not in have]
            except Exception as e:  # Base44 down or gone: the table still answers
                logger.warning("Base44 API list unavailable, using the table only: %s", e)
        return sorted(rows, key=lambda r: r["slug"])

    async def get_connection(self, slug: str) -> dict:
        connections = await self.list_connections()
        for conn in connections:
            if conn["slug"] == slug:
                return conn
        raise ProviderError(
            f"No enabled API connection '{slug}'. "
            f"Available: {', '.join(c['slug'] for c in connections) or '(none)'}.",
            provider="custom",
            hint="Add or enable it on the APIs page of the Nexus admin pages.",
        )

    @staticmethod
    def _auth_headers(conn: dict) -> dict:
        if conn["auth_type"] == "bearer":
            return {"Authorization": f"Bearer {conn['secret']}"}
        if conn["auth_type"] == "header":
            return {conn["header_name"]: conn["secret"]}
        return {}

    async def call(self, slug: str, method: str, path: str,
                   query: dict | None = None, body: dict | list | None = None) -> dict | list | str:
        """Call `path` on the connection's base URL with its stored auth."""
        conn = await self.get_connection(slug)
        return await self.request(
            method, path,
            full_url=f"{conn['base_url'].rstrip('/')}{path}",
            headers={"Content-Type": "application/json", **self._auth_headers(conn)},
            params=query,
            json_body=body,
        )
