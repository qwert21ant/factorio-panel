"""Serve the upstream Factorio tools over authenticated Streamable HTTP."""

import hmac
from pathlib import Path

import uvicorn
from factorio_mcp.game import Config
from factorio_mcp.server import build_app
from mcp.server.transport_security import TransportSecuritySettings
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

CONFIG = Path("/factorio/config")


class BearerAuth(BaseHTTPMiddleware):
    def __init__(self, app, token):
        super().__init__(app)
        self.token = token

    async def dispatch(self, request, call_next):
        if "origin" in request.headers:
            return Response(status_code=403)
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
                credential.encode(), self.token):
            return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return await call_next(request)


def main():
    token = (CONFIG / "mcp-token").read_bytes().strip()
    if not token:
        raise RuntimeError("Empty MCP token")
    password = (CONFIG / "rconpw").read_text().strip()
    app = build_app(Config(password=password, character="agent", inbox=False, eager_bind=False))
    http = app.streamable_http_app(
        json_response=True,
        session_idle_timeout=120,
        max_sessions=1,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    http.add_middleware(BearerAuth, token=token)
    uvicorn.run(http, host="0.0.0.0", port=8081, access_log=False, timeout_graceful_shutdown=3)


if __name__ == "__main__":
    main()
