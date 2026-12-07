#!/usr/bin/env python

# Copyright 2025 Google LLC All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Entry point for the Google Analytics MCP server."""

import argparse
import asyncio
import logging
import os
import sys
import traceback
from typing import Sequence
from urllib.parse import urlparse

import analytics_mcp.coordinator as coordinator
from analytics_mcp.oauth import (
    GoogleOAuthProvider,
    OAuthSecurityMiddleware,
    build_oauth_components,
)
import mcp.server
from mcp.server.lowlevel import NotificationOptions
from mcp.server.models import InitializationOptions
import mcp.server.stdio
from mcp.server.transport_security import TransportSecuritySettings
import uvicorn

logger = logging.getLogger(__name__)

_TRUTHY_ENV_VALUES = ("1", "true", "yes", "on")
_FALSY_ENV_VALUES = ("0", "false", "no", "off")


def _env_flag(name: str) -> bool:
    """Resolves a boolean environment variable, defaulting to False."""
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return False
    lowered = raw.lower()
    if lowered in _TRUTHY_ENV_VALUES:
        return True
    if lowered in _FALSY_ENV_VALUES:
        return False
    logger.warning(
        "Invalid boolean environment variable %s=%r; falling back to False.",
        name,
        raw,
    )
    return False


def _default_port_from_env() -> int:
    """Resolves a valid numeric PORT env var, falling back to 8000."""
    raw_port = (os.environ.get("PORT") or "").strip()
    if raw_port:
        try:
            parsed = int(raw_port)
            if 1 <= parsed <= 65535:
                return parsed
        except ValueError:
            pass
        logger.warning(
            "Invalid PORT environment variable %r; falling back to default "
            "port 8000.",
            raw_port,
        )
    return 8000


def _format_url_host(host: str) -> str:
    """Wraps bare IPv6 host literals in brackets for URL construction."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parses command-line arguments for the MCP server."""
    parser = argparse.ArgumentParser(
        description="Google Analytics MCP Server",
    )
    parser.add_argument(
        "--allow-write",
        action="store_true",
        default=_env_flag("ANALYTICS_MCP_ALLOW_WRITE"),
        help=(
            "Enable tools that create or modify Google Analytics resources. "
            "Requires the https://www.googleapis.com/auth/analytics.edit "
            "scope. Defaults to ANALYTICS_MCP_ALLOW_WRITE."
        ),
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help=(
            "Transport protocol to use: 'stdio' (default, uses local ADC) or "
            "'http' (Streamable HTTP for multi-tenant deployments, requires "
            "per-request OAuth Bearer tokens)."
        ),
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface to bind when --transport=http (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            "Port to bind when --transport=http. Defaults to PORT (or 8000 "
            "if unset)."
        ),
    )
    parser.add_argument(
        "--stateless-http",
        action="store_true",
        default=_env_flag("ANALYTICS_MCP_STATELESS_HTTP"),
        help=(
            "Handle each HTTP request independently without tracking in-memory "
            "MCP sessions across requests when --transport=http. Enable this "
            "for multi-tenant, load-balanced, or serverless deployments (such "
            "as Cloud Run) where requests may scale to zero or route across "
            "multiple instances. Defaults to ANALYTICS_MCP_STATELESS_HTTP."
        ),
    )
    parser.add_argument(
        "--oauth",
        action="store_true",
        default=_env_flag("ANALYTICS_MCP_OAUTH"),
        help=(
            "Enable the built-in MCP OAuth 2.1 Authorization Server proxying "
            "Google OAuth 2.0 when --transport=http. Requires "
            "GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET. Defaults "
            "to ANALYTICS_MCP_OAUTH."
        ),
    )
    parser.add_argument(
        "--issuer-url",
        default=None,
        help=(
            "Public issuer base URL when --oauth is enabled. Defaults to "
            "ANALYTICS_MCP_ISSUER_URL (or http://<host>:<port> if unset)."
        ),
    )
    parser.add_argument(
        "--allowed-redirect-uris",
        default=None,
        help=(
            "Comma-separated redirect URIs that MCP clients may register when "
            "--oauth is enabled, matched exactly. Loopback HTTP redirect URIs "
            "(http://localhost, http://127.0.0.1, http://[::1] on any port) "
            "are always allowed. Defaults to "
            "ANALYTICS_MCP_ALLOWED_REDIRECT_URIS."
        ),
    )
    parser.add_argument(
        "--dcr-token",
        default=None,
        help=(
            "Optional RFC 7591 Bearer initial access token required for "
            "POST /register when --oauth is enabled. Defaults to "
            "ANALYTICS_MCP_DCR_TOKEN."
        ),
    )
    args = parser.parse_args(argv)
    if args.port is None:
        args.port = _default_port_from_env()
    return args


def build_http_app(args: argparse.Namespace):
    """Builds the Starlette ASGI app for multi-tenant Streamable HTTP mode."""
    app = coordinator.create_server(
        allow_write=args.allow_write,
        require_request_credentials=True,
    )

    auth_settings = None
    token_verifier = None
    oauth_provider = None
    custom_routes = None
    transport_security = None
    dcr_token = None

    explicit_issuer_url = (
        args.issuer_url or os.environ.get("ANALYTICS_MCP_ISSUER_URL") or ""
    ).strip()

    if args.oauth:
        client_id = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            raise ValueError(
                "--oauth requires GOOGLE_OAUTH_CLIENT_ID and "
                "GOOGLE_OAUTH_CLIENT_SECRET environment variables to be set."
            )
        raw_allowed_uris = (
            args.allowed_redirect_uris
            if getattr(args, "allowed_redirect_uris", None) is not None
            else os.environ.get("ANALYTICS_MCP_ALLOWED_REDIRECT_URIS", "")
        )
        allowed_redirect_uris = [
            uri for uri in raw_allowed_uris.split(",") if uri.strip()
        ]
        dcr_token = (
            getattr(args, "dcr_token", None)
            or os.environ.get("ANALYTICS_MCP_DCR_TOKEN")
            or ""
        ).strip() or None

        default_host = (
            "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
        )
        url_host = _format_url_host(default_host)
        issuer_url = explicit_issuer_url or f"http://{url_host}:{args.port}"
        oauth_provider = GoogleOAuthProvider(
            google_client_id=client_id,
            google_client_secret=client_secret,
            issuer_url=issuer_url,
            allow_write=args.allow_write,
            allowed_redirect_uris=allowed_redirect_uris,
        )
        logger.info(
            "MCP OAuth enabled: loopback redirect URIs allowed; additional "
            "allowed redirect URIs: %s; DCR initial access token: %s.",
            ", ".join(sorted(oauth_provider.allowed_redirect_uris)) or "(none)",
            "enabled" if dcr_token else "disabled",
        )
        auth_settings, token_verifier, custom_routes = build_oauth_components(
            oauth_provider
        )

    if explicit_issuer_url and args.host in ("127.0.0.1", "localhost", "::1"):
        parsed_issuer = urlparse(explicit_issuer_url)
        if parsed_issuer.netloc:
            transport_security = TransportSecuritySettings(
                enable_dns_rebinding_protection=True,
                allowed_hosts=[
                    "127.0.0.1:*",
                    "localhost:*",
                    "[::1]:*",
                    parsed_issuer.netloc,
                ],
                allowed_origins=[
                    "http://127.0.0.1:*",
                    "http://localhost:*",
                    "http://[::1]:*",
                    f"{parsed_issuer.scheme}://{parsed_issuer.netloc}",
                ],
            )

    starlette_app = app.streamable_http_app(
        host=args.host,
        stateless_http=args.stateless_http,
        transport_security=transport_security,
        auth=auth_settings,
        token_verifier=token_verifier,
        auth_server_provider=oauth_provider,
        custom_starlette_routes=custom_routes,
    )
    if args.oauth:
        starlette_app.add_middleware(
            OAuthSecurityMiddleware,
            dcr_token=dcr_token,
        )
    return starlette_app


async def run_server_async(allow_write: bool = False):
    """Runs the MCP server over standard I/O."""
    app = coordinator.create_server(allow_write=allow_write)
    print("Starting MCP Stdio Server:", app.name, file=sys.stderr)
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await app.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name=app.name,  # Use the server name defined above
                server_version="1.1.1",
                capabilities=app.get_capabilities(
                    # Define server capabilities - consult MCP docs for options
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


def run_server(argv: Sequence[str] | None = None):
    """Synchronous wrapper to run the MCP server."""
    args = parse_args(argv)
    if args.transport == "http":
        http_app = build_http_app(args)
        url_host = _format_url_host(args.host)
        print(
            f"Starting MCP Streamable HTTP Server on "
            f"http://{url_host}:{args.port}/mcp",
            file=sys.stderr,
        )
        uvicorn.run(http_app, host=args.host, port=args.port)
    else:
        asyncio.run(run_server_async(allow_write=args.allow_write))


if __name__ == "__main__":
    try:
        run_server()
    except KeyboardInterrupt:
        print("\nMCP Server stopped by user.", file=sys.stderr)
    except Exception:
        print("MCP Server encountered an error:", file=sys.stderr)
        traceback.print_exc()
    finally:
        print("MCP Server process exiting.", file=sys.stderr)
