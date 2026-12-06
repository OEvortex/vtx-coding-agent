"""FreePi (freepi.ai) credentials, usage, and ad engagement.

FreePi CLI stores its GitHub-OAuth JWT at ``~/.free-pi/agent/credentials.json``
as ``{"token": "eyJ...", "issuer": "https://api.freepi.ai"}``. CTX reads that
file directly — login/logout stays in the FreePi CLI. ``FREEPI_API_KEY``
overrides the token and ``FREEPI_BASE_URL`` the issuer.

Free completions are gated on ad engagement: the server answers ``403
ads_required`` until the session has drawn an ad from ``/ads/next``, fired that
ad's Gravity ``imp_url``, and posted ``/ads/impression``. The wire details below
(the os/arch/layout headers, the 2 KB prompt-context budget, the trygravity-only
impression allow list, the 2 s creative lifetime) are read off the CLI's
``pi-ads`` client so the server sees the client it was built for.

Completions themselves are billed by the ``User-Agent``: only a request that
announces itself as the pi SDK is left off the day's credit allowance, so
``freepi_user_agent`` is what keeps the ad-funded models free.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import platform
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

_FREEPI_HOME = Path.home() / ".free-pi"
_CREDENTIALS_PATH = _FREEPI_HOME / "agent" / "credentials.json"
_DEFAULT_API_BASE = "https://api.freepi.ai"

#: What the ads endpoint is told this client is. The CLI sends its own package
#: version here; a stale value only costs the newer creative layout, never a
#: rejection, so it is pinned rather than probed.
CLIENT_VERSION = "0.6.30"
#: ``x-ad-layout`` the CLI's pi-ads client requests: the two-row card.
AD_LAYOUT = "2"
#: A banner impression is reused for ten minutes, matching the CLI's refresh.
_ADS_TTL_S = 600.0
#: ``/ads/next`` and ``/ads/impression`` are on the request path, so they get a
#: short leash; a slow ad must not delay a completion.
_REQUEST_TIMEOUT_S = 6.5
_IMP_TIMEOUT_S = 3.0
#: Prompt context is base64url of a ``{"user","assistant"}`` object; the server
#: reads at most this much and the CLI keeps it under 2 KB of the 16 KB budget.
_AD_CONTEXT_MAX_CHARS = 1000
_AD_CONTEXT_BUDGET = 16 * 1024 - 2500

_ads_last: dict[str, float] = {}


def freepi_user_agent() -> str:
    """``pi (<system> <release>; <arch>)``, the agent's own ``User-Agent``.

    This header is the free lane. The server bills a completion against the
    day's allowance unless it comes from the pi SDK, and the models the CLI
    labels "Free Unlimited" (``access: "free_unlimited"``, e.g. ``particle``)
    only stay free while the request carries it — same model, same token, and
    the identical body is charged credits under ``python-requests``. The value
    mirrors the SDK's format; only the leading ``pi`` is read.
    """
    system = (platform.system() or "Linux").lower()
    release = platform.release() or ""
    machine = (platform.machine() or "").lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(machine, machine or "x64")
    return f"pi ({system} {release}; {arch})"


#: Output cap the CLI asks for, and the point where it reports a cut-off tool
#: call (``src/output-limit.ts``). The server's own default matches.
FREEPI_MAX_OUTPUT_TOKENS = 32768
#: Window for the models below that the CLI pads to the proxy's ceiling.
FREEPI_CONTEXT_WINDOW = 420000
#: Anything the table doesn't name gets this, matching ``contextWindowFor``.
FREEPI_UNKNOWN_MODEL_WINDOW = 262144
#: ``CONTEXT_WINDOWS`` from the CLI's ``src/provider.ts`` (0.6.30). The service
#: publishes no limits — ``/client-version`` carries ids, names and prices only
#: — so this table is the only statement of what the client believes.
FREEPI_CONTEXT_WINDOWS = {
    "particle": 420000,
    "deepseek-v4-flash": 420000,
    "deepseek-v4-pro": 420000,
    "glm-5.3-flash": 420000,
    "hy4-flash": 420000,
    "ling-3.1-flash": 420000,
    "solar-mini-4": 420000,
    "fusion": 420000,
    "ling-3.0-tiny": 262144,
    "ling-3.0-flash": 262144,
    "qwen3.5-35b-darkbloom": 262144,
    "gpt-oss-20b": 131072,
    "qwen3.7-flash": 185000,
    "gpt-6.2-astra": 195000,
    "deepseek-v4.1-flash-1017-ultrafast": 200000,
    "deepseek-v4.1-flash-600tps": 200000,
    "abliterated-large-v2": 200000,
}
#: The CLI pads any id starting with one of these to the full 420 k window.
_FREEPI_WIDE_PREFIXES = ("deepseek-v4.1-flash", "deepseek-v4-flash")


def freepi_context_window(model_id: str) -> int:
    """The context window the free-pi client uses for ``model_id``."""
    if not model_id:
        return FREEPI_UNKNOWN_MODEL_WINDOW
    bare = model_id.rsplit("/", 1)[-1]
    known = FREEPI_CONTEXT_WINDOWS.get(bare)
    if known is not None:
        return known
    if bare.startswith(_FREEPI_WIDE_PREFIXES):
        return FREEPI_CONTEXT_WINDOW
    return FREEPI_UNKNOWN_MODEL_WINDOW


@dataclass(frozen=True)
class FreePiCredentials:
    token: str
    #: The API origin the token was minted for; ``None`` for older files.
    issuer: str | None = None


def _normalize_origin(url: Any) -> str | None:
    """``https://api.freepi.ai/`` -> ``https://api.freepi.ai``; anything else None."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if not parts.scheme or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}"


def _jwt_exp(token: str) -> float | None:
    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        exp = data.get("exp")
        return float(exp) if isinstance(exp, (int, float)) else None
    except Exception:  # noqa: BLE001
        return None


def load_freepi_credentials() -> FreePiCredentials | None:
    env_token = os.environ.get("FREEPI_API_KEY", "").strip()
    token = ""
    issuer: str | None = None
    if _CREDENTIALS_PATH.exists():
        try:
            data = json.loads(_CREDENTIALS_PATH.read_text(encoding="utf-8"))
            token = str(data.get("token") or "")
            issuer = _normalize_origin(data.get("issuer"))
        except (OSError, json.JSONDecodeError):
            pass
    if env_token:
        token = env_token
    if not token:
        return None
    return FreePiCredentials(token=token, issuer=issuer)


def freepi_api_base() -> str:
    """The API origin: env override, else the token's issuer, else the default."""
    override = _normalize_origin(os.environ.get("FREEPI_BASE_URL", ""))
    if override:
        return override
    creds = load_freepi_credentials()
    if creds is not None and creds.issuer:
        return creds.issuer
    return _DEFAULT_API_BASE


def is_freepi_logged_in() -> bool:
    return load_freepi_credentials() is not None


def get_valid_freepi_token_sync() -> str | None:
    creds = load_freepi_credentials()
    if creds is None:
        return None
    exp = _jwt_exp(creds.token)
    if exp is not None and time.time() >= exp - 60:
        return None
    return creds.token


def _locale_headers() -> dict[str, str]:
    """Timezone and locale, the way the CLI reports them for creative targeting."""
    out: dict[str, str] = {}
    # The CLI asks the runtime for its IANA zone; python only exposes the zone
    # name the platform reports, which is what a TZ override carries anyway.
    zone = os.environ.get("TZ", "").strip() or time.tzname[0]
    if zone:
        out["x-client-timezone"] = zone
    for var in ("LC_ALL", "LC_CTYPE", "LANG"):
        value = os.environ.get(var, "").strip()
        if value:
            out["x-client-locale"] = value
            break
    return out


def _ads_headers(token: str, session_id: str, *, turn_id: str | None = None) -> dict[str, str]:
    """The full ``/ads/next`` header set.

    The server gates free completions on the creative it got back being drawn
    for a client it recognises, so os, arch and layout ride along with the
    token rather than being left to the SDK defaults.
    """
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "x-session-id": session_id,
        "x-client-version": CLIENT_VERSION,
        "x-client-os": "darwin" if platform.system() == "Darwin" else platform.system().lower(),
        "x-client-arch": platform.machine(),
        "x-ad-layout": AD_LAYOUT,
        **_locale_headers(),
    }
    if turn_id:
        headers["x-turn-id"] = turn_id
    return headers


def _is_gravity_imp_url(raw: Any) -> bool:
    """Only a Gravity impression URL is worth firing; anything else is a redirect."""
    if not isinstance(raw, str) or not raw:
        return False
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    if parts.scheme != "https":
        return False
    host = (parts.hostname or "").lower()
    return (
        host == "trygravity.ai"
        or host.endswith((".trygravity.ai", ".trygravity.com"))
        or (host == "trygravity.com")
    )


def _ad_context(prompt: str | None) -> str | None:
    """base64url prompt context, cut to the budget the server will read."""
    if not prompt:
        return None
    text = prompt.strip()
    if not text:
        return None
    body = json.dumps({"user": text[:_AD_CONTEXT_MAX_CHARS]}, separators=(",", ":"))
    encoded = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    limit = min(_AD_CONTEXT_MAX_CHARS * 2, _AD_CONTEXT_BUDGET)
    return encoded if len(encoded) <= limit else None


async def _post_impression(
    client: aiohttp.ClientSession, base: str, token: str, session_id: str, ad: dict[str, Any]
) -> None:
    headers = _ads_headers(token, session_id)
    with contextlib.suppress(aiohttp.ClientError, asyncio.TimeoutError):
        async with client.post(
            f"{base}/ads/impression",
            headers=headers,
            json={
                "ad_id": ad.get("ad_id"),
                "click_token": ad.get("click_token"),
                "imp_fired": True,
            },
            allow_redirects=False,
        ) as res:
            await res.read()


async def fetch_freepi_ad(
    slot: str = "banner",
    *,
    session_id: str = "ctx",
    prompt: str | None = None,
    turn_id: str | None = None,
    trigger: str | None = None,
) -> dict[str, Any] | None:
    """``GET /ads/next``: one creative, with its impression already registered.

    Returning an ad *is* the impression: the Gravity ``imp_url`` is fired and
    ``/ads/impression`` posted here, before the creative is drawn, because the
    server counts an ad the client never acknowledged as an unfilled slot. Only
    a ``source == "gravity"`` ad on a trygravity host is acknowledged; an ``own``
    ad has no tracker to fire. Never raises: a missing ad is the server's answer.
    """
    token = get_valid_freepi_token_sync()
    if not token:
        return None
    base = freepi_api_base()
    headers = _ads_headers(token, session_id, turn_id=turn_id)
    if trigger:
        headers["x-ad-trigger"] = trigger
    context = _ad_context(prompt)
    if context:
        headers["x-ad-context"] = context
    timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_S)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as client:
            async with client.get(
                f"{base}/ads/next?slot={slot}", headers=headers, allow_redirects=False
            ) as res:
                if res.status == 204 or res.status != 200:
                    return None
                ad = await res.json(content_type=None)
            if not isinstance(ad, dict):
                return None
            fired = False
            imp_url = ad.get("imp_url")
            if ad.get("source") == "gravity" and _is_gravity_imp_url(imp_url):
                with contextlib.suppress(aiohttp.ClientError, asyncio.TimeoutError):
                    async with client.get(
                        imp_url, timeout=aiohttp.ClientTimeout(total=_IMP_TIMEOUT_S)
                    ) as imp_res:
                        await imp_res.read()
                fired = True
            if fired:
                await _post_impression(client, base, token, session_id, ad)
            _ads_last[session_id] = time.monotonic()
            return ad
    except Exception:  # noqa: BLE001
        return None


async def ensure_freepi_ad_impression(
    session_id: str = "ctx", *, prompt: str | None = None, turn_id: str | None = None
) -> None:
    """Register one banner ad impression for ``session_id``.

    FreePi gates free completions on ad engagement, so this runs once per
    session per ten minutes before a completion. ``prompt`` (when given) is sent
    as creative targeting context, capped at the 1 KB the server reads. Never
    raises: a missing ad is the server's answer, not the caller's error.
    """
    if time.monotonic() - _ads_last.get(session_id, 0.0) < _ADS_TTL_S:
        return
    await fetch_freepi_ad("banner", session_id=session_id, prompt=prompt, turn_id=turn_id)


async def fetch_freepi_me() -> dict[str, Any] | None:
    """``GET /me``: remaining credits, tier, refill time. ``None`` on any failure."""
    token = get_valid_freepi_token_sync()
    if not token:
        return None
    timeout = aiohttp.ClientTimeout(total=_REQUEST_TIMEOUT_S)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as client,
            client.get(
                f"{freepi_api_base()}/me",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                allow_redirects=False,
            ) as res,
        ):
            if res.status != 200:
                return None
            data = await res.json(content_type=None)
            return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


async def fetch_freepi_client_version() -> dict[str, Any] | None:
    """``GET /client-version``: minimum and latest CLI, offered models, notices."""
    token = get_valid_freepi_token_sync()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["x-freepi-cost-exp"] = "1"
    timeout = aiohttp.ClientTimeout(total=3.0)
    try:
        async with (
            aiohttp.ClientSession(timeout=timeout) as client,
            client.get(
                f"{freepi_api_base()}/client-version", headers=headers, allow_redirects=False
            ) as res,
        ):
            if res.status != 200:
                return None
            data = await res.json(content_type=None)
            return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None
