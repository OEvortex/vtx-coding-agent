"""DeepAI Code (deepai.org) credentials.

DeepAI Code desktop app stores its API key at
``~/.deepai-code/userdata/secrets/deepai-account.bin`` (JSON with ``apiKey``).
CTX reads that file directly so an existing desktop login is reused
automatically. ``DEEPAI_API_KEY`` env var overrides the file.

The upstream API is OpenAI-compatible but requires extra headers
(lane version, machine fingerprint, check-in nonce) — those are handled
by the provider client layer, not this credential module.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ctx.core.paths import get_config_dir

# ── Paths ────────────────────────────────────────────────────────────────────

_DEEPAI_NATIVE_DIR = Path.home() / ".deepai-code" / "userdata" / "secrets"
_DEEPAI_NATIVE_PATH = _DEEPAI_NATIVE_DIR / "deepai-account.bin"

# ── Protocol constants (mirror the Go deepai package) ────────────────────────

#: Billing lane. The upstream moved to 8 in desktop 0.3.52 and now rejects 7
#: with 426 ``lane_version_unsupported`` (verified 2026-11-29) — the lane gate
#: is a server-side window, not a constant, so this must track the desktop app.
LANE_VERSION = "8"

#: Client version reported in the beacon ``v=`` field; the desktop app is on
#: 0.3.53, which is wire-identical to 0.3.52 apart from this number.
APP_VERSION = "0.3.53"

ORIGIN = "https://api.deepai.org"
MODEL_BASE = "/deepai_code"

#: Response bodies this module reads (model catalog).
MAX_JSON_BYTES = 8 << 20

#: Catalog fetch budget. The desktop raised ``/models`` from 5s to 30s in 0.3.44.
MODELS_TIMEOUT = 30.0

#: Headers the desktop client sends on inference requests. It goes through
#: Node's ``fetch`` (undici), which emits exactly these — no browser UA and no
#: ``sec-ch-ua``. Sending a Chrome fingerprint here would advertise "I am not
#: the client" on the one endpoint that matters.
DESKTOP_INFERENCE_HEADERS: dict[str, str] = {
    "User-Agent": "node",
    "Accept": "*/*",
    "Accept-Language": "*",
    "Sec-Fetch-Mode": "cors",
}


def get_origin() -> str:
    """Upstream base URL, overridable with ``DEEPAI_API_ORIGIN``.

    Only absolute http/HTTPS URLs are accepted; anything else falls back to the
    production origin rather than sending requests somewhere unparseable.
    """
    raw = os.environ.get("DEEPAI_API_ORIGIN", "").strip().rstrip("/")
    if not raw:
        return ORIGIN
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ORIGIN
    return raw


#: Process-scoped instance id, sent as ``X-DeepAI-Code-Instance``.
#:
#: The desktop generates one per process and reuses it for every request; a
#: fresh value per request (what this module used to do) is a fingerprintable
#: anomaly and defeats the header's purpose.
_INSTANCE_ID = os.urandom(16).hex()


def get_instance_id() -> str:
    """Return this process's instance id."""
    return _INSTANCE_ID


#: Unix timestamp of the last inference request, for the beacon's ``pi`` bit.
_LAST_RELAY_AT: float = 0.0


def mark_relay() -> None:
    """Record that an inference request is being sent."""
    global _LAST_RELAY_AT
    _LAST_RELAY_AT = time.time()


# ── Credentials ──────────────────────────────────────────────────────────────


@dataclass
class DeepAICredentials:
    """Credentials for the DeepAI Code upstream API."""

    api_key: str
    username: str | None = None
    is_pro: bool = False
    machine_id: str = ""  # SHA256 hex of the machine UUID
    machine_uuid: str = ""  # per-account random UUID for independent allowances

    # Check-in state (transient — not persisted)
    check_in_nonce: str | None = field(default=None, repr=False)
    check_in_seconds: int = field(default=600, repr=False)
    check_in_noted_at: float = field(default=0.0, repr=False)
    check_in_acked_at: float = field(default=0.0, repr=False)
    check_in_refused_until: float = field(default=0.0, repr=False)
    process_start: float = field(default_factory=time.time, repr=False)


# ── Machine fingerprint helpers ──────────────────────────────────────────────


def _detect_machine_raw() -> str:
    """Detect the machine's raw identifier (Linux: /etc/machine-id)."""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            raw = Path(path).read_text().strip().lower()
            if len(raw) == 32 and all(c in "0123456789abcdef" for c in raw) and raw != "0" * 32:
                return raw
        except (OSError, ValueError):
            continue
    return ""


def machine_fingerprint(raw: str) -> str:
    """SHA256 hex digest of the raw machine ID (what the server expects)."""
    raw = raw.strip().lower()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode()).hexdigest()


def _detected_fingerprint() -> str:
    """Fingerprint of the OS machine id, or ``""`` when it cannot be read."""
    raw = os.environ.get("DEEPAI_MACHINE_ID", "").strip() or _detect_machine_raw()
    return machine_fingerprint(raw) if raw else ""


def get_machine_id() -> str:
    """Return the machine fingerprint, or a stable fallback if detection fails.

    A detection failure falls back to the persisted install UUID (§ machine
    identity) rather than a throwaway one: the upstream grants free Theos once
    per machine per day, so a rotating fingerprint silently loses that grant.
    """
    return _detected_fingerprint() or machine_fingerprint(get_machine_identity()[1])


# ── Machine identity (persisted) ─────────────────────────────────────────────
#
# Two values, written once to ``~/.ctx/deepai_machine.json``:
#
#   machine_id   sha256(/etc/machine-id) — the real machine, or a random-but-
#                fixed value when the OS id cannot be read
#   machine_uuid per-install random UUID; ``X-DeepAI-Code-Machine`` is its
#                sha256. The desktop derives this from the machine, but any
#                stable per-install value gets the daily grant.
#
# Persisting them is the whole point. They used to be regenerated on every
# credentials load, which meant every request carried a different fingerprint.

_MACHINE_IDENTITY: tuple[str, str] | None = None


def get_deepai_machine_path() -> Path:
    """Path where CTX caches the DeepAI machine identity."""
    return get_config_dir() / "deepai_machine.json"


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _write_machine_identity(machine_id: str, machine_uuid: str) -> None:
    path = get_deepai_machine_path()
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"machine_id": machine_id, "machine_uuid": machine_uuid}, indent=2),
            encoding="utf-8",
        )
        path.chmod(0o600)


def _load_machine_identity() -> tuple[str, str]:
    """Read (or create once, then persist) the machine id and install UUID."""
    path = get_deepai_machine_path()
    data: dict[str, Any] = {}
    with contextlib.suppress(OSError, json.JSONDecodeError, TypeError):
        if path.exists():
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded

    machine_id = str(data.get("machine_id") or "").strip()
    machine_uuid = str(data.get("machine_uuid") or "").strip()

    changed = False
    if not machine_id:
        machine_id = _detected_fingerprint() or machine_fingerprint(str(uuid.uuid4()))
        changed = True
    if not _is_uuid(machine_uuid):
        machine_uuid = str(uuid.uuid4())
        changed = True
    if changed:
        _write_machine_identity(machine_id, machine_uuid)
    return machine_id, machine_uuid


def get_machine_identity() -> tuple[str, str]:
    """Return the memoized ``(machine_id, machine_uuid)`` pair."""
    global _MACHINE_IDENTITY
    if _MACHINE_IDENTITY is None:
        _MACHINE_IDENTITY = _load_machine_identity()
    return _MACHINE_IDENTITY


# ── Auth path ────────────────────────────────────────────────────────────────


def get_deepai_auth_path() -> Path:
    """Path where CTX caches DeepAI credentials."""
    return get_config_dir() / "deepai_auth.json"


def get_deepai_native_path() -> Path:
    """Path where the DeepAI Code desktop app stores credentials."""
    return _DEEPAI_NATIVE_PATH


# ── Load / Save ──────────────────────────────────────────────────────────────


def _load_native_credentials() -> DeepAICredentials | None:
    """Read credentials from the DeepAI Code desktop app's secrets file."""
    if not _DEEPAI_NATIVE_PATH.exists():
        return None
    try:
        data = json.loads(_DEEPAI_NATIVE_PATH.read_text(encoding="utf-8"))
        api_key = str(data.get("apiKey") or "").strip()
        if not api_key:
            return None
        machine_id, machine_uuid = get_machine_identity()
        return DeepAICredentials(
            api_key=api_key,
            username=data.get("username"),
            is_pro=bool(data.get("isPro", False)),
            machine_id=machine_id,
            machine_uuid=machine_uuid,
        )
    except (OSError, json.JSONDecodeError, TypeError):
        return None


def load_deepai_credentials() -> DeepAICredentials | None:
    """Load DeepAI credentials.

    Priority:
    1. ``DEEPAI_API_KEY`` environment variable
    2. CTX cached file (``~/.ctx/deepai_auth.json``)
    3. Native DeepAI Code desktop app secrets file

    The machine identity is read from (or created once in)
    ``~/.ctx/deepai_machine.json``, so every request presents the same
    fingerprint — the upstream grants free Theos per machine per day.
    """
    machine_id, machine_uuid = get_machine_identity()
    env_key = os.environ.get("DEEPAI_API_KEY", "").strip()

    # 1. CTX cache
    path = get_deepai_auth_path()
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            cached_key = str(data.get("api_key") or "").strip()
            if cached_key:
                return DeepAICredentials(
                    api_key=env_key or cached_key,
                    username=data.get("username"),
                    is_pro=bool(data.get("is_pro", False)),
                    machine_id=str(data.get("machine_id") or machine_id),
                    machine_uuid=str(data.get("machine_uuid") or machine_uuid),
                )
        except (OSError, json.JSONDecodeError, TypeError):
            pass

    # 2. Env var only
    if env_key:
        return DeepAICredentials(api_key=env_key, machine_id=machine_id, machine_uuid=machine_uuid)

    # 3. Native desktop app
    return _load_native_credentials()


def save_deepai_credentials(creds: DeepAICredentials) -> None:
    """Persist DeepAI credentials to the CTX cache directory."""
    path = get_deepai_auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "api_key": creds.api_key,
        "username": creds.username,
        "is_pro": creds.is_pro,
        "machine_id": creds.machine_id,
        "machine_uuid": creds.machine_uuid,
    }
    # Strip None values
    data = {k: v for k, v in data.items() if v is not None and v != ""}
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def clear_deepai_credentials() -> None:
    """Remove the CTX-cached DeepAI credentials (leaves native file intact)."""
    path = get_deepai_auth_path()
    if path.exists():
        with contextlib.suppress(OSError):
            path.unlink()


# ── Convenience checks ───────────────────────────────────────────────────────


def is_deepai_logged_in() -> bool:
    """Return True if we have a usable DeepAI API key."""
    return load_deepai_credentials() is not None


def get_valid_deepai_token_sync() -> str | None:
    """Return the current API key (no async refresh needed — key is static)."""
    creds = load_deepai_credentials()
    if creds and creds.api_key:
        return creds.api_key
    return None


# ── Check-in helpers (used by the provider client layer) ─────────────────────

CHECK_IN_MIN_INTERVAL = 30  # seconds
CHECK_IN_REFUSED_LOCK = 6 * 3600  # 6 hours


def needs_check_in(creds: DeepAICredentials) -> bool:
    """Return True if the account needs to re-check-in before inference."""
    if not creds.check_in_nonce:
        return False
    half_interval = creds.check_in_seconds / 2
    elapsed = time.time() - creds.check_in_noted_at
    return elapsed >= half_interval


def is_check_in_locked(creds: DeepAICredentials) -> bool:
    """Return True if the account is locked from check-in after a refusal."""
    return time.time() < creds.check_in_refused_until


def acknowledge_check_in(creds: DeepAICredentials, nonce: str, seconds: int) -> None:
    """Record a successful check-in response."""
    creds.check_in_nonce = nonce
    creds.check_in_seconds = max(seconds, CHECK_IN_MIN_INTERVAL)
    creds.check_in_noted_at = time.time()
    creds.check_in_acked_at = time.time()


def lock_check_in(creds: DeepAICredentials) -> None:
    """Lock check-in after a refusal (6-hour cooldown)."""
    creds.check_in_refused_until = time.time() + CHECK_IN_REFUSED_LOCK


# ── Headers builder ──────────────────────────────────────────────────────────


def build_headers(
    creds: DeepAICredentials, lane_version: str = LANE_VERSION, instance_id: str | None = None
) -> dict[str, str]:
    """Build the headers for a DeepAI Code inference request.

    Mirrors the desktop app, which sends ``Api-Key`` plus the lane headers on
    every JSON request and lets Node's ``fetch`` supply the User-Agent family.

    - ``X-DeepAI-Code-Machine`` prefers the per-install UUID's sha256 and falls
      back to the machine-id fingerprint when no UUID is known.
    - ``X-DeepAI-Code-Instance`` is process-scoped, not per request.
    - ``X-DeepAI-Code-Check-In`` / ``X-DeepAI-Code-Beacon`` are **not** sent here:
      the desktop only attaches them to ``/theos`` (see :func:`build_theos_headers`).
    """
    machine_fp = machine_fingerprint(creds.machine_uuid) or creds.machine_id

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Api-Key": creds.api_key,
        "X-DeepAI-Code-Theos": lane_version,
        "X-DeepAI-Code-Machine": machine_fp,
        "X-DeepAI-Code-Instance": instance_id or get_instance_id(),
        **DESKTOP_INFERENCE_HEADERS,
    }
    return headers


def build_theos_headers(
    creds: DeepAICredentials, lane_version: str = LANE_VERSION, instance_id: str | None = None
) -> dict[str, str]:
    """Build headers for a /theos request (adds the check-in nonce and beacon).

    The beacon is ``v=<version>;up=<uptime>;pi=<0|1>``, where ``pi`` reports
    whether this process forwarded an inference request within the current
    check-in window.
    """
    headers = build_headers(creds, lane_version, instance_id)

    if creds.check_in_nonce:
        headers["X-DeepAI-Code-Check-In"] = creds.check_in_nonce

    uptime = int(time.time() - creds.process_start)
    window = max(creds.check_in_seconds, CHECK_IN_MIN_INTERVAL)
    pi = 1 if _LAST_RELAY_AT and time.time() - _LAST_RELAY_AT < window else 0
    headers["X-DeepAI-Code-Beacon"] = f"v={APP_VERSION};up={uptime};pi={pi}"

    return headers


# ── Model listing (called by the legacy model fetcher) ───────────────────────

#: Last catalog-fetch failure, for diagnostics (``""`` = last fetch was fine).
_last_models_error: str = ""


def get_last_models_error() -> str:
    """Why the last :func:`list_deepai_models_sync` returned nothing."""
    return _last_models_error


def list_deepai_models_sync() -> list[dict[str, Any]]:
    """Fetch the model list from DeepAI Code using the proper lane headers.

    Returns a list of dicts with ``id``, ``name``, ``context_length``,
    ``max_tokens``, ``supports_images``, ``supports_thinking``, ``api`` and
    ``is_free``. The upstream returns ``contextWindow``, ``maxTokens``,
    ``reasoning``, ``input`` (list), ``premier`` (bool), ``theosPerRequest``
    (string cost) and ``api`` (per-model endpoint, e.g. ``openai-responses``).
    A model is free when ``premier`` is ``False`` and ``theosPerRequest == "0"``.
    """
    global _last_models_error

    creds = load_deepai_credentials()
    if creds is None:
        _last_models_error = "no DeepAI credentials"
        return []

    headers = build_headers(creds)
    headers["Accept-Encoding"] = "identity"
    url = f"{get_origin()}{MODEL_BASE}/models"

    try:
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        request = Request(url, headers=headers)
        with urlopen(request, timeout=MODELS_TIMEOUT) as resp:
            raw = resp.read(MAX_JSON_BYTES)
        payload = json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        detail = ""
        with contextlib.suppress(Exception):
            detail = exc.read(512).decode("utf-8", "replace")
        _last_models_error = f"HTTP {exc.code} from /models: {detail.strip()}"
        return []
    except Exception as exc:
        _last_models_error = f"{type(exc).__name__} fetching /models: {exc}"
        return []
    _last_models_error = ""

    # DeepAI returns {"models": [...], "default": "..."}
    raw_models: list[dict[str, Any]] = []
    if isinstance(payload, dict):
        val = payload.get("models")
        if isinstance(val, list):
            raw_models = [m for m in val if isinstance(m, dict)]
    elif isinstance(payload, list):
        raw_models = [m for m in payload if isinstance(m, dict)]

    models: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in raw_models:
        model_id = str(m.get("id") or "")
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)

        input_mods = m.get("input") or []
        if not isinstance(input_mods, list) or not input_mods:
            input_mods = ["text"]

        premier = bool(m.get("premier", False))
        theos = str(m.get("theosPerRequest", "1"))
        is_free = not premier and theos == "0"

        models.append(
            {
                "id": model_id,
                "name": str(m.get("name") or model_id),
                "max_tokens": int(m.get("maxTokens") or 0),
                "context_length": int(m.get("contextWindow") or 0),
                "supports_images": "image" in input_mods,
                "supports_thinking": bool(m.get("reasoning", False)),
                # Per-model endpoint: the upstream only serves
                # `api: openai-responses` models on /responses; everything
                # else 400s with model_not_found there.
                "api": str(m.get("api") or ""),
                "is_free": is_free,
            }
        )
    return models


def register_deepai_model_limits() -> None:
    """Register DeepAI model context limits with the ContextLengthManager.

    Fetches models from the DeepAI API and registers each model's context
    window and output limits so they override the generic models.dev catalog.
    """
    raw = list_deepai_models_sync()
    if not raw:
        return

    from ctx.ai.context_length import TokenLimits, context_length_manager

    for m in raw:
        model_id = m.get("id")
        if not model_id:
            continue
        context = int(m.get("context_length") or 0)
        output = int(m.get("max_tokens") or 0)
        supports_images = bool(m.get("supports_images", False))
        supports_thinking = bool(m.get("supports_thinking", False))

        limits = TokenLimits(
            context=context,
            output=output,
            supports_reasoning=supports_thinking,
            supports_vision=supports_images,
            # The upstream models are tool-capable; registering False here
            # dropped tool calling for every DeepAI model.
            supports_tools=True,
            supports_audio=False,
        )
        # Register under provider scope so get_limits("model_id", provider="deepai") finds it
        context_length_manager._provider_limits.setdefault("deepai", {})[model_id] = limits
        context_length_manager._provider_limits["deepai"][model_id.lower()] = limits
        # Also register globally
        context_length_manager._limits[model_id] = limits
        context_length_manager._limits[model_id.lower()] = limits


# ── SDK provider headers listener ────────────────────────────────────────────
# Injects DeepAI lane headers into every OpenAI SDK request, replacing the
# default "Authorization: Bearer" with "Api-Key" and adding the required
# X-DeepAI-Code-* headers. Mirrors the desktop app's request shape.


def register_deepai_headers_listener() -> None:
    """Register the before_provider_headers listener for DeepAI.

    Call once at import time so every SDK request for the ``deepai`` provider
    carries the correct lane protocol headers.
    """
    from ctx.ai.provider_hooks import register_headers_listener

    @register_headers_listener
    def _deepai_headers(headers: dict[str, str | None], context: dict[str, Any]) -> None:
        if context.get("provider", "").lower() != "deepai":
            return
        creds = load_deepai_credentials()
        if creds is None:
            return
        h = build_headers(creds)
        # Remove the default "Authorization: Bearer" header — DeepAI uses Api-Key
        headers["Authorization"] = None  # type: ignore[index]
        headers.update(h)  # type: ignore[arg-type]
        # The beacon's ``pi`` bit reports whether this process relayed inference
        # inside the check-in window, so this is where that fact is recorded.
        mark_relay()


# Auto-register on import so the SDK layer picks it up
register_deepai_headers_listener()
