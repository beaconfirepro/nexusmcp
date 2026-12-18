"""
Azure Table Storage for the custom APIs an owner adds on the admin APIs page
("Add an API"). Replaces the Base44 app's ApiConnection entity.

Same storage account and managed identity as the token store (src/token_store.py),
in its own table (API_CONNECTIONS_TABLE, default "apiconnections").

Table schema:
  PartitionKey = "api"
  RowKey       = slug          (tool name, ^[a-z][a-z0-9_]{1,30}$)
  Fields:
    name, base_url, auth_type ("bearer" | "header" | "none"), header_name,
    secret, enabled (bool), description, updated_at

The secret is write-only: only the server's provider client reads it. The admin
API returns has_secret instead.
"""
import logging
import re
from datetime import datetime, timezone

logger = logging.getLogger("mcp_server.connection_store")

PARTITION = "api"
SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
AUTH_TYPES = ("bearer", "header", "none")
_FIELDS = ("name", "base_url", "auth_type", "header_name", "enabled", "description")


class InvalidConnection(ValueError):
    """A connection the store refuses to save."""


def validate(fields: dict) -> dict:
    """Clean and check one connection's fields. Raises InvalidConnection."""
    slug = str(fields.get("slug", "")).strip()
    name = str(fields.get("name", "")).strip()
    base_url = str(fields.get("base_url", "")).strip()
    auth_type = str(fields.get("auth_type") or "bearer").strip()
    header_name = str(fields.get("header_name") or "").strip()
    description = str(fields.get("description") or "").strip()
    enabled = fields.get("enabled", True)

    if not SLUG_RE.match(slug):
        raise InvalidConnection("Slug must be 2-31 chars: a lowercase letter, then lowercase letters, digits or '_'.")
    if not name or len(name) > 80:
        raise InvalidConnection("Name is required (80 characters or fewer).")
    if not base_url.startswith("https://") or len(base_url) > 300:
        raise InvalidConnection("Base URL must start with https://.")
    if auth_type not in AUTH_TYPES:
        raise InvalidConnection("Auth type must be bearer, header or none.")
    if auth_type == "header" and not re.match(r"^[A-Za-z0-9-]{1,60}$", header_name):
        raise InvalidConnection("Header name is required for header auth (letters, digits and '-').")
    if len(description) > 500:
        raise InvalidConnection("Description must be 500 characters or fewer.")
    return {
        "slug": slug,
        "name": name,
        "base_url": base_url.rstrip("/"),
        "auth_type": auth_type,
        "header_name": header_name if auth_type == "header" else "",
        "description": description,
        "enabled": bool(enabled),
    }


def _row(entity) -> dict:
    return {
        "slug": entity["RowKey"],
        **{k: entity.get(k) for k in _FIELDS},
        "secret": entity.get("secret") or "",
        "updated_at": entity.get("updated_at"),
    }


class ConnectionStore:
    """CRUD for custom API connections in Azure Table Storage."""

    def __init__(self, settings, table_client=None):
        self._settings = settings
        self._client = table_client

    def _get_client(self):
        if self._client is None:
            # Imported here so the module loads without the Azure SDK (tests).
            from azure.data.tables import TableClient
            from azure.identity import ManagedIdentityCredential

            self._client = TableClient(
                endpoint=f"https://{self._settings.TOKEN_STORE_ACCOUNT}.table.core.windows.net",
                table_name=self._settings.API_CONNECTIONS_TABLE,
                credential=ManagedIdentityCredential(client_id=self._settings.AZURE_CLIENT_ID),
            )
            try:
                self._client.create_table()
                logger.info("Created API connections table '%s'", self._settings.API_CONNECTIONS_TABLE)
            except Exception:
                pass  # already exists
        return self._client

    def list(self, enabled_only: bool = False) -> list[dict]:
        entities = self._get_client().query_entities(query_filter=f"PartitionKey eq '{PARTITION}'")
        rows = [_row(e) for e in entities]
        if enabled_only:
            rows = [r for r in rows if r.get("enabled") is not False]
        return sorted(rows, key=lambda r: r["slug"])

    def get(self, slug: str) -> dict | None:
        try:
            return _row(self._get_client().get_entity(partition_key=PARTITION, row_key=slug))
        except Exception:
            return None

    def save(self, fields: dict, secret: str | None = None) -> dict:
        """Create or update by slug. `secret` None or "" keeps the stored one."""
        clean = validate(fields)
        entity = {
            "PartitionKey": PARTITION,
            "RowKey": clean["slug"],
            **{k: clean[k] for k in _FIELDS},
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if secret:
            entity["secret"] = secret
        elif clean["auth_type"] == "none":
            entity["secret"] = ""
        # Merging keeps a stored secret the caller did not resend.
        self._get_client().upsert_entity(entity)  # default mode merges
        logger.info("Saved API connection %s", clean["slug"])
        return self.get(clean["slug"]) or {**clean, "secret": secret or ""}

    def delete(self, slug: str) -> bool:
        if self.get(slug) is None:
            return False
        self._get_client().delete_entity(partition_key=PARTITION, row_key=slug)
        logger.info("Deleted API connection %s", slug)
        return True


def public_view(row: dict, source: str = "nexus") -> dict:
    """What the admin page may see: everything but the secret."""
    return {
        "slug": row["slug"],
        "name": row.get("name") or row["slug"],
        "base_url": row.get("base_url") or "",
        "auth_type": row.get("auth_type") or "bearer",
        "header_name": row.get("header_name") or "",
        "description": row.get("description") or "",
        "enabled": row.get("enabled") is not False,
        "has_secret": bool(row.get("secret")),
        "source": source,
        "updated_at": row.get("updated_at"),
    }
