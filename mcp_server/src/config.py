"""
Central configuration. Reads ALL static secrets from environment
variables (12-factor). The app NEVER calls Key Vault SDK — Azure
Container Apps injects Key Vault secret values as env vars via
Key Vault-reference secrets resolved with the attached managed identity.

Env var contract (see .env.example for descriptions):
  STATUS_TOKEN, MCP_BASE_URL, JWT_SIGNING_KEY,
  ADMIN_EMAILS, API_CONNECTIONS_TABLE                       (admin pages on this server)
  NEXUS_APP_URL, NEXUS_BRIDGE_SECRET                        (legacy Base44 web app)
  CONNECTEAM_KEY, HUBSPOT_MAIN, HELM_API_KEY, HELM_BASE_URL,
  QBO_CLIENT_ID, QBO_CLIENT_SECRET, QBO_ENV,
  GRAPH_CLIENT_ID, GRAPH_CLIENT_SECRET, TENANT_ID,
  GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET,
  AZURE_CLIENT_ID, TOKEN_STORE_ACCOUNT, TOKEN_STORE_TABLE
"""
import os
from dataclasses import dataclass

VERSION = "1.0.0"

REQUIRED_ENV_VARS = [
    "STATUS_TOKEN",
    "MCP_BASE_URL",
    "JWT_SIGNING_KEY",
    "CONNECTEAM_KEY",
    "HUBSPOT_MAIN",
    "HELM_API_KEY",
    "HELM_BASE_URL",
    "QBO_CLIENT_ID",
    "QBO_CLIENT_SECRET",
    "QBO_ENV",
    "GRAPH_CLIENT_ID",
    "GRAPH_CLIENT_SECRET",
    "TENANT_ID",
    "GOOGLE_CLIENT_ID",
    "GOOGLE_CLIENT_SECRET",
    "AZURE_CLIENT_ID",
    "TOKEN_STORE_ACCOUNT",
]


@dataclass(frozen=True)
class Settings:
    # Inbound auth — OAuth 2.1 authorization server
    STATUS_TOKEN: str            # Read-only token for GET /status (separate from OAuth)
    MCP_BASE_URL: str            # Public base URL, e.g. https://multi-mcp.xxx.eastus.azurecontainerapps.io
    JWT_SIGNING_KEY: str         # HS256 signing key for JWT access tokens (also signs admin sessions)
    # Connecteam — https://developer.connecteam.com/docs/authentication-1
    CONNECTEAM_KEY: str
    # HubSpot — https://developers.hubspot.com/docs/api/private-apps
    HUBSPOT_MAIN: str
    # Helm Public API v1 — tenant API key (helm_...) and the Helm deploy it calls,
    # e.g. https://helm.beaconfire.co
    HELM_API_KEY: str
    HELM_BASE_URL: str
    # QuickBooks Online — https://developer.intuit.com/app/developer/qbo/docs/develop/authentication-and-authorization/oauth-2.0
    QBO_CLIENT_ID: str
    QBO_CLIENT_SECRET: str
    QBO_ENV: str  # "sandbox" | "production"
    # Microsoft Graph (delegated user OAuth)
    GRAPH_CLIENT_ID: str
    GRAPH_CLIENT_SECRET: str
    TENANT_ID: str
    # Google (delegated OAuth)
    GOOGLE_CLIENT_ID: str
    GOOGLE_CLIENT_SECRET: str
    # Azure Table Storage — managed identity (for token store ONLY)
    AZURE_CLIENT_ID: str
    TOKEN_STORE_ACCOUNT: str
    TOKEN_STORE_TABLE: str
    # Admin pages served by this server (src/admin_auth.py, src/admin_routes.py).
    # Owners sign in with Microsoft (the Graph app registration above) and must be
    # listed here. Set → sign-in, approvals and the API list live on this server.
    ADMIN_EMAILS: tuple[str, ...] = ()
    API_CONNECTIONS_TABLE: str = "apiconnections"
    # Legacy: the Nexus web app on Base44, e.g. https://nexus-beacon.base44.app.
    # Used for sign-in only while ADMIN_EMAILS is unset, and as a read-only
    # fallback for APIs not yet in API_CONNECTIONS_TABLE. Remove both once the
    # admin pages here are live.
    NEXUS_APP_URL: str = ""
    NEXUS_BRIDGE_SECRET: str = ""

    @property
    def admin_enabled(self) -> bool:
        """Sign-in and approvals happen on this server, not on Base44."""
        return bool(self.ADMIN_EMAILS)

    @property
    def base44_enabled(self) -> bool:
        return bool(self.NEXUS_APP_URL and self.NEXUS_BRIDGE_SECRET)

    @property
    def admin_url(self) -> str:
        """Where the owner manages accounts: this server's admin pages, else Base44."""
        if self.admin_enabled:
            return f"{self.MCP_BASE_URL.rstrip('/')}/admin/#accounts"
        return f"{self.NEXUS_APP_URL.rstrip('/')}/accounts"

    @property
    def qbo_base_url(self) -> str:
        if self.QBO_ENV == "production":
            return "https://quickbooks.api.intuit.com"
        return "https://sandbox-quickbooks.api.intuit.com"

    @property
    def qbo_token_url(self) -> str:
        return "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"

    @property
    def qbo_auth_url(self) -> str:
        return "https://appcenter.intuit.com/connect/oauth2"

    @property
    def graph_base_url(self) -> str:
        return "https://graph.microsoft.com/v1.0"

    @property
    def graph_token_url(self) -> str:
        return f"https://login.microsoftonline.com/{self.TENANT_ID}/oauth2/v2.0/token"

    @property
    def graph_auth_url(self) -> str:
        return f"https://login.microsoftonline.com/{self.TENANT_ID}/oauth2/v2.0/authorize"

    @property
    def google_token_url(self) -> str:
        return "https://oauth2.googleapis.com/token"

    @property
    def google_auth_url(self) -> str:
        return "https://accounts.google.com/o/oauth2/v2/auth"

    @property
    def gmail_base_url(self) -> str:
        return "https://gmail.googleapis.com/gmail/v1"

    @property
    def gcal_base_url(self) -> str:
        return "https://www.googleapis.com/calendar/v3"

    @property
    def connecteam_base_url(self) -> str:
        return "https://api.connecteam.com"

    @property
    def hubspot_base_url(self) -> str:
        return "https://api.hubapi.com"

    @property
    def helm_base_url(self) -> str:
        return f"{self.HELM_BASE_URL.rstrip('/')}/api/v1"


def load_settings() -> Settings:
    missing = [v for v in REQUIRED_ENV_VARS if not os.environ.get(v)]
    if missing:
        raise RuntimeError(
            f"Missing required environment variables: {', '.join(missing)}. "
            f"See .env.example for the full list and descriptions."
        )
    qbo_env = os.environ["QBO_ENV"]
    if qbo_env not in ("sandbox", "production"):
        raise RuntimeError(
            f"QBO_ENV must be 'sandbox' or 'production', got: {qbo_env!r}"
        )
    admin_emails = tuple(
        e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()
    )
    nexus_app_url = os.environ.get("NEXUS_APP_URL", "")
    nexus_bridge_secret = os.environ.get("NEXUS_BRIDGE_SECRET", "")
    if not admin_emails and not (nexus_app_url and nexus_bridge_secret):
        raise RuntimeError(
            "Set ADMIN_EMAILS (owners who may sign in to this server's admin pages), "
            "or NEXUS_APP_URL and NEXUS_BRIDGE_SECRET for the legacy Base44 web app."
        )
    return Settings(
        STATUS_TOKEN=os.environ["STATUS_TOKEN"],
        MCP_BASE_URL=os.environ["MCP_BASE_URL"],
        NEXUS_APP_URL=nexus_app_url,
        NEXUS_BRIDGE_SECRET=nexus_bridge_secret,
        ADMIN_EMAILS=admin_emails,
        API_CONNECTIONS_TABLE=os.environ.get("API_CONNECTIONS_TABLE", "apiconnections"),
        JWT_SIGNING_KEY=os.environ["JWT_SIGNING_KEY"],
        CONNECTEAM_KEY=os.environ["CONNECTEAM_KEY"],
        HUBSPOT_MAIN=os.environ["HUBSPOT_MAIN"],
        HELM_API_KEY=os.environ["HELM_API_KEY"],
        HELM_BASE_URL=os.environ["HELM_BASE_URL"],
        QBO_CLIENT_ID=os.environ["QBO_CLIENT_ID"],
        QBO_CLIENT_SECRET=os.environ["QBO_CLIENT_SECRET"],
        QBO_ENV=qbo_env,
        GRAPH_CLIENT_ID=os.environ["GRAPH_CLIENT_ID"],
        GRAPH_CLIENT_SECRET=os.environ["GRAPH_CLIENT_SECRET"],
        TENANT_ID=os.environ["TENANT_ID"],
        GOOGLE_CLIENT_ID=os.environ["GOOGLE_CLIENT_ID"],
        GOOGLE_CLIENT_SECRET=os.environ["GOOGLE_CLIENT_SECRET"],
        AZURE_CLIENT_ID=os.environ["AZURE_CLIENT_ID"],
        TOKEN_STORE_ACCOUNT=os.environ["TOKEN_STORE_ACCOUNT"],
        TOKEN_STORE_TABLE=os.environ.get("TOKEN_STORE_TABLE", "oauthtokens"),
    )