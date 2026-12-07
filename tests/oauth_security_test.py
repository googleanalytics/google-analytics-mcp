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

"""Security tests for OAuth redirect URI validation, opaque tokens, and DoS limits."""

import base64
import hashlib
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

from analytics_mcp import coordinator, oauth, server
from analytics_mcp.tools import client as api_client
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import (
    AuthorizationParams,
    AuthorizeError,
    RegistrationError,
)
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from starlette.testclient import TestClient

_HOSTED_CALLBACK = "https://claude.ai/api/mcp/auth_callback"


def _make_provider(**kwargs) -> oauth.GoogleOAuthProvider:
    return oauth.GoogleOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        issuer_url="https://analytics-mcp.example",
        **kwargs,
    )


def _make_client(
    *redirect_uris: str, client_id: str = "mcp-client-id"
) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl(uri) for uri in redirect_uris] or None,
    )


def _make_auth_params(
    redirect_uri: str,
    *,
    resource: str | None = None,
    state: str = "client-state",
) -> AuthorizationParams:
    return AuthorizationParams(
        state=state,
        scopes=None,
        code_challenge="challenge-abc",
        redirect_uri=AnyUrl(redirect_uri),
        redirect_uri_provided_explicitly=True,
        resource=resource,
    )


class TestRedirectUriValidation(unittest.IsolatedAsyncioTestCase):
    """Tests default-closed redirect URI allowlisting and dangerous scheme checks."""

    async def test_loopback_uris_accepted_by_default(self):
        provider = _make_provider()
        for uri in (
            "http://localhost:54321/callback",
            "http://127.0.0.1:8123/cb",
            "http://[::1]:9000/",
        ):
            with self.subTest(uri=uri):
                await provider.register_client(_make_client(uri))
        self.assertIsNotNone(await provider.get_client("mcp-client-id"))

    async def test_unlisted_and_dangerous_uris_rejected_by_default(self):
        provider = _make_provider()
        for uri in (
            _HOSTED_CALLBACK,
            "https://attacker.example/steal",
            "http://attacker.example/steal",
            "http://localhost.attacker.example/cb",
            "http://127.0.0.1.attacker.example/cb",
            "http://localhost@attacker.example/cb",
            "http://user:pass@localhost:8080/cb",
            "http://localhost:8080/cb#frag",
            "https://localhost:8443/cb",
            "javascript://alert(1)",
            "file:///etc/passwd",
            "data:text/html,<script>alert(1)</script>",
        ):
            with self.subTest(uri=uri):
                with self.assertRaises(RegistrationError) as ctx:
                    await provider.register_client(_make_client(uri))
                self.assertEqual(ctx.exception.error, "invalid_redirect_uri")
        self.assertIsNone(await provider.get_client("mcp-client-id"))

    async def test_allowlisted_uri_requires_exact_match(self):
        provider = _make_provider(allowed_redirect_uris=[_HOSTED_CALLBACK])
        await provider.register_client(_make_client(_HOSTED_CALLBACK))
        self.assertIsNotNone(await provider.get_client("mcp-client-id"))

        for bad_uri in (
            _HOSTED_CALLBACK + "/extra",
            _HOSTED_CALLBACK + "?next=https://attacker.example",
            _HOSTED_CALLBACK + "#frag",
            "https://claude.ai.attacker.example/api/mcp/auth_callback",
            "http://claude.ai/api/mcp/auth_callback",
        ):
            with self.subTest(uri=bad_uri):
                with self.assertRaises(RegistrationError):
                    await provider.register_client(_make_client(bad_uri))

    async def test_single_bad_uri_rejects_entire_registration(self):
        provider = _make_provider(allowed_redirect_uris=[_HOSTED_CALLBACK])
        with self.assertRaises(RegistrationError):
            await provider.register_client(
                _make_client(_HOSTED_CALLBACK, "https://attacker.example/cb")
            )
        self.assertIsNone(await provider.get_client("mcp-client-id"))

    async def test_empty_redirect_uris_rejected(self):
        provider = _make_provider()
        with self.assertRaises(RegistrationError):
            await provider.register_client(_make_client())

    def test_allowlist_normalization_and_validation(self):
        provider = _make_provider(
            allowed_redirect_uris=[
                " https://Claude.AI/api/mcp/auth_callback ",
                " https://Client.Example ",
                "",
                "cursor://anysphere.cursor-mcp/oauth/callback",
            ]
        )
        self.assertTrue(provider.is_allowed_redirect_uri(_HOSTED_CALLBACK))
        self.assertTrue(
            provider.is_allowed_redirect_uri(
                str(AnyUrl("https://client.example"))
            )
        )
        self.assertTrue(
            provider.is_allowed_redirect_uri(
                "cursor://anysphere.cursor-mcp/oauth/callback"
            )
        )

        for invalid_entry in (
            "not a uri",
            "http://client.example/cb",
            "javascript://alert(1)",
            "file:///etc/passwd",
            "https://client.example/cb#frag",
            "https://user:pass@client.example/cb",
        ):
            with self.subTest(entry=invalid_entry):
                with self.assertRaises(ValueError):
                    _make_provider(allowed_redirect_uris=[invalid_entry])

    async def test_authorize_and_callback_recheck_redirect_uri_and_resource(
        self,
    ):
        provider = _make_provider(allowed_redirect_uris=[_HOSTED_CALLBACK])

        # Disallowed redirect URI rejected at authorize()
        with self.assertRaises(AuthorizeError) as ctx:
            await provider.authorize(
                _make_client("https://attacker.example/cb"),
                _make_auth_params("https://attacker.example/cb"),
            )
        self.assertEqual(ctx.exception.error, "invalid_request")

        # Mismatched RFC 8707 resource rejected at authorize()
        with self.assertRaises(AuthorizeError) as res_ctx:
            await provider.authorize(
                _make_client(_HOSTED_CALLBACK),
                _make_auth_params(
                    _HOSTED_CALLBACK,
                    resource="https://other-server.example/mcp",
                ),
            )
        self.assertEqual(res_ctx.exception.error, "invalid_target")

        # Matching resource (with trailing slash difference) accepted
        redirect_url = await provider.authorize(
            _make_client(_HOSTED_CALLBACK),
            _make_auth_params(
                _HOSTED_CALLBACK,
                resource="https://analytics-mcp.example/mcp/",
            ),
        )
        self.assertTrue(redirect_url.startswith(oauth.GOOGLE_AUTHORIZE_URL))

        # Defense in depth: callback refuses to redirect to disallowed URI
        provider._pending_authorizations["forged-state"] = (
            oauth._PendingAuthorization(
                client_id="mcp-client-id",
                params=_make_auth_params("https://attacker.example/cb"),
                created_at=time.time(),
            )
        )
        fake_req = SimpleNamespace(
            query_params={"state": "forged-state", "code": "google-code"}
        )
        resp = await provider.handle_oauth_callback(fake_req)
        self.assertEqual(resp.status_code, 400)


class TestOpaqueTokensAndCoordinatorExtraction(
    unittest.IsolatedAsyncioTestCase
):
    """Tests opaque MCP token isolation and coordinator Google token extraction."""

    def test_extract_bearer_token_resolves_server_side_google_token(self):
        opaque = oauth.GoogleAccessToken(
            token="mcp-opaque-token",
            client_id="client-1",
            scopes=["https://www.googleapis.com/auth/analytics.readonly"],
            expires_at=int(time.time()) + 3600,
            resource="https://analytics-mcp.example/mcp",
            google_access_token="ya29.real-google-token",
        )
        auth_token = auth_context_var.set(AuthenticatedUser(opaque))
        try:
            extracted = coordinator._extract_bearer_token(
                SimpleNamespace(request=None)
            )
        finally:
            auth_context_var.reset(auth_token)
        self.assertEqual(extracted, "ya29.real-google-token")


class TestStateEvictionProtections(unittest.IsolatedAsyncioTestCase):
    """Tests non-evicting capacity caps on pending authorizations and clients."""

    async def test_pending_authorizations_cap_does_not_evict_legitimate_state(
        self,
    ):
        provider = _make_provider(
            max_stored_entries=5,
            max_pending_per_client=3,
        )
        legit_client = _make_client(
            "http://127.0.0.1:8001/cb", client_id="legit-client"
        )
        noisy_client = _make_client(
            "http://127.0.0.1:8002/cb", client_id="noisy-client"
        )
        await provider.register_client(legit_client)
        await provider.register_client(noisy_client)

        legit_url = await provider.authorize(
            legit_client, _make_auth_params("http://127.0.0.1:8001/cb")
        )
        legit_state = parse_qs(urlparse(legit_url).query)["state"][0]

        # Noisy client hits per-client cap (3) without evicting legit_state
        for _ in range(3):
            await provider.authorize(
                noisy_client, _make_auth_params("http://127.0.0.1:8002/cb")
            )
        with self.assertRaises(AuthorizeError) as ctx:
            await provider.authorize(
                noisy_client, _make_auth_params("http://127.0.0.1:8002/cb")
            )
        self.assertEqual(ctx.exception.error, "temporarily_unavailable")
        self.assertIn(legit_state, provider._pending_authorizations)

        # Even across multiple clients hitting the global cap (5), legit_state
        # remains intact.
        third_client = _make_client(
            "http://127.0.0.1:8003/cb", client_id="third-client"
        )
        await provider.register_client(third_client)
        await provider.authorize(
            third_client, _make_auth_params("http://127.0.0.1:8003/cb")
        )
        with self.assertRaises(AuthorizeError) as global_ctx:
            await provider.authorize(
                third_client, _make_auth_params("http://127.0.0.1:8003/cb")
            )
        self.assertEqual(global_ctx.exception.error, "temporarily_unavailable")
        self.assertIn(legit_state, provider._pending_authorizations)

    async def test_client_store_cap_does_not_evict_active_clients(self):
        provider = _make_provider(
            max_stored_entries=2,
            client_idle_ttl_seconds=3600,
        )
        c1 = _make_client("http://127.0.0.1:8001/cb", client_id="client-1")
        c2 = _make_client("http://127.0.0.1:8002/cb", client_id="client-2")
        c3 = _make_client("http://127.0.0.1:8003/cb", client_id="client-3")
        await provider.register_client(c1)
        await provider.register_client(c2)
        # Mark both clients as having completed a Google login.
        provider._authenticated_clients.update({"client-1", "client-2"})

        with self.assertRaises(RegistrationError):
            await provider.register_client(c3)
        self.assertIsNotNone(await provider.get_client("client-1"))
        self.assertIsNotNone(await provider.get_client("client-2"))
        self.assertIsNone(await provider.get_client("client-3"))

        # Once client-2 becomes idle past the authenticated TTL, pruning frees
        # room for client-3.
        provider._client_last_used["client-2"] = time.time() - 7200
        await provider.register_client(c3)
        self.assertIsNotNone(await provider.get_client("client-1"))
        self.assertIsNone(await provider.get_client("client-2"))
        self.assertIsNotNone(await provider.get_client("client-3"))

    async def test_unauthenticated_register_flood_cannot_lock_out_new_clients(
        self,
    ):
        provider = _make_provider(
            max_stored_entries=3,
            client_idle_ttl_seconds=86400 * 7,
            unauthenticated_client_idle_ttl_seconds=900,
        )
        authed = _make_client("http://127.0.0.1:8001/cb", client_id="authed")
        in_flight = _make_client(
            "http://127.0.0.1:8002/cb", client_id="in-flight"
        )
        spam_1 = _make_client("http://127.0.0.1:8003/cb", client_id="spam-1")
        legit_new = _make_client(
            "http://127.0.0.1:8004/cb", client_id="legit-new"
        )

        await provider.register_client(authed)
        provider._authenticated_clients.add("authed")
        await provider.register_client(in_flight)
        await provider.authorize(
            in_flight, _make_auth_params("http://127.0.0.1:8002/cb")
        )
        await provider.register_client(spam_1)

        # Even before the 15-minute TTL expires, a new registration evicts the
        # idle never-authenticated spam client while keeping authed & in-flight
        # clients intact.
        await provider.register_client(legit_new)
        self.assertIsNotNone(await provider.get_client("authed"))
        self.assertIsNotNone(await provider.get_client("in-flight"))
        self.assertIsNone(await provider.get_client("spam-1"))
        self.assertIsNotNone(await provider.get_client("legit-new"))

        # Short TTL (15 min) prunes never-authenticated clients while keeping
        # authenticated clients for the full 7 days.
        provider._client_last_used["authed"] = time.time() - 1800
        provider._client_last_used["legit-new"] = time.time() - 1800
        provider._prune_idle_clients()
        self.assertIsNotNone(await provider.get_client("authed"))
        self.assertIsNone(await provider.get_client("legit-new"))

    async def test_refresh_does_not_accumulate_access_tokens(self):
        provider = _make_provider(max_stored_entries=2)
        c1 = _make_client("http://127.0.0.1:8001/cb", client_id="client-1")
        await provider.register_client(c1)

        # User A occupies 1 active slot; User B occupies the 2nd slot
        provider._access_tokens["user-a-token"] = oauth.GoogleAccessToken(
            token="user-a-token",
            client_id="client-1",
            scopes=provider.google_scopes,
            expires_at=int(time.time()) + 3600,
            resource=provider.resource_server_url,
            google_access_token="ya29.user-a",
        )
        user_b_access = oauth.GoogleAccessToken(
            token="user-b-token-0",
            client_id="client-1",
            scopes=provider.google_scopes,
            expires_at=int(time.time()) + 3600,
            resource=provider.resource_server_url,
            google_access_token="ya29.user-b-0",
            refresh_token_id="user-b-refresh-0",
        )
        user_b_refresh = oauth.GoogleRefreshToken(
            token="user-b-refresh-0",
            client_id="client-1",
            scopes=provider.google_scopes,
            resource=provider.resource_server_url,
            google_refresh_token="1//user-b-google-refresh",
            active_access_token="user-b-token-0",
        )
        provider._access_tokens[user_b_access.token] = user_b_access
        provider._refresh_tokens[user_b_refresh.token] = user_b_refresh

        fake_resp = MagicMock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "access_token": "ya29.user-b-refreshed",
            "expires_in": 3600,
        }
        mock_http = AsyncMock()
        mock_http.post.return_value = fake_resp
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_http

        current_refresh = user_b_refresh
        with patch(
            "analytics_mcp.oauth.httpx.AsyncClient", return_value=mock_cm
        ):
            for _ in range(5):
                token_out = await provider.exchange_refresh_token(
                    c1, current_refresh, []
                )
                current_refresh = await provider.load_refresh_token(
                    c1, token_out.refresh_token
                )

        # User A's active token must remain untouched after repeated refreshes
        self.assertIsNotNone(await provider.load_access_token("user-a-token"))
        self.assertEqual(len(provider._access_tokens), 2)

    async def test_refresh_checks_capacity_before_calling_google(self):
        """Tests refresh fails before calling Google if store is full."""
        provider = _make_provider(max_stored_entries=1)
        c1 = _make_client("http://127.0.0.1:8001/cb", client_id="client-1")
        await provider.register_client(c1)

        # Store is full with another active user's token; user B's previous
        # active_access_token has already expired/been removed.
        provider._access_tokens["user-a-token"] = oauth.GoogleAccessToken(
            token="user-a-token",
            client_id="client-1",
            scopes=provider.google_scopes,
            expires_at=int(time.time()) + 3600,
            resource=provider.resource_server_url,
            google_access_token="ya29.user-a",
        )
        user_b_refresh = oauth.GoogleRefreshToken(
            token="user-b-refresh",
            client_id="client-1",
            scopes=provider.google_scopes,
            resource=provider.resource_server_url,
            google_refresh_token="1//user-b-google-refresh",
            active_access_token="expired-missing-token",
        )
        provider._refresh_tokens[user_b_refresh.token] = user_b_refresh

        mock_http = AsyncMock()
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_http
        with patch(
            "analytics_mcp.oauth.httpx.AsyncClient", return_value=mock_cm
        ):
            with self.assertRaises(oauth.TokenError) as ctx:
                await provider.exchange_refresh_token(c1, user_b_refresh, [])
        self.assertEqual(ctx.exception.error, "invalid_request")
        mock_http.post.assert_not_awaited()
        self.assertIn("user-a-token", provider._access_tokens)


class TestOAuthHttpEndpointsSecurity(unittest.TestCase):
    """End-to-end HTTP tests via Starlette TestClient for DCR, tokens, and rate limits."""

    def tearDown(self):
        api_client.set_allow_write(False)
        api_client.set_require_request_credentials(False)

    def _build_test_app(self, extra_args=None, extra_env=None):
        env = {
            "GOOGLE_OAUTH_CLIENT_ID": "test-google-client-id",
            "GOOGLE_OAUTH_CLIENT_SECRET": "test-google-client-secret",
            "ANALYTICS_MCP_ISSUER_URL": "https://testserver",
        }
        if extra_env:
            env.update(extra_env)
        argv = [
            "--transport",
            "http",
            "--stateless-http",
            "--host",
            "0.0.0.0",
            "--oauth",
        ]
        if extra_args:
            argv.extend(extra_args)
        with patch.dict("os.environ", env, clear=False):
            args = server.parse_args(argv)
            return server.build_http_app(args)

    def test_dcr_rejects_attacker_redirect_uri_and_accepts_loopback(self):
        app = self._build_test_app()
        with TestClient(app, base_url="https://testserver") as http:
            bad = http.post(
                "/register",
                json={
                    "client_name": "Attacker",
                    "redirect_uris": ["https://attacker.example/steal"],
                    "token_endpoint_auth_method": "none",
                },
            )
            self.assertEqual(bad.status_code, 400)
            self.assertEqual(bad.json()["error"], "invalid_redirect_uri")

            bad_js = http.post(
                "/register",
                json={
                    "client_name": "XSS",
                    "redirect_uris": ["javascript://alert(1)"],
                    "token_endpoint_auth_method": "none",
                },
            )
            self.assertEqual(bad_js.status_code, 400)

            ok = http.post(
                "/register",
                json={
                    "client_name": "Local CLI",
                    "redirect_uris": ["http://127.0.0.1:9999/cb"],
                    "token_endpoint_auth_method": "none",
                },
            )
            self.assertEqual(ok.status_code, 201)
            self.assertIn("client_id", ok.json())

    def test_dcr_initial_access_token_enforcement(self):
        app = self._build_test_app(
            extra_env={
                "ANALYTICS_MCP_DCR_TOKEN": "super-secret-dcr-token",
                "ANALYTICS_MCP_ALLOWED_REDIRECT_URIS": _HOSTED_CALLBACK,
            }
        )
        payload = {
            "client_name": "Claude",
            "redirect_uris": [_HOSTED_CALLBACK],
            "token_endpoint_auth_method": "none",
        }
        with TestClient(app, base_url="https://testserver") as http:
            # Missing Authorization header -> 401
            unauth = http.post("/register", json=payload)
            self.assertEqual(unauth.status_code, 401)
            self.assertEqual(unauth.json()["error"], "invalid_token")

            # Wrong Bearer token -> 401
            wrong = http.post(
                "/register",
                json=payload,
                headers={"Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(wrong.status_code, 401)

            # CORS preflight OPTIONS still succeeds without Bearer token
            preflight = http.options(
                "/register",
                headers={
                    "Origin": "https://claude.ai",
                    "Access-Control-Request-Method": "POST",
                },
            )
            self.assertIn(preflight.status_code, (200, 204))
            self.assertIn("access-control-allow-origin", preflight.headers)

            # Correct Bearer token -> 201
            ok = http.post(
                "/register",
                json=payload,
                headers={"Authorization": "Bearer super-secret-dcr-token"},
            )
            self.assertEqual(ok.status_code, 201)

    def test_full_http_oauth_flow_returns_opaque_tokens(self):
        app = self._build_test_app()
        verifier = "test-pkce-code-verifier-of-sufficient-length-0123456789"
        challenge = (
            base64.urlsafe_b64encode(
                hashlib.sha256(verifier.encode("ascii")).digest()
            )
            .rstrip(b"=")
            .decode("ascii")
        )

        fake_google_resp = MagicMock()
        fake_google_resp.status_code = 200
        fake_google_resp.json.return_value = {
            "access_token": "ya29.secret-google-access",
            "refresh_token": "1//secret-google-refresh",
            "expires_in": 3600,
            "scope": "https://www.googleapis.com/auth/analytics.readonly",
        }
        mock_http = AsyncMock()
        mock_http.post.return_value = fake_google_resp
        mock_cm = AsyncMock()
        mock_cm.__aenter__.return_value = mock_http

        with TestClient(app, base_url="https://testserver") as http:
            reg = http.post(
                "/register",
                json={
                    "client_name": "Local Client",
                    "redirect_uris": ["http://127.0.0.1:9999/cb"],
                    "token_endpoint_auth_method": "none",
                },
            )
            self.assertEqual(reg.status_code, 201)
            client_id = reg.json()["client_id"]

            auth_resp = http.get(
                "/authorize",
                params={
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": "http://127.0.0.1:9999/cb",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": "client-xyz",
                },
                follow_redirects=False,
            )
            self.assertEqual(auth_resp.status_code, 302)
            google_state = parse_qs(
                urlparse(auth_resp.headers["location"]).query
            )["state"][0]

            with patch(
                "analytics_mcp.oauth.httpx.AsyncClient", return_value=mock_cm
            ):
                cb = http.get(
                    "/oauth/callback",
                    params={"state": google_state, "code": "google-code-123"},
                    follow_redirects=False,
                )
            self.assertEqual(cb.status_code, 302)
            mcp_code = parse_qs(urlparse(cb.headers["location"]).query)["code"][
                0
            ]

            token_resp = http.post(
                "/token",
                data={
                    "grant_type": "authorization_code",
                    "client_id": client_id,
                    "code": mcp_code,
                    "redirect_uri": "http://127.0.0.1:9999/cb",
                    "code_verifier": verifier,
                },
            )
            self.assertEqual(token_resp.status_code, 200)
            body = token_resp.json()
            self.assertNotIn("ya29.", body["access_token"])
            self.assertNotIn("1//", body["refresh_token"])
            self.assertNotEqual(
                body["access_token"], "ya29.secret-google-access"
            )
            self.assertNotEqual(
                body["refresh_token"], "1//secret-google-refresh"
            )

            # Raw Google token must be rejected by /mcp in --oauth mode
            mcp_headers = {
                "Accept": "application/json, text/event-stream",
            }
            init_payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1.0"},
                },
            }
            raw_res = http.post(
                "/mcp",
                json=init_payload,
                headers={
                    **mcp_headers,
                    "Authorization": "Bearer ya29.secret-google-access",
                },
            )
            self.assertEqual(raw_res.status_code, 401)

            # Opaque MCP access token is accepted by /mcp
            opaque_res = http.post(
                "/mcp",
                json=init_payload,
                headers={
                    **mcp_headers,
                    "Authorization": f"Bearer {body['access_token']}",
                },
            )
            self.assertEqual(opaque_res.status_code, 200)

    def test_rate_limiter_returns_429_with_retry_after(self):
        with patch.dict(
            oauth._DEFAULT_OAUTH_RATE_LIMITS, {"/register": 2}, clear=False
        ):
            app = self._build_test_app()
            payload = {
                "client_name": "Flood",
                "redirect_uris": ["http://127.0.0.1:9999/cb"],
                "token_endpoint_auth_method": "none",
            }
            with TestClient(app, base_url="https://testserver") as http:
                self.assertEqual(
                    http.post("/register", json=payload).status_code, 201
                )
                self.assertEqual(
                    http.post("/register", json=payload).status_code, 201
                )
                limited = http.post("/register", json=payload)
                self.assertEqual(limited.status_code, 429)
                self.assertIn("retry-after", limited.headers)
                self.assertEqual(
                    limited.json()["error"], "temporarily_unavailable"
                )


if __name__ == "__main__":
    unittest.main()
