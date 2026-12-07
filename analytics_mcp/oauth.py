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

"""MCP OAuth 2.1 Authorization Server provider backed by Google OAuth 2.0."""

from collections import OrderedDict, deque
from dataclasses import dataclass
import hashlib
import hmac
import math
import secrets
import time
from typing import Dict, FrozenSet, Iterable, List, Mapping, Optional, Tuple
from urllib.parse import urlencode, urlparse

from analytics_mcp.tools.client import get_required_scopes
import httpx
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    ProviderTokenVerifier,
    RefreshToken,
    RegistrationError,
    TokenError,
    TokenVerifier,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
OAUTH_CALLBACK_PATH = "/oauth/callback"

# Loopback hosts accepted by default for native MCP clients (RFC 8252 §7.3).
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Schemes that must never be accepted as OAuth redirect URIs.
_FORBIDDEN_SCHEMES = frozenset(
    {"javascript", "data", "vbscript", "file", "about", "blob"}
)

_AUTH_CODE_TTL_SECONDS = 300
_DEFAULT_TOKEN_TTL_SECONDS = 3600
_CLIENT_IDLE_TTL_SECONDS = 86400 * 7
_UNAUTHENTICATED_CLIENT_IDLE_TTL_SECONDS = 900
_MAX_STORED_ENTRIES = 10000
_MAX_PENDING_PER_CLIENT = 100

_RATE_LIMIT_WINDOW_SECONDS = 60
_RATE_LIMIT_MAX_BUCKETS = 10000
_DEFAULT_OAUTH_RATE_LIMITS: Dict[str, int] = {
    "/register": 20,
    "/authorize": 60,
    "/token": 120,
    "/revoke": 60,
}
_CORS_OAUTH_PATHS = frozenset({"/register", "/token", "/revoke"})


def _is_loopback_redirect_uri(uri: str) -> bool:
    """Returns True for valid RFC 8252 loopback HTTP redirect URIs."""
    parsed = urlparse(uri)
    return (
        parsed.scheme == "http"
        and parsed.hostname in _LOOPBACK_HOSTS
        and parsed.username is None
        and parsed.password is None
        and not parsed.fragment
    )


def normalize_allowed_redirect_uris(
    redirect_uris: Optional[Iterable[str]],
) -> FrozenSet[str]:
    """Validates and normalizes the operator-configured redirect URI allowlist.

    Entries are normalized via ``pydantic.AnyUrl`` so they match the exact
    string representation validated by the MCP SDK on client registrations.

    Raises:
        ValueError: If an entry is malformed, uses a forbidden scheme, contains
            userinfo or a fragment, or uses plain ``http://`` for a
            non-loopback host.
    """
    normalized = set()
    for raw in redirect_uris or ():
        candidate = raw.strip()
        if not candidate:
            continue
        try:
            uri = str(AnyUrl(candidate))
        except ValidationError as exc:
            raise ValueError(
                f"Invalid redirect URI in allowlist: {candidate!r}"
            ) from exc
        parsed = urlparse(uri)
        if parsed.scheme.lower() in _FORBIDDEN_SCHEMES:
            raise ValueError(
                f"Forbidden redirect URI scheme in allowlist: {candidate!r}"
            )
        if parsed.fragment:
            raise ValueError(
                f"Redirect URI in allowlist must not contain a fragment: "
                f"{candidate!r}"
            )
        if parsed.username is not None or parsed.password is not None:
            raise ValueError(
                f"Redirect URI in allowlist must not contain userinfo: "
                f"{candidate!r}"
            )
        if parsed.scheme == "http" and not _is_loopback_redirect_uri(uri):
            raise ValueError(
                "Redirect URIs in the allowlist must not use plain http "
                f"unless they target the local machine: {candidate!r}"
            )
        normalized.add(uri)
    return frozenset(normalized)


def _normalize_resource_url(resource: str) -> Optional[str]:
    """Normalizes an HTTP(S) resource URL for RFC 8707 equality comparison."""
    try:
        return str(AnyHttpUrl(resource)).removesuffix("/")
    except ValidationError:
        return None


def _token_subject(token: str) -> str:
    """Derives a deterministic, non-reversible principal subject per token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class _PendingAuthorization:
    """Stores MCP client authorization parameters during Google OAuth redirect."""

    client_id: str
    params: AuthorizationParams
    created_at: float


class GoogleAuthorizationCode(AuthorizationCode):
    """MCP authorization code paired with exchanged Google OAuth tokens."""

    google_access_token: str
    google_refresh_token: Optional[str] = None
    google_expires_in: int = _DEFAULT_TOKEN_TTL_SECONDS


class GoogleAccessToken(AccessToken):
    """Opaque MCP access token paired server-side with a Google access token."""

    google_access_token: str
    refresh_token_id: Optional[str] = None


class GoogleRefreshToken(RefreshToken):
    """Opaque MCP refresh token paired server-side with a Google refresh token."""

    google_refresh_token: str
    active_access_token: Optional[str] = None


class GoogleOAuthProvider(
    OAuthAuthorizationServerProvider[
        GoogleAuthorizationCode, GoogleRefreshToken, GoogleAccessToken
    ]
):
    """OAuth 2.1 Authorization Server provider that proxies to Google OAuth 2.0."""

    def __init__(
        self,
        google_client_id: str,
        google_client_secret: str,
        issuer_url: str,
        allow_write: bool = False,
        streamable_http_path: str = "/mcp",
        allowed_redirect_uris: Optional[Iterable[str]] = None,
        max_stored_entries: int = _MAX_STORED_ENTRIES,
        max_pending_per_client: int = _MAX_PENDING_PER_CLIENT,
        client_idle_ttl_seconds: int = _CLIENT_IDLE_TTL_SECONDS,
        unauthenticated_client_idle_ttl_seconds: int = (
            _UNAUTHENTICATED_CLIENT_IDLE_TTL_SECONDS
        ),
    ) -> None:
        if not google_client_id or not google_client_secret:
            raise ValueError(
                "google_client_id and google_client_secret are required for "
                "GoogleOAuthProvider."
            )
        self.google_client_id = google_client_id
        self.google_client_secret = google_client_secret
        self.issuer_url = issuer_url.rstrip("/")
        self.resource_server_url = (
            f"{self.issuer_url}/{streamable_http_path.lstrip('/')}"
        )
        self._normalized_resource_url = _normalize_resource_url(
            self.resource_server_url
        )
        self.callback_url = f"{self.issuer_url}{OAUTH_CALLBACK_PATH}"
        self.google_scopes = get_required_scopes(allow_write=allow_write)
        self.allowed_redirect_uris = normalize_allowed_redirect_uris(
            allowed_redirect_uris
        )
        self._max_stored_entries = max_stored_entries
        self._max_pending_per_client = max_pending_per_client
        self._client_idle_ttl_seconds = client_idle_ttl_seconds
        self._unauthenticated_client_idle_ttl_seconds = (
            unauthenticated_client_idle_ttl_seconds
        )

        self._clients: OrderedDict[str, OAuthClientInformationFull] = (
            OrderedDict()
        )
        self._client_last_used: Dict[str, float] = {}
        self._authenticated_clients: set[str] = set()
        self._pending_authorizations: OrderedDict[
            str, _PendingAuthorization
        ] = OrderedDict()
        self._auth_codes: OrderedDict[str, GoogleAuthorizationCode] = (
            OrderedDict()
        )
        self._access_tokens: OrderedDict[str, GoogleAccessToken] = OrderedDict()
        self._refresh_tokens: OrderedDict[str, GoogleRefreshToken] = (
            OrderedDict()
        )

    def _prune_expired(self) -> None:
        """Removes expired pending states, authorization codes, and tokens."""
        now = time.time()
        expired_pending = [
            k
            for k, v in self._pending_authorizations.items()
            if v.created_at + _AUTH_CODE_TTL_SECONDS < now
        ]
        for k in expired_pending:
            self._pending_authorizations.pop(k, None)

        expired_codes = [
            k for k, v in self._auth_codes.items() if v.expires_at < now
        ]
        for k in expired_codes:
            self._auth_codes.pop(k, None)

        expired_tokens = [
            k
            for k, v in self._access_tokens.items()
            if v.expires_at and v.expires_at < int(now)
        ]
        for k in expired_tokens:
            self._access_tokens.pop(k, None)

    def _active_client_ids(self) -> set[str]:
        """Returns client IDs with active tokens or in-flight OAuth flows."""
        return (
            {v.client_id for v in self._pending_authorizations.values()}
            | {v.client_id for v in self._auth_codes.values()}
            | {v.client_id for v in self._access_tokens.values()}
            | {v.client_id for v in self._refresh_tokens.values()}
        )

    def _prune_idle_clients(self) -> set[str]:
        """Removes idle clients with no active tokens or in-flight flows.

        Clients that have completed at least one Google login use
        ``_client_idle_ttl_seconds`` (7 days); never-authenticated clients use
        ``_unauthenticated_client_idle_ttl_seconds`` (15 minutes).

        Returns:
            The set of client IDs currently active in tokens or in-flight flows.
        """
        now = time.time()
        active_client_ids = self._active_client_ids()
        stale_clients = []
        for cid in list(self._clients):
            if cid in active_client_ids:
                continue
            ttl = (
                self._client_idle_ttl_seconds
                if cid in self._authenticated_clients
                else self._unauthenticated_client_idle_ttl_seconds
            )
            if now - self._client_last_used.get(cid, 0.0) > ttl:
                stale_clients.append(cid)
        for cid in stale_clients:
            self._clients.pop(cid, None)
            self._client_last_used.pop(cid, None)
            self._authenticated_clients.discard(cid)
        return active_client_ids

    def _touch_client(self, client_id: str) -> None:
        """Updates last-used timestamp for an existing registered client."""
        if client_id in self._clients:
            self._client_last_used[client_id] = time.time()
            self._clients.move_to_end(client_id)

    def is_allowed_redirect_uri(self, redirect_uri: str) -> bool:
        """Returns whether an MCP client may receive redirects at this URI.

        Only RFC 8252 loopback HTTP URIs and exact matches in
        ``allowed_redirect_uris`` are permitted. Dangerous schemes, userinfo,
        and URL fragments are always rejected.
        """
        if not redirect_uri:
            return False
        parsed = urlparse(redirect_uri)
        if (
            parsed.scheme.lower() in _FORBIDDEN_SCHEMES
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            return False
        if _is_loopback_redirect_uri(redirect_uri):
            return True
        try:
            normalized = str(AnyUrl(redirect_uri))
        except ValidationError:
            return False
        return normalized in self.allowed_redirect_uris

    async def get_client(
        self, client_id: str
    ) -> Optional[OAuthClientInformationFull]:
        """Retrieves registered MCP OAuth client information by client_id."""
        client = self._clients.get(client_id)
        if client is not None:
            self._touch_client(client_id)
        return client

    async def register_client(
        self, client_info: OAuthClientInformationFull
    ) -> None:
        """Registers a dynamic MCP OAuth client in memory.

        Raises:
            RegistrationError: If the client declares no redirect URIs, includes
                any disallowed redirect URI, or if the client store is full of
                active clients.
        """
        redirect_uris = [str(uri) for uri in (client_info.redirect_uris or [])]
        if not redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="At least one redirect_uri is required.",
            )
        rejected = [
            uri
            for uri in redirect_uris
            if not self.is_allowed_redirect_uri(uri)
        ]
        if rejected:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description=(
                    "redirect_uri is not allowed by this server: "
                    + ", ".join(rejected)
                    + ". Configure ANALYTICS_MCP_ALLOWED_REDIRECT_URIS to "
                    "allow additional redirect URIs."
                ),
            )
        if not client_info.client_id:
            return

        self._prune_expired()
        active_client_ids = self._prune_idle_clients()
        if (
            client_info.client_id not in self._clients
            and len(self._clients) >= self._max_stored_entries
        ):
            # Evict the oldest idle never-authenticated client before rejecting
            # so unauthenticated /register floods cannot lock out real clients.
            evict_id = next(
                (
                    cid
                    for cid in self._clients
                    if cid not in self._authenticated_clients
                    and cid not in active_client_ids
                ),
                None,
            )
            if evict_id is not None:
                self._clients.pop(evict_id, None)
                self._client_last_used.pop(evict_id, None)
            else:
                raise RegistrationError(
                    error="invalid_client_metadata",
                    error_description=(
                        "Maximum number of registered clients reached. "
                        "Please try again later."
                    ),
                )
        self._clients[client_info.client_id] = client_info
        self._client_last_used[client_info.client_id] = time.time()
        self._clients.move_to_end(client_info.client_id)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        """Redirects the user's browser to Google's OAuth 2.0 consent page."""
        if not self.is_allowed_redirect_uri(str(params.redirect_uri)):
            raise AuthorizeError(
                error="invalid_request",
                error_description="redirect_uri is not allowed by this server.",
            )
        if params.resource:
            normalized_target = _normalize_resource_url(params.resource)
            if (
                normalized_target is None
                or normalized_target != self._normalized_resource_url
            ):
                raise AuthorizeError(
                    error="invalid_target",
                    error_description=(
                        f"Resource '{params.resource}' is not valid for this "
                        "server."
                    ),
                )

        self._touch_client(client.client_id)
        self._prune_expired()

        client_pending_count = sum(
            1
            for entry in self._pending_authorizations.values()
            if entry.client_id == client.client_id
        )
        if (
            client_pending_count >= self._max_pending_per_client
            or len(self._pending_authorizations) >= self._max_stored_entries
        ):
            raise AuthorizeError(
                error="temporarily_unavailable",
                error_description=(
                    "Too many pending authorization requests. "
                    "Please try again later."
                ),
            )

        state_key = secrets.token_urlsafe(32)
        self._pending_authorizations[state_key] = _PendingAuthorization(
            client_id=client.client_id,
            params=params,
            created_at=time.time(),
        )
        query = urlencode(
            {
                "client_id": self.google_client_id,
                "redirect_uri": self.callback_url,
                "response_type": "code",
                "scope": " ".join(self.google_scopes),
                "access_type": "offline",
                "prompt": "consent",
                "state": state_key,
            }
        )
        return f"{GOOGLE_AUTHORIZE_URL}?{query}"

    async def handle_oauth_callback(self, request: Request) -> Response:
        """Handles the OAuth 2.0 callback from Google and redirects to the MCP client."""
        self._prune_expired()
        state_key = request.query_params.get("state")
        if not state_key or state_key not in self._pending_authorizations:
            return JSONResponse(
                {
                    "error": "invalid_request",
                    "error_description": "Invalid or expired OAuth state.",
                },
                status_code=400,
            )

        pending = self._pending_authorizations.pop(state_key)
        redirect_uri_str = str(pending.params.redirect_uri)
        if not self.is_allowed_redirect_uri(redirect_uri_str):
            return JSONResponse(
                {
                    "error": "invalid_request",
                    "error_description": (
                        "redirect_uri is not allowed by this server."
                    ),
                },
                status_code=400,
            )

        if pending.created_at + _AUTH_CODE_TTL_SECONDS < time.time():
            redirect_url = construct_redirect_uri(
                redirect_uri_str,
                error="invalid_request",
                error_description="OAuth authorization request expired.",
                state=pending.params.state,
            )
            return RedirectResponse(url=redirect_url, status_code=302)

        error = request.query_params.get("error")
        if error:
            redirect_url = construct_redirect_uri(
                redirect_uri_str,
                error=error,
                error_description=request.query_params.get("error_description"),
                state=pending.params.state,
            )
            return RedirectResponse(url=redirect_url, status_code=302)

        google_code = request.query_params.get("code")
        if not google_code:
            redirect_url = construct_redirect_uri(
                redirect_uri_str,
                error="invalid_request",
                error_description="Missing authorization code from Google.",
                state=pending.params.state,
            )
            return RedirectResponse(url=redirect_url, status_code=302)

        token_data = await self._exchange_code_with_google(google_code)
        if "error" in token_data or "access_token" not in token_data:
            redirect_url = construct_redirect_uri(
                redirect_uri_str,
                error="server_error",
                error_description=token_data.get(
                    "error_description",
                    "Failed to exchange authorization code with Google.",
                ),
                state=pending.params.state,
            )
            return RedirectResponse(url=redirect_url, status_code=302)

        if len(self._auth_codes) >= self._max_stored_entries:
            redirect_url = construct_redirect_uri(
                redirect_uri_str,
                error="temporarily_unavailable",
                error_description=(
                    "Too many pending authorization codes. "
                    "Please try again later."
                ),
                state=pending.params.state,
            )
            return RedirectResponse(url=redirect_url, status_code=302)

        mcp_code = secrets.token_urlsafe(32)
        try:
            expires_in = int(
                token_data.get("expires_in", _DEFAULT_TOKEN_TTL_SECONDS)
            )
        except (TypeError, ValueError):
            expires_in = _DEFAULT_TOKEN_TTL_SECONDS

        granted_scope_str = token_data.get("scope")
        if isinstance(granted_scope_str, str) and granted_scope_str.strip():
            scopes = granted_scope_str.split()
        else:
            scopes = list(pending.params.scopes or self.google_scopes)

        self._auth_codes[mcp_code] = GoogleAuthorizationCode(
            code=mcp_code,
            scopes=scopes,
            expires_at=time.time() + _AUTH_CODE_TTL_SECONDS,
            client_id=pending.client_id,
            code_challenge=pending.params.code_challenge,
            redirect_uri=pending.params.redirect_uri,
            redirect_uri_provided_explicitly=(
                pending.params.redirect_uri_provided_explicitly
            ),
            resource=pending.params.resource or self.resource_server_url,
            google_access_token=token_data["access_token"],
            google_refresh_token=token_data.get("refresh_token"),
            google_expires_in=expires_in,
        )

        redirect_url = construct_redirect_uri(
            redirect_uri_str,
            code=mcp_code,
            state=pending.params.state,
        )
        return RedirectResponse(url=redirect_url, status_code=302)

    async def _exchange_code_with_google(self, code: str) -> dict:
        """Exchanges a Google authorization code for access and refresh tokens."""
        try:
            async with httpx.AsyncClient() as http_client:
                response = await http_client.post(
                    GOOGLE_TOKEN_URL,
                    data={
                        "client_id": self.google_client_id,
                        "client_secret": self.google_client_secret,
                        "code": code,
                        "grant_type": "authorization_code",
                        "redirect_uri": self.callback_url,
                    },
                )
                return response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return {
                "error": "server_error",
                "error_description": (
                    f"Upstream Google token exchange failed: {exc}"
                ),
            }

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> Optional[GoogleAuthorizationCode]:
        """Loads a pending MCP authorization code."""
        code_obj = self._auth_codes.get(authorization_code)
        if not code_obj or code_obj.client_id != client.client_id:
            return None
        if code_obj.expires_at < time.time():
            self._auth_codes.pop(authorization_code, None)
            return None
        return code_obj

    async def exchange_authorization_code(
        self,
        client: OAuthClientInformationFull,
        authorization_code: GoogleAuthorizationCode,
    ) -> OAuthToken:
        """Exchanges an MCP authorization code for opaque server-issued tokens."""
        self._auth_codes.pop(authorization_code.code, None)
        self._prune_expired()
        self._touch_client(client.client_id)

        if len(self._access_tokens) >= self._max_stored_entries or (
            authorization_code.google_refresh_token
            and len(self._refresh_tokens) >= self._max_stored_entries
        ):
            raise TokenError(
                error="invalid_request",
                error_description=(
                    "Maximum number of active sessions reached. "
                    "Please try again later."
                ),
            )

        now = int(time.time())
        expires_in = authorization_code.google_expires_in
        scopes = authorization_code.scopes or list(self.google_scopes)
        resource = authorization_code.resource or self.resource_server_url
        subject = _token_subject(authorization_code.google_access_token)

        mcp_access_token = secrets.token_urlsafe(32)
        mcp_refresh_token = (
            secrets.token_urlsafe(32)
            if authorization_code.google_refresh_token
            else None
        )

        self._access_tokens[mcp_access_token] = GoogleAccessToken(
            token=mcp_access_token,
            client_id=client.client_id,
            scopes=scopes,
            expires_at=now + expires_in,
            resource=resource,
            subject=subject,
            google_access_token=authorization_code.google_access_token,
            refresh_token_id=mcp_refresh_token,
        )
        self._authenticated_clients.add(client.client_id)

        if mcp_refresh_token and authorization_code.google_refresh_token:
            self._refresh_tokens[mcp_refresh_token] = GoogleRefreshToken(
                token=mcp_refresh_token,
                client_id=client.client_id,
                scopes=scopes,
                resource=resource,
                subject=subject,
                google_refresh_token=authorization_code.google_refresh_token,
                active_access_token=mcp_access_token,
            )

        return OAuthToken(
            access_token=mcp_access_token,
            token_type="Bearer",
            expires_in=expires_in,
            scope=" ".join(scopes),
            refresh_token=mcp_refresh_token,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> Optional[GoogleRefreshToken]:
        """Loads a stored opaque MCP refresh token."""
        token_obj = self._refresh_tokens.get(refresh_token)
        if not token_obj or token_obj.client_id != client.client_id:
            return None
        return token_obj

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: GoogleRefreshToken,
        scopes: List[str],
    ) -> OAuthToken:
        """Refreshes the upstream Google token and rotates opaque MCP tokens."""
        if scopes and not set(scopes).issubset(set(refresh_token.scopes)):
            raise TokenError(
                error="invalid_scope",
                error_description=(
                    "Requested scopes exceed those granted to the refresh token."
                ),
            )
        self._prune_expired()
        self._touch_client(client.client_id)

        # Verify capacity before calling Google so we never discard a rotated
        # upstream refresh token if the token store is already full.
        will_replace_existing = bool(
            refresh_token.active_access_token
            and refresh_token.active_access_token in self._access_tokens
        )
        if (
            not will_replace_existing
            and len(self._access_tokens) >= self._max_stored_entries
        ):
            raise TokenError(
                error="invalid_request",
                error_description=(
                    "Maximum number of active sessions reached. "
                    "Please try again later."
                ),
            )

        form_data = {
            "client_id": self.google_client_id,
            "client_secret": self.google_client_secret,
            "refresh_token": refresh_token.google_refresh_token,
            "grant_type": "refresh_token",
        }
        if scopes:
            form_data["scope"] = " ".join(scopes)

        try:
            async with httpx.AsyncClient() as http_client:
                response = await http_client.post(
                    GOOGLE_TOKEN_URL,
                    data=form_data,
                )
                token_data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TokenError(
                error="invalid_grant",
                error_description=(
                    f"Failed to contact Google token endpoint: {exc}"
                ),
            ) from exc

        if "error" in token_data or "access_token" not in token_data:
            raise TokenError(
                error="invalid_grant",
                error_description=token_data.get(
                    "error_description",
                    "Failed to refresh Google access token.",
                ),
            )

        # Remove the previous MCP access token from this session so refreshes
        # never accumulate stale tokens in memory.
        if refresh_token.active_access_token:
            self._access_tokens.pop(refresh_token.active_access_token, None)

        google_access_token = token_data["access_token"]
        google_refresh_token = (
            token_data.get("refresh_token")
            or refresh_token.google_refresh_token
        )
        try:
            expires_in = int(
                token_data.get("expires_in", _DEFAULT_TOKEN_TTL_SECONDS)
            )
        except (TypeError, ValueError):
            expires_in = _DEFAULT_TOKEN_TTL_SECONDS

        effective_scopes = scopes or refresh_token.scopes
        resource = refresh_token.resource or self.resource_server_url
        subject = refresh_token.subject or _token_subject(google_access_token)

        mcp_access_token = secrets.token_urlsafe(32)
        mcp_refresh_token = secrets.token_urlsafe(32)

        self._refresh_tokens.pop(refresh_token.token, None)
        self._access_tokens[mcp_access_token] = GoogleAccessToken(
            token=mcp_access_token,
            client_id=client.client_id,
            scopes=effective_scopes,
            expires_at=int(time.time()) + expires_in,
            resource=resource,
            subject=subject,
            google_access_token=google_access_token,
            refresh_token_id=mcp_refresh_token,
        )
        self._refresh_tokens[mcp_refresh_token] = GoogleRefreshToken(
            token=mcp_refresh_token,
            client_id=client.client_id,
            scopes=refresh_token.scopes,
            resource=resource,
            subject=subject,
            google_refresh_token=google_refresh_token,
            active_access_token=mcp_access_token,
        )

        return OAuthToken(
            access_token=mcp_access_token,
            token_type="Bearer",
            expires_in=expires_in,
            scope=" ".join(effective_scopes),
            refresh_token=mcp_refresh_token,
        )

    async def load_access_token(
        self, token: str
    ) -> Optional[GoogleAccessToken]:
        """Loads and validates an opaque MCP access token issued by this server."""
        if not token:
            return None
        token_obj = self._access_tokens.get(token)
        if token_obj is None:
            return None
        if token_obj.expires_at and token_obj.expires_at < int(time.time()):
            self._access_tokens.pop(token, None)
            return None
        return token_obj

    async def revoke_token(
        self, token: GoogleAccessToken | GoogleRefreshToken
    ) -> None:
        """Revokes the MCP token pair locally and the upstream Google token."""
        upstream_token: Optional[str] = None
        if isinstance(token, GoogleAccessToken):
            self._access_tokens.pop(token.token, None)
            if token.refresh_token_id:
                paired_refresh = self._refresh_tokens.pop(
                    token.refresh_token_id, None
                )
                if paired_refresh is not None:
                    upstream_token = paired_refresh.google_refresh_token
            if not upstream_token:
                upstream_token = token.google_access_token
        elif isinstance(token, GoogleRefreshToken):
            self._refresh_tokens.pop(token.token, None)
            if token.active_access_token:
                self._access_tokens.pop(token.active_access_token, None)
            upstream_token = token.google_refresh_token

        if not upstream_token:
            return

        try:
            async with httpx.AsyncClient() as http_client:
                await http_client.post(
                    GOOGLE_REVOKE_URL,
                    data={"token": upstream_token},
                )
        except httpx.HTTPError:
            pass


class OAuthSecurityMiddleware:
    """Pure-ASGI middleware enforcing per-IP rate limits and optional DCR auth."""

    def __init__(
        self,
        app,
        *,
        dcr_token: Optional[str] = None,
        rate_limits: Optional[Mapping[str, int]] = None,
        window_seconds: int = _RATE_LIMIT_WINDOW_SECONDS,
        max_buckets: int = _RATE_LIMIT_MAX_BUCKETS,
    ) -> None:
        self.app = app
        self.dcr_token = (dcr_token or "").strip() or None
        self.rate_limits = dict(
            rate_limits
            if rate_limits is not None
            else _DEFAULT_OAUTH_RATE_LIMITS
        )
        self.window_seconds = window_seconds
        self.max_buckets = max_buckets
        self._buckets: OrderedDict[Tuple[str, str], deque[float]] = (
            OrderedDict()
        )

    def _check_rate_limit(self, path: str, client_ip: str) -> Optional[int]:
        """Records a request and returns Retry-After seconds if rate-limited."""
        limit = self.rate_limits.get(path)
        if not limit or limit <= 0:
            return None

        now = time.monotonic()
        cutoff = now - self.window_seconds
        key = (path, client_ip)
        bucket = self._buckets.get(key)
        if bucket is not None:
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(
                    1, math.ceil(bucket[0] + self.window_seconds - now)
                )
                return retry_after
            bucket.append(now)
            self._buckets.move_to_end(key)
            return None

        # Prune stale buckets before allocating a new one.
        if len(self._buckets) >= self.max_buckets:
            stale_keys = [
                k
                for k, timestamps in self._buckets.items()
                if not timestamps or timestamps[-1] <= cutoff
            ]
            for k in stale_keys:
                self._buckets.pop(k, None)
        if len(self._buckets) >= self.max_buckets:
            return max(1, int(self.window_seconds))

        self._buckets[key] = deque([now])
        return None

    @staticmethod
    def _extract_bearer(
        headers: Iterable[Tuple[bytes, bytes]],
    ) -> Optional[str]:
        """Extracts a Bearer token from raw ASGI request headers."""
        for raw_name, raw_value in headers:
            if raw_name.lower() == b"authorization":
                try:
                    value = raw_value.decode("latin-1").strip()
                except UnicodeDecodeError:
                    return None
                parts = value.split(None, 1)
                if (
                    len(parts) == 2
                    and parts[0].lower() == "bearer"
                    and parts[1].strip()
                ):
                    return parts[1].strip()
                return None
        return None

    @staticmethod
    def _has_origin(headers: Iterable[Tuple[bytes, bytes]]) -> bool:
        return any(raw_name.lower() == b"origin" for raw_name, _ in headers)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = (scope.get("method") or "GET").upper()
        if method == "OPTIONS" or (
            path not in self.rate_limits
            and not (self.dcr_token and path == "/register")
        ):
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers") or ()
        cors_headers = (
            {"Access-Control-Allow-Origin": "*"}
            if path in _CORS_OAUTH_PATHS and self._has_origin(headers)
            else {}
        )

        client = scope.get("client")
        client_ip = (
            client[0]
            if isinstance(client, (tuple, list)) and client
            else "unknown"
        )
        retry_after = self._check_rate_limit(path, str(client_ip))
        if retry_after is not None:
            response = JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": (
                        "Rate limit exceeded. Please retry later."
                    ),
                },
                status_code=429,
                headers={
                    "Retry-After": str(retry_after),
                    "Cache-Control": "no-store",
                    **cors_headers,
                },
            )
            await response(scope, receive, send)
            return

        # Enforce optional RFC 7591 Initial Access Token on POST /register.
        if self.dcr_token and path == "/register" and method == "POST":
            provided = self._extract_bearer(headers)
            if not provided or not hmac.compare_digest(
                provided.encode("utf-8"), self.dcr_token.encode("utf-8")
            ):
                response = JSONResponse(
                    {
                        "error": "invalid_token",
                        "error_description": (
                            "A valid Bearer initial access token is required "
                            "for client registration."
                        ),
                    },
                    status_code=401,
                    headers={
                        "WWW-Authenticate": 'Bearer realm="mcp-dcr"',
                        "Cache-Control": "no-store",
                        **cors_headers,
                    },
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


def build_oauth_components(
    provider: GoogleOAuthProvider,
) -> Tuple[AuthSettings, TokenVerifier, List[Route]]:
    """Builds AuthSettings, TokenVerifier, and custom callback route for Server."""
    auth_settings = AuthSettings(
        issuer_url=AnyHttpUrl(provider.issuer_url),
        resource_server_url=AnyHttpUrl(provider.resource_server_url),
        validate_token_resource=True,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=provider.google_scopes,
            default_scopes=provider.google_scopes,
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=provider.google_scopes,
    )
    verifier = ProviderTokenVerifier(provider)
    routes = [
        Route(
            OAUTH_CALLBACK_PATH,
            endpoint=provider.handle_oauth_callback,
            methods=["GET"],
        )
    ]
    return auth_settings, verifier, routes
