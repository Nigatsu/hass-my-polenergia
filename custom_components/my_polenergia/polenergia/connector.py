"""OAuth2 connector for PolEnergia API."""

import asyncio
import base64
from datetime import UTC, datetime, timedelta
import hashlib
import logging
import re
import secrets
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import aiohttp

from .const import (
    API_BASE_URL,
    AUTH_LOGIN_URL,
    AUTH_TOKEN_URL,
    CLIENT_ID,
    REDIRECT_URI,
    RESPONSE_TYPE,
    SCOPE,
    USER_AGENT,
)
from .errors import (
    PolEnergiaAPIError,
    PolEnergiaAuthorizationError,
    PolEnergiaConnectionError,
)

_LOGGER = logging.getLogger(__name__)

# Per-request timeout. Applied to individual requests rather than the session,
# because an injected HA-managed session is not ours to configure.
_REQUEST_TIMEOUT_SECONDS = 30
_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_SECONDS)

_AUTH_HOST = urlparse(AUTH_LOGIN_URL).hostname
_API_HOST = urlparse(API_BASE_URL).hostname


def _timeout_message(host: str | None) -> str:
    """Describe a request that got no answer at all.

    aiohttp signals its ``total`` timeout with a bare ``TimeoutError`` whose
    message is empty, so the host has to be named here or the user sees nothing.
    """
    return (
        f"{host} did not respond within {_REQUEST_TIMEOUT_SECONDS} s "
        "(Polenergia service appears to be down)"
    )


def _http_error_message(host: str | None, status: int, reason: str | None) -> str:
    """Describe an HTTP error status without echoing the request URL (it may carry PII)."""
    return f"{host} returned HTTP {status} {reason or ''}".rstrip()


class PolEnergiaConnector:
    """Handles OAuth2 authentication and HTTP requests to PolEnergia API."""

    def __init__(self, session: aiohttp.ClientSession | None = None):
        """Initialize the connector.

        If ``session`` is provided (e.g. an HA-managed session), it is used as-is
        and never closed by this connector — its lifecycle belongs to the owner.
        If omitted, the connector creates and owns its own session (used by the
        standalone scripts in ``dev/``).
        """
        self._session: aiohttp.ClientSession | None = session
        self._owns_session: bool = session is None
        self._access_token: str | None = None
        self._token_expiry: datetime | None = None
        # Overlapping logins (a "Check now" press during a scheduled poll, a
        # statistics service during either) must not interleave: the identity
        # server binds each authorization code to one PKCE verifier and one
        # cookie-backed login session.
        self._auth_lock = asyncio.Lock()

    async def __aenter__(self) -> "PolEnergiaConnector":
        """Open an owned session if one is needed."""
        await self._ensure_session()
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        """Close the session if this connector owns it."""
        await self.close()

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """The session to use, creating an owned one if none was injected."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers={"User-Agent": USER_AGENT})
            self._owns_session = True
        return self._session

    async def close(self) -> None:
        """Close the session and clear token state.

        Only an owned (self-created) session is actually closed; an injected
        HA-managed session is left open for its owner to dispose of.
        """
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()
            self._session = None
        self._access_token = None
        self._token_expiry = None

    def _generate_pkce_pair(self) -> tuple[str, str]:
        code_verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("utf-8").rstrip("=")
        challenge_bytes = hashlib.sha256(code_verifier.encode("utf-8")).digest()
        code_challenge = base64.urlsafe_b64encode(challenge_bytes).decode("utf-8").rstrip("=")
        return code_verifier, code_challenge

    def _extract_csrf_token(self, html: str) -> str | None:
        patterns = [
            r'name="__RequestVerificationToken"[^>]*value="([^"]+)"',
            r'value="([^"]+)"[^>]*name="__RequestVerificationToken"',
        ]
        for pattern in patterns:
            match = re.search(pattern, html, re.IGNORECASE)
            if match:
                return match.group(1)
        return None

    async def authenticate(self, username: str, password: str) -> bool:
        """Authenticate with PolEnergia using the OAuth2 PKCE flow.

        Only ``SCOPE`` is requested. Asking additionally for ``offline_access``
        was tested against the live server on 2026-09-19 and is refused — the
        authorize step simply never returns a ``code`` — so there is no refresh
        token and every poll performs a full login. See CLAUDE.md section 4;
        ``dev/check_offline_access.py`` re-runs the check.
        """
        async with self._auth_lock:
            return await self._authenticate(username, password)

    async def _authenticate(self, username: str, password: str) -> bool:
        """One login attempt. Callers hold ``_auth_lock``."""
        session = await self._ensure_session()

        try:
            code_verifier, code_challenge = self._generate_pkce_pair()
            state = secrets.token_urlsafe(16)

            auth_params = {
                "client_id": CLIENT_ID,
                "redirect_uri": REDIRECT_URI,
                "response_type": RESPONSE_TYPE,
                "scope": SCOPE,
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "response_mode": "query",
            }
            return_url = f"/connect/authorize/callback?{urlencode(auth_params)}"

            # Load login page to get CSRF token
            async with session.get(
                AUTH_LOGIN_URL,
                params={"ReturnUrl": return_url},
                headers={"User-Agent": USER_AGENT},
                timeout=_REQUEST_TIMEOUT,
            ) as response:
                if response.status != 200:
                    # The login page never depends on the credentials, so any
                    # error here is the server's, not the user's.
                    raise PolEnergiaConnectionError(
                        _http_error_message(_AUTH_HOST, response.status, response.reason)
                    )
                html = await response.text()
                csrf_token = self._extract_csrf_token(html)

            # Submit credentials
            login_data = {
                "ReturnUrl": return_url,
                "ClientId": CLIENT_ID,
                "Email": username,
                "Password": password,
                "button": "login",
            }
            if csrf_token:
                login_data["__RequestVerificationToken"] = csrf_token

            async with session.post(
                AUTH_LOGIN_URL,
                data=login_data,
                allow_redirects=True,
                headers={"User-Agent": USER_AGENT},
                timeout=_REQUEST_TIMEOUT,
            ) as response:
                final_url = str(response.url)
                parsed_url = urlparse(final_url)
                query_params = parse_qs(parsed_url.query)

                if "code" in query_params:
                    auth_code = query_params["code"][0]
                    returned_state = query_params.get("state", [None])[0]
                    if returned_state != state:
                        raise PolEnergiaAuthorizationError("State parameter mismatch (CSRF protection)")
                    return await self._exchange_code_for_token(
                        session, auth_code, code_verifier
                    )

                error = query_params.get("error", [None])[0]
                if error:
                    raise PolEnergiaAuthorizationError(f"OAuth error: {error}")
                raise PolEnergiaAuthorizationError("Could not obtain authorization code")

        except TimeoutError as err:
            raise PolEnergiaConnectionError(_timeout_message(_AUTH_HOST)) from err
        except aiohttp.ClientError as err:
            raise PolEnergiaConnectionError(f"Cannot reach {_AUTH_HOST}: {err}") from err
        except (PolEnergiaAuthorizationError, PolEnergiaConnectionError):
            raise
        except Exception as err:
            # Not evidence of a wrong password: reporting it as one would start
            # HA's reauth flow and stop all retries.
            raise PolEnergiaAPIError(
                f"Unexpected response from {_AUTH_HOST}: {type(err).__name__}: {err}"
            ) from err

    async def _exchange_code_for_token(
        self, session: aiohttp.ClientSession, auth_code: str, code_verifier: str
    ) -> bool:
        token_data = {
            "client_id": CLIENT_ID,
            "code": auth_code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
        }

        try:
            async with session.post(
                AUTH_TOKEN_URL,
                data=token_data,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": USER_AGENT,
                },
                timeout=_REQUEST_TIMEOUT,
            ) as response:
                if response.status >= 500:
                    raise PolEnergiaConnectionError(
                        _http_error_message(_AUTH_HOST, response.status, response.reason)
                    )
                if response.status != 200:
                    response_text = await response.text()
                    _LOGGER.error("Token exchange failed: %s - %s", response.status, response_text[:200])
                    raise PolEnergiaAuthorizationError(f"Token exchange failed with status {response.status}")

                token_response = await response.json()

                self._access_token = token_response.get("access_token")
                if not self._access_token:
                    raise PolEnergiaAuthorizationError("No access token received")

                expires_in = token_response.get("expires_in", 1800)
                self._token_expiry = datetime.now(tz=UTC) + timedelta(seconds=expires_in)

                _LOGGER.info("Authenticated successfully (token expires in %ds)", expires_in)
                return True

        except aiohttp.ClientError as err:
            raise PolEnergiaConnectionError(f"Token exchange connection failed: {err}") from err

    def _is_token_expired(self) -> bool:
        if not self._token_expiry:
            return True
        return datetime.now(tz=UTC) >= self._token_expiry - timedelta(minutes=5)

    async def _ensure_valid_token(self) -> None:
        """Guarantee a usable access token, or hand the caller back to re-login."""
        if not self._access_token or self._is_token_expired():
            raise PolEnergiaAuthorizationError("Access token expired or missing")

    async def get(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        """Make authenticated GET request to API.

        The return type is the decoded JSON body, which Polenergia serves as
        either a bare array or an envelope object depending on the endpoint.
        """
        session = await self._ensure_session()
        await self._ensure_valid_token()

        url = f"{API_BASE_URL}/{endpoint.lstrip('/')}"
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "User-Agent": USER_AGENT,
        }

        try:
            async with session.get(
                url, params=params, headers=headers, timeout=_REQUEST_TIMEOUT
            ) as response:
                if response.status == 401:
                    raise PolEnergiaAuthorizationError("Access token rejected (401)")
                if response.status >= 500 or response.status == 429:
                    raise PolEnergiaConnectionError(
                        _http_error_message(_API_HOST, response.status, response.reason)
                    )
                if response.status >= 400:
                    raise PolEnergiaAPIError(
                        f"{endpoint}: "
                        + _http_error_message(_API_HOST, response.status, response.reason)
                    )
                return await response.json()

        except TimeoutError as err:
            raise PolEnergiaConnectionError(_timeout_message(_API_HOST)) from err
        except aiohttp.ClientError as err:
            raise PolEnergiaConnectionError(f"Cannot reach {_API_HOST}: {err}") from err

    @property
    def access_token(self) -> str | None:
        """Current access token, if any (read-only)."""
        return self._access_token

    @property
    def is_authenticated(self) -> bool:
        """Whether a usable access token is held right now."""
        return self._access_token is not None and not self._is_token_expired()
