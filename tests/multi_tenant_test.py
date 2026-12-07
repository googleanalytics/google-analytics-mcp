# Copyright 2026 Google LLC All Rights Reserved.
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

"""Tests for multi-tenant HTTP mode, per-request credentials, and OAuth 2.1."""

import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

from analytics_mcp import coordinator, oauth, server
from analytics_mcp.tools import client
from google.analytics import admin_v1beta
from mcp import types as mcp_types
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl


def _make_ctx_with_bearer(token: str | None):
    """Creates a minimal fake ServerRequestContext with HTTP headers."""
    headers = {}
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    return SimpleNamespace(request=SimpleNamespace(headers=headers))


class TestMultiTenantCredentials(unittest.IsolatedAsyncioTestCase):
    """Tests per-request credential isolation and HTTP mode enforcement."""

    def tearDown(self):
        client.set_allow_write(False)
        client.set_require_request_credentials(False)

    @patch("analytics_mcp.tools.client.google.auth.default")
    @patch(
        "analytics_mcp.tools.client.admin_v1beta.AnalyticsAdminServiceClient"
    )
    async def test_concurrent_tenant_token_isolation(
        self, mock_admin_client_cls, mock_auth_default
    ):
        """Verifies concurrent tool calls isolate each tenant's Bearer token."""
        captured_tokens = []

        def make_admin_client(*, client_info, credentials):
            mock_instance = MagicMock()

            def list_summaries():
                captured_tokens.append(
                    (credentials.token, tuple(credentials.scopes or ()))
                )
                return [
                    admin_v1beta.AccountSummary(
                        name=f"accountSummaries/{credentials.token}",
                        display_name=f"Tenant {credentials.token}",
                    )
                ]

            mock_instance.list_account_summaries.side_effect = list_summaries
            return mock_instance

        mock_admin_client_cls.side_effect = make_admin_client

        mcp_server = coordinator.create_server(
            allow_write=True,
            require_request_credentials=True,
        )
        call_handler = mcp_server.get_request_handler("tools/call").handler

        res_a, res_b = await asyncio.gather(
            call_handler(
                _make_ctx_with_bearer("tenant-a-token"),
                mcp_types.CallToolRequestParams(
                    name="get_account_summaries", arguments={}
                ),
            ),
            call_handler(
                _make_ctx_with_bearer("tenant-b-token"),
                mcp_types.CallToolRequestParams(
                    name="get_account_summaries", arguments={}
                ),
            ),
        )

        self.assertFalse(res_a.is_error)
        self.assertFalse(res_b.is_error)
        self.assertIn("Tenant tenant-a-token", res_a.content[0].text)
        self.assertIn("Tenant tenant-b-token", res_b.content[0].text)

        # Verify host ADC was never touched
        mock_auth_default.assert_not_called()

        expected_scopes = (
            "https://www.googleapis.com/auth/analytics.readonly",
            "https://www.googleapis.com/auth/analytics.edit",
        )
        self.assertCountEqual(
            captured_tokens,
            [
                ("tenant-a-token", expected_scopes),
                ("tenant-b-token", expected_scopes),
            ],
        )

    @patch("analytics_mcp.tools.client.google.auth.default")
    async def test_http_mode_rejects_missing_bearer_token(
        self, mock_auth_default
    ):
        """Verifies HTTP mode rejects unauthenticated tool calls without ADC fallback."""
        mcp_server = coordinator.create_server(
            allow_write=False,
            require_request_credentials=True,
        )
        call_handler = mcp_server.get_request_handler("tools/call").handler

        res = await call_handler(
            _make_ctx_with_bearer(None),
            mcp_types.CallToolRequestParams(
                name="get_account_summaries", arguments={}
            ),
        )
        self.assertTrue(res.is_error)
        self.assertIn("Missing OAuth access token", res.content[0].text)
        mock_auth_default.assert_not_called()

        # Direct client call without contextvar also raises MissingCredentialsError
        with self.assertRaises(client.MissingCredentialsError):
            client.create_admin_api_client()

        # Nested use_request_access_token(None) clears outer request credentials
        with client.use_request_access_token("outer-token"):
            self.assertIsNotNone(client._request_credentials.get())
            with client.use_request_access_token(
                None, require_request_credentials=True
            ):
                self.assertIsNone(client._request_credentials.get())
                with self.assertRaises(client.MissingCredentialsError):
                    client.create_admin_api_client()
            self.assertEqual(
                client._request_credentials.get().token, "outer-token"
            )

    @patch("analytics_mcp.tools.client.google.auth.default")
    @patch(
        "analytics_mcp.tools.client.admin_v1beta.AnalyticsAdminServiceClient"
    )
    async def test_stdio_mode_uses_adc_by_default(
        self, mock_admin_client_cls, mock_auth_default
    ):
        """Verifies default stdio mode continues to use ADC with no breaking changes."""
        args = server.parse_args([])
        self.assertEqual(args.transport, "stdio")
        self.assertFalse(args.allow_write)
        self.assertFalse(args.oauth)

        mock_adc_creds = MagicMock(name="adc_credentials")
        mock_auth_default.return_value = (mock_adc_creds, "test-project")

        mock_instance = MagicMock()
        mock_instance.list_account_summaries.return_value = [
            admin_v1beta.AccountSummary(
                name="accountSummaries/123",
                display_name="ADC Account",
            )
        ]
        mock_admin_client_cls.return_value = mock_instance

        # Reset cached ADC on the singleton manager to verify google.auth.default call
        client._client_manager._credentials = None
        mcp_server = coordinator.create_server(allow_write=args.allow_write)
        call_handler = mcp_server.get_request_handler("tools/call").handler

        # In stdio mode, ctx has no HTTP request object
        res = await call_handler(
            SimpleNamespace(request=None),
            mcp_types.CallToolRequestParams(
                name="get_account_summaries", arguments={}
            ),
        )
        self.assertFalse(res.is_error)
        self.assertIn("ADC Account", res.content[0].text)
        mock_auth_default.assert_called_once_with(
            scopes=["https://www.googleapis.com/auth/analytics.readonly"]
        )
        mock_admin_client_cls.assert_called_once_with(
            client_info=client._CLIENT_INFO,
            credentials=mock_adc_creds,
        )


class TestGoogleOAuthProvider(unittest.IsolatedAsyncioTestCase):
    """Tests the built-in MCP OAuth 2.1 Google OAuth provider."""

    def tearDown(self):
        client.set_allow_write(False)
        client.set_require_request_credentials(False)

    async def test_oauth_authorization_and_token_exchange_flow(self):
        """Tests full dynamic client registration, authorize, callback, and token exchange."""
        provider = oauth.GoogleOAuthProvider(
            google_client_id="google-client-id",
            google_client_secret="google-client-secret",
            issuer_url="http://127.0.0.1:8080",
            allow_write=True,
        )

        # 1. Register MCP client
        mcp_client = OAuthClientInformationFull(
            client_id="mcp-test-client",
            redirect_uris=[AnyUrl("http://localhost:3000/callback")],
        )
        await provider.register_client(mcp_client)
        self.assertEqual(
            await provider.get_client("mcp-test-client"), mcp_client
        )

        # 2. Authorize -> redirects to Google OAuth
        auth_params = AuthorizationParams(
            state="client-state-xyz",
            scopes=None,
            code_challenge="challenge-123",
            redirect_uri=AnyUrl("http://localhost:3000/callback"),
            redirect_uri_provided_explicitly=True,
        )
        google_redirect_url = await provider.authorize(mcp_client, auth_params)
        parsed = urlparse(google_redirect_url)
        self.assertEqual(parsed.netloc, "accounts.google.com")
        query = parse_qs(parsed.query)
        self.assertEqual(query["client_id"], ["google-client-id"])
        self.assertEqual(
            query["redirect_uri"], ["http://127.0.0.1:8080/oauth/callback"]
        )
        self.assertIn("analytics.edit", query["scope"][0])
        internal_state = query["state"][0]

        # 3. Handle Google OAuth callback
        fake_request = SimpleNamespace(
            query_params={
                "state": internal_state,
                "code": "google-auth-code-abc",
            }
        )
        with patch.object(
            provider,
            "_exchange_code_with_google",
            new=AsyncMock(
                return_value={
                    "access_token": "ya29.google-access-token",
                    "refresh_token": "1//google-refresh-token",
                    "expires_in": 3600,
                }
            ),
        ):
            callback_response = await provider.handle_oauth_callback(
                fake_request
            )

        self.assertEqual(callback_response.status_code, 302)
        client_redirect = urlparse(callback_response.headers["location"])
        client_query = parse_qs(client_redirect.query)
        self.assertEqual(client_query["state"], ["client-state-xyz"])
        mcp_code_str = client_query["code"][0]

        # 4. Exchange MCP authorization code for opaque MCP OAuth tokens
        code_obj = await provider.load_authorization_code(
            mcp_client, mcp_code_str
        )
        self.assertIsNotNone(code_obj)
        oauth_token = await provider.exchange_authorization_code(
            mcp_client, code_obj
        )
        # Returned tokens must be opaque server-issued tokens, never raw Google tokens
        self.assertNotEqual(
            oauth_token.access_token, "ya29.google-access-token"
        )
        self.assertNotEqual(
            oauth_token.refresh_token, "1//google-refresh-token"
        )
        self.assertIsNotNone(oauth_token.refresh_token)

        # 5. Verify opaque MCP access token resolves to server-side Google token
        loaded_access = await provider.load_access_token(
            oauth_token.access_token
        )
        self.assertIsNotNone(loaded_access)
        self.assertEqual(loaded_access.client_id, "mcp-test-client")
        self.assertEqual(
            loaded_access.google_access_token, "ya29.google-access-token"
        )
        # Raw Google token must NOT be accepted directly in --oauth mode
        self.assertIsNone(
            await provider.load_access_token("ya29.google-access-token")
        )

    async def test_unknown_tokens_rejected_and_revocation_clears_pair(self):
        """Tests that unknown/raw Google tokens are rejected and revoke clears pair."""
        provider = oauth.GoogleOAuthProvider(
            google_client_id="google-client-id",
            google_client_secret="google-client-secret",
            issuer_url="http://127.0.0.1:8080",
            allow_write=False,
        )
        # Unknown tokens and raw Google tokens must be rejected without calling Google
        self.assertIsNone(
            await provider.load_access_token("ya29.raw-google-token")
        )
        self.assertIsNone(await provider.load_access_token("unknown-opaque"))

        # Issue an opaque token pair and verify revocation clears both tokens
        # and revokes the upstream Google refresh token in POST body
        mcp_access = oauth.GoogleAccessToken(
            token="mcp-opaque-access",
            client_id="mcp-client-1",
            scopes=["https://www.googleapis.com/auth/analytics.readonly"],
            expires_at=int(1e12),
            resource="http://127.0.0.1:8080/mcp",
            subject="subj-1",
            google_access_token="ya29.upstream-access",
            refresh_token_id="mcp-opaque-refresh",
        )
        mcp_refresh = oauth.GoogleRefreshToken(
            token="mcp-opaque-refresh",
            client_id="mcp-client-1",
            scopes=["https://www.googleapis.com/auth/analytics.readonly"],
            resource="http://127.0.0.1:8080/mcp",
            subject="subj-1",
            google_refresh_token="1//upstream-refresh",
            active_access_token="mcp-opaque-access",
        )
        provider._access_tokens[mcp_access.token] = mcp_access
        provider._refresh_tokens[mcp_refresh.token] = mcp_refresh

        mock_http_client = AsyncMock()
        mock_client_cm = AsyncMock()
        mock_client_cm.__aenter__.return_value = mock_http_client

        with patch(
            "analytics_mcp.oauth.httpx.AsyncClient",
            return_value=mock_client_cm,
        ):
            await provider.revoke_token(mcp_access)

        self.assertIsNone(await provider.load_access_token("mcp-opaque-access"))
        self.assertNotIn("mcp-opaque-refresh", provider._refresh_tokens)
        mock_http_client.post.assert_awaited_once_with(
            oauth.GOOGLE_REVOKE_URL,
            data={"token": "1//upstream-refresh"},
        )

    async def test_refresh_token_rotation_and_scope_narrowing(self):
        """Tests that exchange_refresh_token forwards scopes and rotates opaque tokens."""
        provider = oauth.GoogleOAuthProvider(
            google_client_id="google-client-id",
            google_client_secret="google-client-secret",
            issuer_url="http://127.0.0.1:8080",
            allow_write=True,
        )
        mcp_client = OAuthClientInformationFull(
            client_id="mcp-test-client",
            redirect_uris=[AnyUrl("http://localhost:3000/callback")],
        )
        await provider.register_client(mcp_client)
        old_access = oauth.GoogleAccessToken(
            token="mcp-old-access",
            client_id="mcp-test-client",
            scopes=[
                "https://www.googleapis.com/auth/analytics.readonly",
                "https://www.googleapis.com/auth/analytics.edit",
            ],
            expires_at=int(1e12),
            resource="http://127.0.0.1:8080/mcp",
            google_access_token="ya29.old-access",
            refresh_token_id="mcp-old-refresh",
        )
        old_refresh = oauth.GoogleRefreshToken(
            token="mcp-old-refresh",
            client_id="mcp-test-client",
            scopes=[
                "https://www.googleapis.com/auth/analytics.readonly",
                "https://www.googleapis.com/auth/analytics.edit",
            ],
            resource="http://127.0.0.1:8080/mcp",
            google_refresh_token="1//old-refresh-token",
            active_access_token="mcp-old-access",
        )
        provider._access_tokens[old_access.token] = old_access
        provider._refresh_tokens[old_refresh.token] = old_refresh

        fake_response = MagicMock()
        fake_response.status_code = 200
        fake_response.json.return_value = {
            "access_token": "ya29.refreshed-access",
            "refresh_token": "1//rotated-refresh-token",
            "expires_in": 3600,
        }
        mock_http_client = AsyncMock()
        mock_http_client.post.return_value = fake_response
        mock_client_cm = AsyncMock()
        mock_client_cm.__aenter__.return_value = mock_http_client

        narrowed = ["https://www.googleapis.com/auth/analytics.readonly"]
        with patch(
            "analytics_mcp.oauth.httpx.AsyncClient",
            return_value=mock_client_cm,
        ):
            new_token = await provider.exchange_refresh_token(
                mcp_client, old_refresh, narrowed
            )

        self.assertNotEqual(new_token.access_token, "ya29.refreshed-access")
        self.assertNotEqual(new_token.refresh_token, "1//rotated-refresh-token")
        self.assertNotEqual(new_token.access_token, "mcp-old-access")
        self.assertNotEqual(new_token.refresh_token, "mcp-old-refresh")
        self.assertEqual(
            new_token.scope,
            "https://www.googleapis.com/auth/analytics.readonly",
        )
        # Previous MCP access and refresh tokens must both be invalidated
        self.assertIsNone(await provider.load_access_token("mcp-old-access"))
        self.assertIsNone(
            await provider.load_refresh_token(mcp_client, "mcp-old-refresh")
        )
        loaded_new_access = await provider.load_access_token(
            new_token.access_token
        )
        self.assertIsNotNone(loaded_new_access)
        self.assertEqual(
            loaded_new_access.google_access_token, "ya29.refreshed-access"
        )
        loaded_new_refresh = await provider.load_refresh_token(
            mcp_client, new_token.refresh_token
        )
        self.assertIsNotNone(loaded_new_refresh)
        self.assertEqual(
            loaded_new_refresh.google_refresh_token, "1//rotated-refresh-token"
        )
        mock_http_client.post.assert_awaited_once_with(
            oauth.GOOGLE_TOKEN_URL,
            data={
                "client_id": "google-client-id",
                "client_secret": "google-client-secret",
                "refresh_token": "1//old-refresh-token",
                "grant_type": "refresh_token",
                "scope": "https://www.googleapis.com/auth/analytics.readonly",
            },
        )

    def test_server_cli_and_build_http_app(self):
        """Tests CLI argument parsing, IPv6 host handling, and PORT resilience."""
        # Non-numeric Kubernetes-style PORT env var must warn and not crash
        with patch.dict("os.environ", {"PORT": "tcp://10.0.0.1:80"}):
            with self.assertLogs("analytics_mcp.server", level="WARNING") as cm:
                stdio_args = server.parse_args([])
            self.assertEqual(stdio_args.transport, "stdio")
            self.assertEqual(stdio_args.port, 8000)
            self.assertTrue(
                any("Invalid PORT environment variable" in m for m in cm.output)
            )

        args = server.parse_args(
            [
                "--transport",
                "http",
                "--host",
                "0.0.0.0",
                "--port",
                "9000",
                "--stateless-http",
                "--oauth",
                "--allow-write",
            ]
        )
        self.assertEqual(args.transport, "http")
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 9000)
        self.assertTrue(args.stateless_http)
        self.assertTrue(args.oauth)
        self.assertTrue(args.allow_write)

        with patch.dict(
            "os.environ",
            {
                "GOOGLE_OAUTH_CLIENT_ID": "test-id",
                "GOOGLE_OAUTH_CLIENT_SECRET": "test-secret",
            },
        ):
            starlette_app = server.build_http_app(args)
            route_paths = [
                getattr(r, "path", None) for r in starlette_app.routes
            ]
            self.assertIn("/mcp", route_paths)
            self.assertIn("/oauth/callback", route_paths)
            self.assertIn("/authorize", route_paths)
            self.assertIn("/token", route_paths)
            self.assertIn("/register", route_paths)

            # Verify IPv6 loopback (--host ::1 --oauth) wraps brackets cleanly
            ipv6_args = server.parse_args(
                ["--transport", "http", "--host", "::1", "--oauth"]
            )
            ipv6_app = server.build_http_app(ipv6_args)
            self.assertIsNotNone(ipv6_app)

    def test_server_env_flag_fallbacks(self):
        """Tests ANALYTICS_MCP_* boolean environment variable fallbacks."""
        with patch.dict(
            "os.environ",
            {
                "PORT": "8080",
                "ANALYTICS_MCP_OAUTH": "true",
                "ANALYTICS_MCP_ALLOW_WRITE": "1",
                "ANALYTICS_MCP_STATELESS_HTTP": "YES",
                "GOOGLE_OAUTH_CLIENT_ID": "env-client-id",
                "GOOGLE_OAUTH_CLIENT_SECRET": "env-client-secret",
                "ANALYTICS_MCP_ISSUER_URL": "https://mcp.example.run.app",
            },
            clear=False,
        ):
            container_args = server.parse_args(
                ["--transport", "http", "--host", "0.0.0.0"]
            )
            self.assertEqual(container_args.port, 8080)
            self.assertTrue(container_args.oauth)
            self.assertTrue(container_args.allow_write)
            self.assertTrue(container_args.stateless_http)

            starlette_app = server.build_http_app(container_args)
            route_paths = [
                getattr(r, "path", None) for r in starlette_app.routes
            ]
            self.assertIn("/mcp", route_paths)
            self.assertIn("/oauth/callback", route_paths)

        # Explicit falsy values disable flags, while CLI flags still override
        with patch.dict(
            "os.environ",
            {
                "ANALYTICS_MCP_OAUTH": "false",
                "ANALYTICS_MCP_ALLOW_WRITE": "0",
                "ANALYTICS_MCP_STATELESS_HTTP": "off",
            },
            clear=False,
        ):
            falsy_args = server.parse_args(
                ["--transport", "http", "--host", "0.0.0.0"]
            )
            self.assertFalse(falsy_args.oauth)
            self.assertFalse(falsy_args.allow_write)
            self.assertFalse(falsy_args.stateless_http)

            cli_override = server.parse_args(["--oauth", "--allow-write"])
            self.assertTrue(cli_override.oauth)
            self.assertTrue(cli_override.allow_write)

        # Invalid boolean env var logs a warning and falls back to False
        with patch.dict(
            "os.environ",
            {"ANALYTICS_MCP_OAUTH": "not-a-bool"},
            clear=False,
        ):
            with self.assertLogs("analytics_mcp.server", level="WARNING") as cm:
                bad_env_args = server.parse_args([])
            self.assertFalse(bad_env_args.oauth)
            self.assertTrue(
                any(
                    "Invalid boolean environment variable ANALYTICS_MCP_OAUTH"
                    in m
                    for m in cm.output
                )
            )
