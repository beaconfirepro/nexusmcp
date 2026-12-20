"""
Azure Table Storage adapter for rotating OAuth refresh tokens.
This is the app's ONLY direct Azure-SDK access. Uses the user-assigned
managed identity (AZURE_CLIENT_ID) — NEVER used for Microsoft Graph calls.

Table schema:
  PartitionKey = provider  ("qbo" | "microsoft" | "google")
  RowKey        = alias     ("main", etc.)
  Fields:
    refresh_token     — current refresh token (rotated on every use for QBO)
    realm_id          — QuickBooks company realmId (QBO only)
    access_token      — cached access token (optional, in-memory TTL)
    expires_at        — ISO 8601 timestamp when access_token expires
    updated_at        — ISO 8601 timestamp of last refresh

References:
  https://learn.microsoft.com/en-us/azure/storage/tables/table-storage-overview
  https://learn.microsoft.com/en-us/python/api/overview/azure/data-tables-readme
"""
import logging
from datetime import datetime, timezone

from azure.data.tables import TableClient
from azure.identity import ManagedIdentityCredential

from src.config import Settings

logger = logging.getLogger("mcp_server.token_store")

# Access mode an admin assigns to an account. Read-only accounts refuse every
# mutating call server-side; accounts without a mode keep their old behaviour.
ACCESS_READ_ONLY = "read_only"
ACCESS_READ_WRITE = "read_write"
ACCESS_MODES = (ACCESS_READ_ONLY, ACCESS_READ_WRITE)
DEFAULT_ACCESS_MODE = ACCESS_READ_WRITE

# Names for connections that were seeded before accounts carried a name, so the
# original account reads as something meaningful instead of "main".
_LEGACY_NAMES = {
    ("qbo", "main"): "QuickBooks: DEV",
    ("helm", "main"): "Helm: server key",
}


def account_name(provider: str, alias: str, stored: str | None) -> str:
    """The name an account is shown and addressed by: its saved name, else the
    legacy label for a pre-named connection, else the alias."""
    return stored or _LEGACY_NAMES.get((provider, alias), alias)


class TokenStore:
    """Read+write rotating OAuth tokens from Azure Table Storage."""

    def __init__(self, settings: Settings):
        self._settings = settings
        # ManagedIdentityCredential with explicit client_id — the app's ONLY
        # use of the managed identity. NEVER used for Graph calls.
        # https://learn.microsoft.com/en-us/python/api/azure-identity/azure.identity.ManagedIdentityCredential
        self._credential = ManagedIdentityCredential(
            client_id=settings.AZURE_CLIENT_ID
        )
        self._client: TableClient | None = None

    def _get_client(self) -> TableClient:
        if self._client is None:
            endpoint = f"https://{self._settings.TOKEN_STORE_ACCOUNT}.table.core.windows.net"
            self._client = TableClient(
                endpoint=endpoint,
                table_name=self._settings.TOKEN_STORE_TABLE,
                credential=self._credential,
            )
            try:
                self._client.create_table()
                logger.info("Created token store table '%s'", self._settings.TOKEN_STORE_TABLE)
            except Exception:
                # Table already exists — expected on warm starts
                pass
        return self._client

    def get_token_record(self, provider: str, alias: str) -> dict | None:
        """Read a token record. Returns dict with refresh_token, realm_id, etc., or None."""
        try:
            entity = self._get_client().get_entity(
                partition_key=provider, row_key=alias
            )
            return dict(entity)
        except Exception:
            logger.warning("No token record found for %s:%s", provider, alias)
            return None

    def get_refresh_token(self, provider: str, alias: str) -> str | None:
        record = self.get_token_record(provider, alias)
        return record.get("refresh_token") if record else None

    def get_realm_id(self, provider: str, alias: str) -> str | None:
        record = self.get_token_record(provider, alias)
        return record.get("realm_id") if record else None

    def save_token(
        self,
        provider: str,
        alias: str,
        refresh_token: str,
        access_token: str | None = None,
        expires_in: int | None = None,
        realm_id: str | None = None,
        name: str | None = None,
        access_mode: str | None = None,
    ):
        """Persist a (possibly rotated) refresh token + cached access token.

        `name` and `access_mode` are the admin's label and permission for the
        account. The upsert merges, so a token refresh (which passes neither)
        never clears them."""
        now = datetime.now(timezone.utc).isoformat()
        entity = {
            "PartitionKey": provider,
            "RowKey": alias,
            "refresh_token": refresh_token,
            "updated_at": now,
        }
        if access_token:
            entity["access_token"] = access_token
        if expires_in:
            from datetime import timedelta
            expiry = (datetime.now(timezone.utc) + timedelta(seconds=expires_in - 60)).isoformat()
            entity["expires_at"] = expiry
        if realm_id:
            entity["realm_id"] = realm_id
        if name:
            entity["name"] = name
        if access_mode:
            entity["access_mode"] = access_mode

        self._get_client().upsert_entity(entity)
        logger.info("Persisted token for %s:%s", provider, alias)

    def save_api_key(
        self,
        provider: str,
        alias: str,
        api_key: str,
        name: str | None = None,
        access_mode: str | None = None,
        base_url: str | None = None,
    ):
        """Store a static API key as its own named account row (Helm keys).

        The key is write-only: no read path ever returns it to a browser or a
        tool response — only the provider client uses it."""
        entity = {
            "PartitionKey": provider,
            "RowKey": alias,
            "api_key": api_key,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if name:
            entity["name"] = name
        if access_mode:
            entity["access_mode"] = access_mode
        if base_url:
            entity["base_url"] = base_url

        self._get_client().upsert_entity(entity)
        logger.info("Stored API key for %s:%s", provider, alias)

    def get_api_key_record(self, provider: str, alias: str) -> dict | None:
        """The stored key row for a named account, or None."""
        record = self.get_token_record(provider, alias)
        return record if record and record.get("api_key") else None

    def get_cached_access_token(self, provider: str, alias: str) -> str | None:
        """Return a cached access token if still valid, else None."""
        record = self.get_token_record(provider, alias)
        if not record:
            return None
        access_token = record.get("access_token")
        expires_at_str = record.get("expires_at")
        if not access_token or not expires_at_str:
            return None
        try:
            expires_at = datetime.fromisoformat(expires_at_str)
            if datetime.now(timezone.utc) < expires_at:
                return access_token
        except (ValueError, TypeError):
            pass
        return None

    def list_aliases(self, provider: str) -> list[str]:
        """List all registered aliases for a provider."""
        try:
            entities = self._get_client().query_entities(
                query_filter=f"PartitionKey eq '{provider}'",
                select=["RowKey"],
            )
            return [e["RowKey"] for e in entities]
        except Exception:
            return []

    def list_accounts(self, provider: str) -> list[dict]:
        """Every account for a provider with its admin-assigned name and access mode."""
        try:
            entities = self._get_client().query_entities(
                query_filter=f"PartitionKey eq '{provider}'",
                select=["RowKey", "name", "access_mode", "realm_id"],
            )
            return [
                {
                    "alias": e["RowKey"],
                    "name": account_name(provider, e["RowKey"], e.get("name")),
                    "access_mode": e.get("access_mode") or DEFAULT_ACCESS_MODE,
                    "realm_id": e.get("realm_id"),
                }
                for e in entities
            ]
        except Exception:
            return []

    def delete_token(self, provider: str, alias: str) -> bool:
        """Remove an account's stored credentials. True when a record was deleted."""
        try:
            self._get_client().delete_entity(partition_key=provider, row_key=alias)
            return True
        except Exception:
            logger.warning("No token record to delete for %s:%s", provider, alias)
            return False