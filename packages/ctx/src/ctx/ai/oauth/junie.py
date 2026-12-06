"""Junie CLI (JetBrains Junie) credentials.

Junie CLI authenticates against a JetBrains Account (JBA) OAuth2 server and
then uses the resulting ``id_token`` *directly* as the Bearer token for the
ingrazzio inference gateway (``https://ingrazzio-cloud-prod.labs.jb.gg``).
No license-exchange round trip is needed: the gateway resolves the license
from the token plus a few ``X-*-License`` headers.

Gateway surface (verified against the live service):

* ``GET  /auth/test``            - account/license check (``licenseType``,
  ``active``, ``balanceLeft``)
* ``GET  /v1/models``            - model listing, one vendor per ``X-LLM-Model``
  header (``openai``, ``anthropic``, ``grok``)
* ``POST /v1/chat/completions``  - OpenAI Chat Completions wire
* ``POST /v1/responses``         - OpenAI Responses wire (``gpt-6*`` models)
* ``POST /v1/messages``          - Anthropic Messages wire

The free tier (``licenseType "GZL"``, Junie Lite) is unlocked by sending
``X-Forced-License-Free: 2`` and only serves ``gpt-6-luna``; every other model
answers ``477 Out of quota``.  Paid licenses omit that header and get the full
listing.  :func:`junie_provider_headers` builds the header set for the
transport, :func:`list_junie_models` probes which catalog entries the current
license can actually run.

Credential sources, in priority order:

1. ``JUNIE_API_KEY`` env var - a ready-made token (JBA ``id_token``/JWT or a
   ``perm-*`` key from https://junie.jetbrains.com/cli).
2. CTX cache ``~/.ctx/junie_auth.json`` - refreshed JBA tokens + license info.
3. Native Junie CLI session - the refresh token lives in the OS secret service
   (gnome-keyring item ``junie-cli:jb-account-stored`` on Linux).  We import it
   lazily: the first refresh writes the rotated tokens into the CTX cache so the
   keyring is not written back.

Login (``junie_login``) mirrors Junie's own browser flow: authorization code +
PKCE (``client_id=junie-cli``, scope ``offline_access openid jb-authn-service``)
handed off through ``https://junie.jetbrains.com/cli-auth``, which redirects to
a local ``http://localhost:<port>`` callback (ports 62345-62364, like Junie).
"""

from __future__ import annotations

import asyncio
import base64 as b64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from ctx.core.paths import get_config_dir

log = logging.getLogger("ai.oauth.junie")

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

_JBA_BASE = "https://oauth.account.jetbrains.com"
_LOGIN_URL = "https://junie.jetbrains.com/cli-auth"
_TOKEN_URL = f"{_JBA_BASE}/oauth2/token"
_USERINFO_URL = f"{_JBA_BASE}/api/rest/oauth2/userinfo"
_CLIENT_ID = "junie-cli"
_SCOPE = "offline_access openid jb-authn-service"

# Junie CLI's own callback port range.
_CALLBACK_PORT_START = 62345
_CALLBACK_PORT_END = 62364

_INGRAZZIO_BASE = "https://ingrazzio-cloud-prod.labs.jb.gg"
_AUTH_TEST_URL = f"{_INGRAZZIO_BASE}/auth/test"
_MODELS_PATH = "/v1/models"
_GOOGLE_MODELS_PATH = "/llm/google/v1/models"
_CHAT_PATH = "/v1/chat/completions"
_RESPONSES_PATH = "/v1/responses"
_MESSAGES_PATH = "/v1/messages"

_REQUEST_TIMEOUT = 30
_REFRESH_BUFFER_S = 300  # treat tokens expiring within 5 min as stale

# Free Junie Lite tier serves exactly one model through the OpenAI route.
_JUNIE_LITE_MODEL = "gpt-6-luna"
# gpt-6* rejects tools + reasoning_effort on /chat/completions; /responses
# accepts both.  Everything else (and Anthropic/Grok) uses its native wire.
_RESPONSES_PREFIX = "gpt-6"

# Secret-service coordinates used by Junie's LinuxSecretServiceStorage.
_SECRET_SERVICE = "junie-cli"
_SECRET_ACCOUNT = (
    "bc1e8660744d7c12a502162a3f7f45043270a8e636d84e4ffcec1d7d223960fcjb-account-stored"
)

# Static client identity headers Junie CLI sends (``X-Client-Execution-Id`` is
# a per-process UUID).
_CLIENT_HEADERS: dict[str, str] = {
    "User-Agent": "junie-cli:26.11.3",
    "Grazie-Agent": '{"name":"junie:cli","version":"4171.7:4171.7"}',
    "X-Client-Feature-Id": "junie",
    "X-Client-Execution-Id": str(uuid.uuid4()),
}

_FREE_LICENSE_HEADERS: dict[str, str] = {
    "X-Forced-License-Free": "2",
    "X-Accept-EAP-License": "false",
    "X-Accept-Release-License": "false",
}

_PAID_LICENSE_HEADERS: dict[str, str] = {
    "X-Accept-EAP-License": "false",
    "X-Accept-Release-License": "true",
}

# Vendor listing routes: ``X-LLM-Model`` selector + wire protocol of the models
# it returns.  Google is Vertex-native (``/llm/google/v1/models``) and has no
# OpenAI-compatible route, so those models are not exposed to ctx.
_VENDORS: dict[str, str] = {"openai": "openai", "anthropic": "anthropic", "grok": "grok"}
_VENDOR_WIRE: dict[str, str] = {
    "openai": _CHAT_PATH,
    "anthropic": _MESSAGES_PATH,
    "grok": _CHAT_PATH,
}


@dataclass
class JunieCredentials:
    """JBA OAuth tokens plus the license info ingrazzio reports for them."""

    refresh: str
    access: str
    id_token: str
    expires_at: float  # epoch seconds for the JBA tokens
    account_id: str | None = None
    email: str | None = None
    license_type: str = ""
    license_active: bool = False
    license_free: bool = True  # True → send X-Forced-License-Free
    balance_left: float | None = None
    balance_unit: str = ""
    license_checked_at: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def token(self) -> str:
        """Bearer token for the gateway (the OIDC ``id_token``)."""
        return self.id_token or self.access


# ---------------------------------------------------------------------------
# JWT helpers
# ---------------------------------------------------------------------------


def _decode_jwt_payload(token: str) -> dict[str, Any] | None:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        return json.loads(b64.urlsafe_b64decode(payload.encode()))
    except Exception:  # noqa: BLE001
        return None


def _jwt_exp(token: str) -> float | None:
    payload = _decode_jwt_payload(token)
    if not payload:
        return None
    exp = payload.get("exp")
    return float(exp) if isinstance(exp, (int, float)) else None


def _is_oauth_access_token(token: str) -> bool:
    """True for OAuth access tokens (carry ``scope``) rather than ``id_token``s.

    ingrazzio resolves the license from the id_token only, so an access token
    stored as the bearer token would authenticate but report no license.
    """
    claims = _decode_jwt_payload(token)
    return bool(claims and isinstance(claims.get("scope"), str))


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def get_junie_auth_path() -> Path:
    return get_config_dir() / "junie_auth.json"


def get_junie_native_path() -> Path:
    """Junie CLI's own credential file (BYOK settings live here too)."""
    return Path.home() / ".junie" / "secure_credentials.json"


def _creds_from_dict(data: dict[str, Any]) -> JunieCredentials | None:
    refresh = str(data.get("refresh") or "")
    access = str(data.get("access") or "")
    id_token = str(data.get("id_token") or "")
    if not refresh and not id_token and not access:
        return None
    return JunieCredentials(
        refresh=refresh,
        access=access,
        id_token=id_token,
        expires_at=float(data.get("expires_at") or 0.0),
        account_id=data.get("account_id"),
        email=data.get("email"),
        license_type=str(data.get("license_type") or ""),
        license_active=bool(data.get("license_active") or False),
        license_free=bool(data.get("license_free", True)),
        balance_left=(
            float(data["balance_left"])
            if isinstance(data.get("balance_left"), (int, float))
            else None
        ),
        balance_unit=str(data.get("balance_unit") or ""),
        license_checked_at=float(data.get("license_checked_at") or 0.0),
    )


def load_junie_credentials() -> JunieCredentials | None:
    """Load CTX-cached credentials, falling back to the Junie CLI keyring."""
    env_key = os.environ.get("JUNIE_API_KEY", "").strip()
    path = get_junie_auth_path()
    if path.exists():
        try:
            creds = _creds_from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError, TypeError):
            creds = None
        if creds is not None:
            if env_key:
                creds.id_token = env_key
                creds.access = ""
                creds.expires_at = _jwt_exp(env_key) or 0.0
            return creds
    native = _load_native_credentials()
    if native is not None:
        if env_key:
            native.id_token = env_key
            native.access = ""
            native.expires_at = _jwt_exp(env_key) or 0.0
        return native
    if env_key:
        return JunieCredentials(
            refresh="", access="", id_token=env_key, expires_at=_jwt_exp(env_key) or 0.0
        )
    return None


def save_junie_credentials(creds: JunieCredentials) -> None:
    path = get_junie_auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "refresh": creds.refresh,
        "access": creds.access,
        "id_token": creds.id_token,
        "expires_at": creds.expires_at,
        "account_id": creds.account_id,
        "email": creds.email,
        "license_type": creds.license_type,
        "license_active": creds.license_active,
        "license_free": creds.license_free,
        "balance_left": creds.balance_left,
        "balance_unit": creds.balance_unit,
        "license_checked_at": creds.license_checked_at,
    }
    data = {k: v for k, v in data.items() if v not in (None, "", 0, 0.0)}
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def clear_junie_credentials() -> None:
    path = get_junie_auth_path()
    if path.exists():
        with contextlib.suppress(OSError):
            path.unlink()


def is_junie_logged_in() -> bool:
    return load_junie_credentials() is not None


def _cached_license_free() -> bool:
    """Fast, no-subprocess read of the cached free/paid verdict.

    Used when building provider headers: defaults to the free tier when the
    cache says nothing, so an unauthenticated or freshly logged-in session
    still gets headers that work.
    """
    try:
        data = json.loads(get_junie_auth_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    return bool(data.get("license_free", True))


# ---------------------------------------------------------------------------
# Native Junie CLI credentials (OS secret service)
# ---------------------------------------------------------------------------


def _secret_tool_lookup() -> dict[str, Any] | None:
    """Read the ``jb-account-stored`` secret via ``secret-tool`` (sync)."""
    try:
        out = subprocess.run(
            ["secret-tool", "lookup", "service", _SECRET_SERVICE, "account", _SECRET_ACCOUNT],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    try:
        data = json.loads(out.stdout)
    except json.JSONDecodeError:
        return None
    jb = data.get("jbAccount") if isinstance(data, dict) else None
    return jb if isinstance(jb, dict) else None


def _load_native_credentials() -> JunieCredentials | None:
    jb = _secret_tool_lookup()
    if not jb:
        return None
    refresh = str(jb.get("refresh_token") or "")
    access = str(jb.get("access_token") or "")
    id_token = str(jb.get("id_token") or "")
    if not refresh and not id_token:
        return None
    return JunieCredentials(
        refresh=refresh,
        access=access,
        id_token=id_token or access,
        expires_at=0.0,  # refresh on first use; the refresh token is durable
        email=jb.get("email"),
        account_id=str(jb.get("id") or "") or None,
    )


# ---------------------------------------------------------------------------
# Header helpers
# ---------------------------------------------------------------------------


def license_headers(free: bool) -> dict[str, str]:
    return dict(_FREE_LICENSE_HEADERS if free else _PAID_LICENSE_HEADERS)


def junie_headers(
    token: str,
    *,
    free: bool | None = None,
    vendor: str = "openai",
    stream: bool = True,
    listing: bool = True,
) -> dict[str, str]:
    """Full ingrazzio header set for ``token``.

    ``free`` defaults to the cached license verdict.  ``listing`` adds the
    ``X-Keep-Path`` header the gateway needs to serve ``/v1/models`` with the
    vendor-specific path intact.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream" if stream else "application/json",
        **_CLIENT_HEADERS,
        **license_headers(_cached_license_free() if free is None else free),
        "X-LLM-Model": vendor,
    }
    if vendor == "openai" or vendor == "grok":
        headers["Openai-Version"] = "2020-11-07"
    if vendor == "anthropic":
        headers["anthropic-version"] = "2023-06-01"
    if listing:
        headers["X-Keep-Path"] = "true"
    return headers


def junie_provider_headers() -> dict[str, str]:
    """Headers for the ctx transport (provider catalog).

    Static per process by design: the license mode is read once from the
    credential cache, so a paid login gets the paid header set and the free
    tier the lite one.
    """
    headers = {
        **_CLIENT_HEADERS,
        **license_headers(_cached_license_free()),
        "Openai-Version": "2020-11-07",
        "X-LLM-Model": "openai",
        "X-Keep-Path": "true",
    }
    return headers


# ---------------------------------------------------------------------------
# Token refresh / license check
# ---------------------------------------------------------------------------


async def _post_form(url: str, data: dict[str, str]) -> dict[str, Any]:
    import aiohttp

    async with (
        aiohttp.ClientSession() as session,
        session.post(
            url,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT),
        ) as resp,
    ):
        text = await resp.text()
        if resp.status >= 400:
            raise RuntimeError(f"Junie token request failed ({resp.status}): {text[:300]}")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid Junie token response: {text[:200]}") from exc


def _post_form_sync(url: str, data: dict[str, str]) -> dict[str, Any]:
    import urllib.request

    req = urllib.request.Request(
        url,
        data=urlencode(data).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=_REQUEST_TIMEOUT) as resp:
        return json.loads(resp.read())


async def _get_json(url: str, headers: dict[str, str]) -> tuple[int, Any]:
    import aiohttp

    async with (
        aiohttp.ClientSession() as session,
        session.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT)
        ) as resp,
    ):
        text = await resp.text()
        try:
            return resp.status, json.loads(text) if text else None
        except json.JSONDecodeError:
            return resp.status, text[:300]


def _expires_at(data: dict[str, Any]) -> float:
    expires_in = data.get("expires_in")
    if isinstance(expires_in, (int, float)):
        return time.time() + float(expires_in)
    return time.time() + 3600


def _account_from_id_token(id_token: str) -> tuple[str | None, str | None]:
    payload = _decode_jwt_payload(id_token) or {}
    auth = (
        payload.get("https://api.jetbrains.com/auth")
        or payload.get("https://api.jetbrains.ai/auth")
        or {}
    )
    account_id = payload.get("jba_account_id") or auth.get("account_id")
    email = payload.get("email") or payload.get("preferred_username")
    return (str(account_id) if account_id else None), (str(email) if email else None)


async def _refresh_jba(creds: JunieCredentials) -> JunieCredentials:
    data = await _post_form(
        _TOKEN_URL,
        {"grant_type": "refresh_token", "refresh_token": creds.refresh, "client_id": _CLIENT_ID},
    )
    access = str(data.get("access_token") or "")
    refresh = str(data.get("refresh_token") or creds.refresh)
    id_token = str(data.get("id_token") or creds.id_token)
    if not access and not id_token:
        raise RuntimeError("Junie refresh response missing tokens")
    account_id, email = _account_from_id_token(id_token)
    return JunieCredentials(
        refresh=refresh,
        access=access or creds.access,
        id_token=id_token,
        expires_at=_expires_at(data),
        account_id=account_id or creds.account_id,
        email=email or creds.email,
        license_type=creds.license_type,
        license_active=creds.license_active,
        license_free=creds.license_free,
        balance_left=creds.balance_left,
        balance_unit=creds.balance_unit,
        license_checked_at=creds.license_checked_at,
    )


async def _fetch_auth_info(creds: JunieCredentials) -> dict[str, Any] | None:
    """Check ``/auth/test`` for the active license.

    Queries without license headers first (paid licenses answer here), then
    with ``X-Forced-License-Free`` (the Junie Lite tier).
    """
    token = creds.token
    if not token:
        return None
    for free in (False, True):
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            **_CLIENT_HEADERS,
            **license_headers(free),
        }
        try:
            status, payload = await _get_json(_AUTH_TEST_URL, headers)
        except Exception as exc:  # noqa: BLE001
            log.debug("Junie /auth/test failed: %s", exc)
            return None
        if status != 200 or not isinstance(payload, dict):
            continue
        if payload.get("active") and str(payload.get("licenseType") or "NONE") != "NONE":
            payload["_free"] = free
            return payload
    return None


def _apply_auth_info(creds: JunieCredentials, info: dict[str, Any] | None) -> JunieCredentials:
    creds.license_checked_at = time.time()
    if not info:
        return creds
    creds.license_type = str(info.get("licenseType") or "")
    creds.license_active = bool(info.get("active"))
    creds.license_free = bool(info.get("_free", True))
    balance = info.get("balanceLeft")
    creds.balance_left = float(balance) if isinstance(balance, (int, float)) else None
    creds.balance_unit = str(info.get("balanceUnit") or "")
    return creds


async def get_valid_junie_credentials() -> JunieCredentials | None:
    """Return credentials with a usable ``id_token`` for the gateway."""
    creds = load_junie_credentials()
    if creds is None:
        return None

    env_key = os.environ.get("JUNIE_API_KEY", "").strip()
    if env_key:
        # Static key (perm-* or a pasted JWT): nothing to refresh.
        creds.id_token = env_key
        creds.access = ""
        creds.expires_at = _jwt_exp(env_key) or creds.expires_at
        creds.license_free = _cached_license_free()
        return creds

    stale = creds.expires_at <= time.time() + _REFRESH_BUFFER_S
    if stale or not creds.token:
        if not creds.refresh:
            return None
        try:
            creds = await _refresh_jba(creds)
        except Exception as exc:  # noqa: BLE001
            log.debug("Junie token refresh failed: %s", exc)
            return None

    if time.time() - creds.license_checked_at > 3600:
        creds = _apply_auth_info(creds, await _fetch_auth_info(creds))

    save_junie_credentials(creds)
    return creds


async def get_valid_junie_token() -> str | None:
    creds = await get_valid_junie_credentials()
    return creds.token if creds else None


def get_valid_junie_token_sync() -> str | None:
    """Sync token getter for provider init / model catalog.

    Refreshes the JBA tokens inline when they are stale, so the returned
    ``id_token`` is valid rather than merely present.
    """
    env_key = os.environ.get("JUNIE_API_KEY", "").strip()
    if env_key:
        return env_key
    creds = load_junie_credentials()
    if creds is None:
        return None
    if creds.refresh and creds.expires_at <= time.time() + _REFRESH_BUFFER_S:
        try:
            data = _post_form_sync(
                _TOKEN_URL,
                {
                    "grant_type": "refresh_token",
                    "refresh_token": creds.refresh,
                    "client_id": _CLIENT_ID,
                },
            )
            creds.access = str(data.get("access_token") or creds.access)
            creds.refresh = str(data.get("refresh_token") or creds.refresh)
            creds.id_token = str(data.get("id_token") or creds.id_token)
            creds.expires_at = _expires_at(data)
            account_id, email = _account_from_id_token(creds.id_token)
            creds.account_id = account_id or creds.account_id
            creds.email = email or creds.email
            save_junie_credentials(creds)
        except Exception as exc:  # noqa: BLE001
            log.debug("Junie sync token refresh failed: %s", exc)
    return creds.token or None


def get_junie_account_summary() -> dict[str, Any] | None:
    """Human-readable status for ``ctx auth status`` style output."""
    creds = load_junie_credentials()
    if creds is None:
        return None
    return {
        "email": creds.email,
        "account_id": creds.account_id,
        "license_type": creds.license_type,
        "license_active": creds.license_active,
        "license_free": creds.license_free,
        "balance": creds.balance_left,
        "balance_unit": creds.balance_unit,
    }


# ---------------------------------------------------------------------------
# Login (JBA OAuth2 authorization-code + PKCE, via junie cli-auth)
# ---------------------------------------------------------------------------


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = b64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _exchange_code_sync(
    code: str, verifier: str, redirect_uri: str
) -> tuple[str, str, str, float]:
    data = _post_form_sync(
        _TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": _CLIENT_ID,
            "code_verifier": verifier,
        },
    )
    access = str(data.get("access_token") or "")
    refresh = str(data.get("refresh_token") or "")
    id_token = str(data.get("id_token") or "")
    if not refresh or not id_token:
        raise RuntimeError("Junie login response missing tokens")
    return access, refresh, id_token, _expires_at(data)


def _bind_callback_server(handler_cls: type) -> Any:
    from http.server import HTTPServer

    last_error: Exception | None = None
    for port in range(_CALLBACK_PORT_START, _CALLBACK_PORT_END + 1):
        try:
            return HTTPServer(("localhost", port), handler_cls)
        except OSError as exc:
            last_error = exc
    raise RuntimeError(
        f"Cannot bind Junie OAuth callback on ports "
        f"{_CALLBACK_PORT_START}-{_CALLBACK_PORT_END}: {last_error}"
    )


async def login(on_auth_url: Any | None = None) -> JunieCredentials:
    """Run the Junie browser OAuth flow and store credentials.

    ``on_auth_url(url)`` is called with the authorize URL so the caller can
    open a browser.  A localhost callback server receives the redirect.
    """
    import threading
    from http.server import BaseHTTPRequestHandler

    loop = asyncio.get_running_loop()
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)
    result: dict[str, str] = {}
    callback: asyncio.Future[None] = loop.create_future()

    def _resolved() -> None:
        if not callback.done():
            callback.set_result(None)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            params = parse_qs(parsed.query)
            code = params.get("code", [None])[0]
            st = params.get("state", [None])[0]
            error = params.get("error", [None])[0]
            if error:
                result["error"] = error
                self._reply(400, "Junie login failed", f"{error}. You can close this window.")
                loop.call_soon_threadsafe(_resolved)
                return
            if code and (st is None or st == state):
                result["code"] = code
                self._reply(200, "Junie login complete", "Return to ctx.")
                loop.call_soon_threadsafe(_resolved)
                return
            self._reply(400, "Junie login failed", "Missing authorization code.")

        def _reply(self, status: int, title: str, body: str) -> None:
            html = f"<html><body><h2>{title}</h2><p>{body}</p></body></html>".encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = _bind_callback_server(Handler)
    port = server.server_address[1]
    redirect_uri = f"http://localhost:{port}"

    params = {
        "client_id": _CLIENT_ID,
        "scope": _SCOPE,
        "state": state,
        "code_challenge": challenge,
        "redirect_uri": redirect_uri,
    }
    auth_url = f"{_LOGIN_URL}?{urlencode(params)}"

    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    thread.start()

    if on_auth_url:
        with contextlib.suppress(Exception):
            on_auth_url(auth_url)

    try:
        await asyncio.wait_for(callback, timeout=300)
    except TimeoutError:
        raise TimeoutError("Junie OAuth login timed out") from None
    finally:
        server.shutdown()
        server.server_close()

    if result.get("error"):
        raise RuntimeError(f"Junie OAuth login failed: {result['error']}")
    code = result.get("code")
    if not code:
        raise RuntimeError("Junie OAuth login missing authorization code")

    access, refresh, id_token, expires_at = await asyncio.to_thread(
        _exchange_code_sync, code, verifier, redirect_uri
    )
    account_id, email = _account_from_id_token(id_token)
    if not email:
        with contextlib.suppress(Exception):
            email, account_id = await _fetch_userinfo(access) or (email, account_id)
    creds = JunieCredentials(
        refresh=refresh,
        access=access,
        id_token=id_token,
        expires_at=expires_at,
        account_id=account_id,
        email=email,
    )
    creds = _apply_auth_info(creds, await _fetch_auth_info(creds))
    save_junie_credentials(creds)
    return creds


async def _fetch_userinfo(access_token: str) -> tuple[str | None, str | None]:
    if not access_token:
        return None, None
    try:
        status, payload = await _get_json(
            _USERINFO_URL,
            {"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
    except Exception:  # noqa: BLE001
        return None, None
    if status != 200 or not isinstance(payload, dict):
        return None, None
    email = payload.get("email") or payload.get("preferred_username")
    return (str(email) if email else None), (
        str(payload.get("sub")) if payload.get("sub") else None
    )


async def logout() -> None:
    clear_junie_credentials()


# ---------------------------------------------------------------------------
# Model catalog
# ---------------------------------------------------------------------------

# Probe cache: the gateway lists every model the license *could* route, but the
# free tier only answers 200 for gpt-6-luna and 477 "Out of quota" elsewhere.
_PROBE_CACHE = "junie_probe.json"
_PROBE_TTL_S = 24 * 3600
_PROBE_MAX_TOKENS = 8

_NON_CHAT_MARKERS = ("embedding", "whisper", "transcribe", "tts", "dall-e", "moderation")


def _probe_cache_path() -> Path:
    from ctx.ai.model_fetcher import _get_cache_dir

    return _get_cache_dir() / _PROBE_CACHE


def _read_probe_cache() -> dict[str, Any]:
    try:
        data = json.loads(_probe_cache_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if time.time() - float(data.get("fetched_at", 0)) > _PROBE_TTL_S:
        return {}
    results = data.get("results")
    return results if isinstance(results, dict) else {}


def _write_probe_cache(results: dict[str, Any]) -> None:
    path = _probe_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"fetched_at": time.time(), "results": results}), encoding="utf-8"
        )
    except OSError:
        pass


def _wire_path(vendor: str, model_id: str) -> str:
    if vendor == "anthropic":
        return _MESSAGES_PATH
    if model_id.startswith(_RESPONSES_PREFIX):
        return _RESPONSES_PATH
    return _CHAT_PATH


def _base_url_for_api(api: str) -> str:
    """Transport root for a wire protocol.

    The OpenAI SDKs append ``/responses`` or ``/chat/completions`` to
    ``base_url`` (so it must include ``/v1``), while the Anthropic SDK posts to
    an absolute ``/v1/messages`` path (so its root must not).
    """
    return _INGRAZZIO_BASE if api == "anthropic" else f"{_INGRAZZIO_BASE}/v1"


def _api_for(vendor: str, model_id: str) -> str:
    if vendor == "anthropic":
        return "anthropic"
    if _wire_path(vendor, model_id) == _RESPONSES_PATH:
        return "openai-responses"
    return "openai-sdk"


def _probe_body(path: str, model_id: str) -> dict[str, Any]:
    if path == _RESPONSES_PATH:
        return {"model": model_id, "input": "hi", "max_output_tokens": 16, "store": False}
    if path == _MESSAGES_PATH:
        return {
            "model": model_id,
            "max_tokens": _PROBE_MAX_TOKENS,
            "messages": [{"role": "user", "content": "hi"}],
        }
    return {
        "model": model_id,
        "messages": [{"role": "user", "content": "hi"}],
        "max_completion_tokens": _PROBE_MAX_TOKENS,
        "stream": False,
    }


async def _probe_model(
    session: Any, model: dict[str, Any], token: str, free: bool
) -> tuple[str, bool]:
    import aiohttp

    key = f"{model['vendor']}:{model['id']}"
    url = f"{_INGRAZZIO_BASE}{model['path']}"
    headers = junie_headers(token, free=free, vendor=model["vendor"], stream=False, listing=False)
    try:
        async with session.post(
            url,
            json=_probe_body(model["path"], model["id"]),
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=20),
        ) as resp:
            await resp.read()
            return key, resp.status == 200
    except Exception:  # noqa: BLE001
        return key, False


async def _filter_usable_models(
    models: list[dict[str, Any]], token: str, free: bool
) -> list[dict[str, Any]]:
    """Probe the listings and keep only models the current license can run."""
    import aiohttp

    cached = _read_probe_cache()
    todo = [m for m in models if f"{m['vendor']}:{m['id']}" not in cached]
    results = dict(cached)
    if todo:
        async with aiohttp.ClientSession() as session:
            verdicts = await asyncio.gather(*(_probe_model(session, m, token, free) for m in todo))
        for key, ok in verdicts:
            results[key] = ok
        _write_probe_cache(results)
    return [m for m in models if results.get(f"{m['vendor']}:{m['id']}") is True]


def _listing_to_models(payload: dict[str, Any], vendor: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in payload.get("data") or []:
        model_id = str(item.get("id") or "")
        if not model_id or any(marker in model_id.lower() for marker in _NON_CHAT_MARKERS):
            continue
        path = _wire_path(vendor, model_id)
        api = _api_for(vendor, model_id)
        out.append(
            {
                "id": model_id,
                "name": str(item.get("display_name") or item.get("name") or model_id),
                "vendor": vendor,
                "path": path,
                "route_url": f"{_INGRAZZIO_BASE}{path}",
                "base_url": _base_url_for_api(api),
                "api": api,
                "is_free": model_id == _JUNIE_LITE_MODEL,
                "context_length": int(item.get("context_length") or 0),
            }
        )
    return out


async def _fetch_listing(
    session: Any, vendor: str, token: str, free: bool
) -> list[dict[str, Any]]:
    import aiohttp

    url = f"{_INGRAZZIO_BASE}{_MODELS_PATH}"
    headers = junie_headers(token, free=free, vendor=vendor, stream=False)
    try:
        async with session.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT)
        ) as resp:
            if resp.status != 200:
                log.debug("Junie %s listing returned %s", vendor, resp.status)
                return []
            payload = await resp.json(content_type=None)
    except Exception as exc:  # noqa: BLE001
        log.debug("Junie %s listing failed: %s", vendor, exc)
        return []
    if not isinstance(payload, dict):
        return []
    return _listing_to_models(payload, vendor)


async def list_junie_models() -> list[dict[str, Any]]:
    """Fetch the vendor listings and return the models this license can run."""
    import aiohttp

    creds = await get_valid_junie_credentials()
    if creds is None or not creds.token:
        return []
    free = creds.license_free
    async with aiohttp.ClientSession() as session:
        listings = await asyncio.gather(
            *(_fetch_listing(session, vendor, creds.token, free) for vendor in _VENDORS.values())
        )
    seen: set[str] = set()
    models: list[dict[str, Any]] = []
    for entries in listings:
        for entry in entries:
            if entry["id"] in seen:
                continue
            seen.add(entry["id"])
            models.append(entry)
    models = await _filter_usable_models(models, creds.token, free)
    save_junie_credentials(creds)  # persist refreshed tokens / license info
    return models


def list_junie_models_sync() -> list[dict[str, Any]]:
    """Sync wrapper for the model catalog fetcher."""
    try:
        return asyncio.run(list_junie_models())
    except RuntimeError:
        # Already inside an event loop: use blocking urllib on the cached token.
        token = get_valid_junie_token_sync()
        if not token:
            return []
        import urllib.request

        free = _cached_license_free()
        models: list[dict[str, Any]] = []
        seen: set[str] = set()
        for vendor in _VENDORS.values():
            headers = junie_headers(token, free=free, vendor=vendor, stream=False)
            req = urllib.request.Request(f"{_INGRAZZIO_BASE}{_MODELS_PATH}", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    payload = json.loads(resp.read())
            except Exception:  # noqa: BLE001
                log.debug("vendor model listing fetch failed", exc_info=True)
                continue
            if not isinstance(payload, dict):
                continue
            for entry in _listing_to_models(payload, vendor):
                if entry["id"] in seen:
                    continue
                seen.add(entry["id"])
                models.append(entry)
        cached = _read_probe_cache()
        if cached:
            models = [m for m in models if cached.get(f"{m['vendor']}:{m['id']}") is True]
        return models
