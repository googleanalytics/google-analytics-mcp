"""Fail-closed, mock-only HTTP transport; the original stdio server is unchanged."""

import os
import re
import secrets
from contextlib import asynccontextmanager

from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import PlainTextResponse
from starlette.routing import Route

# Only the exact platform-provided deployment host is accepted; these are never
# valid preview hosts even if accidentally supplied as configuration.
_PRODUCTION_HOSTS = {
    "vacatravel.xyz",
    "www.vacatravel.xyz",
    "google-analytics-mcp-gold.vercel.app",
    "google-analytics-mcp.vercel.app",
}
_GENERATED_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.vercel\.app")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}")


def allowed_hosts():
    """Return an exact allowlist, or an empty set when not safely configured."""
    if os.environ.get("MCP_DATA_MODE") != "mock":
        return frozenset()

    if os.environ.get("VERCEL") == "1":
        if (
            os.environ.get("VERCEL_ENV") != "preview"
            or os.environ.get("VERCEL_TARGET_ENV", "preview") != "preview"
            or "MCP_LOCAL_TEST" in os.environ
        ):
            return frozenset()
        host = os.environ.get("VERCEL_URL", "")
        production = os.environ.get("VERCEL_PROJECT_PRODUCTION_URL", "")
        branch = os.environ.get("VERCEL_BRANCH_URL", "")
        if (
            not _GENERATED_HOST.fullmatch(host)
            or not production
            or host in _PRODUCTION_HOSTS
            or host == production.lower()
            or host == branch.lower()
        ):
            return frozenset()
        return frozenset({host})

    # Explicitly opt into local tests only when no Vercel metadata is present.
    if os.environ.get("MCP_LOCAL_TEST") == "1" and not any(
        key == "VERCEL" or key.startswith("VERCEL_") for key in os.environ
    ):
        return frozenset({"localhost", "127.0.0.1"})
    return frozenset()


@asynccontextmanager
async def lifespan(application):
    application.state.allowed_hosts = allowed_hosts()
    application.state.mcp_manager = None
    if not application.state.allowed_hosts:
        yield
        return

    # The HTTP path must never import the live coordinator or Google clients.
    from analytics_mcp.mock_preview import create_mock_server

    manager = StreamableHTTPSessionManager(
        app=create_mock_server(), stateless=True, json_response=True
    )
    application.state.mcp_manager = manager
    try:
        async with manager.run():
            yield
    finally:
        application.state.mcp_manager = None


class AuthenticatedMCP:
    async def __call__(self, scope, receive, send):
        headers = Headers(scope=scope)
        state = scope["app"].state

        async def respond(status, message, challenge=False):
            response_headers = {"Cache-Control": "no-store"}
            if challenge:
                response_headers["WWW-Authenticate"] = "Bearer"
            await PlainTextResponse(
                message, status_code=status, headers=response_headers
            )(scope, receive, send)

        hosts = getattr(state, "allowed_hosts", frozenset())
        manager = getattr(state, "mcp_manager", None)
        if not hosts or hosts != allowed_hosts() or manager is None:
            return await respond(503, "MCP preview unavailable")

        # Ignore all forwarded-host headers; reject missing or duplicate Host.
        values = headers.getlist("host")
        if len(values) != 1 or values[0].lower() not in hosts:
            return await respond(400, "Host not allowed")

        token = os.environ.get("MCP_API_TOKEN", "")
        if not _TOKEN.fullmatch(token):
            return await respond(503, "MCP authentication unavailable")

        values = headers.getlist("authorization")
        expected = ("Bearer " + token).encode("ascii")
        if len(values) != 1 or not secrets.compare_digest(
            values[0].encode("latin-1"), expected
        ):
            return await respond(401, "Unauthorized", challenge=True)

        # Private server-to-server access only.
        if "origin" in headers:
            return await respond(403, "Origin not allowed")

        async def no_cache_send(message):
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await manager.handle_request(scope, receive, no_cache_send)


app = Starlette(
    routes=[
        Route("/mcp", AuthenticatedMCP(), methods=["GET", "POST", "DELETE"])
    ],
    lifespan=lifespan,
)
app.router.redirect_slashes = False
