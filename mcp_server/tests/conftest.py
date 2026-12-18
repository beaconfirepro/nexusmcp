"""
Test setup. Runs without the Azure SDK, httpx or a live server: when those
packages are missing, minimal stand-ins are installed so the modules import.
Run from mcp_server/:  python -m pytest tests
"""
import asyncio
import os
import sys
import types
from http.cookies import SimpleCookie

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _stub(name: str, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod


try:
    import httpx  # noqa: F401
except ImportError:
    class _NoHttp:
        def __init__(self, *a, **k):
            pass

        def __getattr__(self, name):
            raise RuntimeError("no network in tests")
    _stub("httpx", AsyncClient=_NoHttp, HTTPError=Exception, Response=object)

try:
    import azure.data.tables  # noqa: F401
    import azure.identity  # noqa: F401
except ImportError:
    _stub("azure")
    _stub("azure.data")
    _stub("azure.data.tables", TableClient=object)
    _stub("azure.identity", ManagedIdentityCredential=lambda **k: None)


class FakeTable:
    """In-memory stand-in for azure.data.tables.TableClient."""

    def __init__(self):
        self.rows = {}

    def query_entities(self, query_filter, select=None):
        pk = query_filter.split("'")[1]
        return [dict(e) for (p, _), e in self.rows.items() if p == pk]

    def get_entity(self, partition_key, row_key):
        if (partition_key, row_key) not in self.rows:
            raise KeyError(row_key)
        return dict(self.rows[(partition_key, row_key)])

    def upsert_entity(self, entity, mode=None):
        key = (entity["PartitionKey"], entity["RowKey"])
        merged = {**self.rows.get(key, {}), **entity}
        self.rows[key] = merged

    def delete_entity(self, partition_key, row_key):
        self.rows.pop((partition_key, row_key), None)


def make_settings(**over):
    from src.config import Settings
    base = dict(
        STATUS_TOKEN="status", MCP_BASE_URL="https://nexus.example.com", JWT_SIGNING_KEY="k" * 40,
        CONNECTEAM_KEY="c", HUBSPOT_MAIN="h", HELM_API_KEY="helm_x", HELM_BASE_URL="https://helm.example.com",
        QBO_CLIENT_ID="q", QBO_CLIENT_SECRET="qs", QBO_ENV="sandbox",
        GRAPH_CLIENT_ID="graph-client", GRAPH_CLIENT_SECRET="graph-secret", TENANT_ID="tenant-1",
        GOOGLE_CLIENT_ID="g", GOOGLE_CLIENT_SECRET="gs", AZURE_CLIENT_ID="mi", TOKEN_STORE_ACCOUNT="acct",
        TOKEN_STORE_TABLE="oauthtokens", ADMIN_EMAILS=("owner@example.com",),
    )
    base.update(over)
    return Settings(**base)


class Resp:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.body = body

    def header(self, name):
        name = name.lower().encode()
        for k, v in self.headers:
            if k.lower() == name:
                return v.decode()
        return None

    def cookies(self):
        jar = SimpleCookie()
        for k, v in self.headers:
            if k.lower() == b"set-cookie":
                jar.load(v.decode())
        return {k: m.value for k, m in jar.items()}

    def json(self):
        import json
        return json.loads(self.body)

    @property
    def text(self):
        return self.body.decode()


def call(app, method, path, *, headers=None, body=b"", cookies=None):
    """Send one request to an ASGI app (no httpx/TestClient needed)."""
    raw_path, _, query = path.partition("?")
    hdrs = [(b"host", b"nexus.example.com")]
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode(), v.encode()))
    if cookies:
        hdrs.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    if isinstance(body, str):
        body = body.encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
        "scheme": "https", "path": raw_path, "raw_path": raw_path.encode(), "query_string": query.encode(),
        "headers": hdrs, "client": ("127.0.0.1", 1), "server": ("nexus.example.com", 443), "root_path": "",
    }
    out = {"status": None, "headers": [], "body": b""}
    sent = {"done": False}

    async def receive():
        if not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = msg.get("headers", [])
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    asyncio.run(app(scope, receive, send))
    return Resp(out["status"], out["headers"], out["body"])
