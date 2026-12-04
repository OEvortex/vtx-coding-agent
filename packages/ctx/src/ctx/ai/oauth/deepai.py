"""DeepAI Code (deepai.org) provider — full wire-protocol port.

This module mirrors the Go reference implementation in
``~/DeepAICode2API/internal/deepai`` (itself a reverse-engineering of the
DeepAI Code desktop app's t3code server):

- credentials come from the desktop app's plaintext secrets file
  (``~/.deepai-code/userdata/secrets/deepai-account.bin``) or ``DEEPAI_API_KEY``;
- every JSON request carries ``Api-Key`` plus the lane headers
  (``X-DeepAI-Code-Theos`` / ``-Instance`` / ``-Machine``) and the Node-fetch
  header family (``User-Agent: node`` …);
- ``/theos`` is the check-in channel: it hands out a nonce on success *and*
  refusal, the next call echoes it back with ``X-DeepAI-Code-Check-In`` plus a
  ``X-DeepAI-Code-Beacon`` heartbeat, and only a completed check-in earns the
  real model branch (an unchecked-in client falls onto the substitute branch);
- upstream 3xx (invalid key → login page) is normalized to an auth error
  instead of being followed;
- error bodies are classified into the upstream's terminal/retryable codes
  (``social_login_required``, ``machine_required``, ``lane_version_unsupported``,
  ``check_in_refused``, ``theos_exhausted``, ``session_busy`` …).

The inference path itself stays in the generic OpenAI SDK; this module supplies
credentials, headers, the pre-request check-in ensure, model catalog and the
upstream client helpers.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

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

# Upstream paths (relative to ``MODEL_BASE``; ``PATH_USAGE_SUMMARY`` is a
# root path and uses ``root_path=True``).
PATH_MODELS = "/models"
PATH_CHAT = "/chat/completions"
PATH_RESPONSES = "/responses"
PATH_THEOS = "/theos"
PATH_WEB_SEARCH = "/web_search"
PATH_FIND_SERVICE = "/find_service"
PATH_USAGE_SUMMARY = "/get_usage_summary"

# Request header names.
HEADER_KEY_NAME = "Api-Key"
HEADER_LANE = "X-DeepAI-Code-Theos"
HEADER_MACHINE = "X-DeepAI-Code-Machine"
HEADER_AFFINITY = "X-Session-Affinity"
HEADER_INSTANCE = "X-DeepAI-Code-Instance"
HEADER_CHECK_IN = "X-DeepAI-Code-Check-In"
HEADER_BEACON = "X-DeepAI-Code-Beacon"

# Upstream error codes (see Go ``internal/deepai/types.go``).
CODE_SESSION_BUSY = "session_busy"
CODE_LANE_UNSUPPORTED = "lane_version_unsupported"
CODE_SOCIAL_LOGIN = "social_login_required"
CODE_MACHINE_REQUIRED = "machine_required"
CODE_EMAIL_UNVERIFIED = "email_unverified"
CODE_AUTH_REQUIRED = "auth_required"
CODE_INVALID_API_KEY = "invalid_api_key"
CODE_INVALID_REQ = "invalid_request_error"
CODE_CHECK_IN_REFUSED = "check_in_refused"
CODE_THEOS_EXHAUSTED = "theos_exhausted"
#: The two measured wordings of the "not a DeepAI Code request body" 400.
CODE_NOT_DEEPAI_CODE_MSG = "not one deepai code sends"
CODE_NOT_ACCEPTED_MSG = "this request cannot be accepted"

#: Response bodies this module reads (model catalog / quota / search).
MAX_JSON_BYTES = 8 << 20

#: Catalog fetch budget. The desktop raised ``/models`` from 5s to 30s in 0.3.44.
MODELS_TIMEOUT = 30.0

#: Default budget for the pre-inference check-in. The Go gateway defaults to
#: 10s; its telemetry showed 53 waits hitting that cap, so CTX defaults lower.
#: ``DEEPAI_CHECKIN_BUDGET`` (seconds, float) overrides.
DEFAULT_CHECK_IN_BUDGET = 5.0

#: ``/theos`` call budget for direct probes (quota checks, catalog path).
THEOS_TIMEOUT = 10.0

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


# ── Process-scoped instance id ───────────────────────────────────────────────

#: Sent as ``X-DeepAI-Code-Instance``. The desktop generates one per process and
#: reuses it for every request; a fresh value per request is a fingerprintable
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

    # Check-in state (transient — not persisted). The authoritative state lives
    # in the per-key check-in store below; these fields remain as a per-object
    # override for tests and one-shot callers.
    check_in_nonce: str | None = field(default=None, repr=False)
    check_in_seconds: int = field(default=600, repr=False)
    check_in_noted_at: float = field(default=0.0, repr=False)
    check_in_acked_at: float = field(default=0.0, repr=False)
    check_in_refused_until: float = field(default=0.0, repr=False)
    process_start: float = field(default_factory=time.time, repr=False)


# ── Machine fingerprint helpers ──────────────────────────────────────────────


def _detect_machine_raw() -> str:
    """Detect the machine's raw identifier (Linux: /etc/machine-id).

    Mirrors the desktop's 0.3.41+ logic: systemd machine-id only, 32-char
    lowercase hex, all-zero rejected (``/sys/class/dmi/id/product_uuid`` is
    deliberately not used — firmware placeholders make it unstable).
    """
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            raw = Path(path).read_text().strip().lower()
        except (OSError, ValueError):
            continue
        if len(raw) == 32 and all(c in "0123456789abcdef" for c in raw) and raw.strip("0"):
            return raw
    return ""


def machine_fingerprint(raw: str) -> str:
    """SHA256 hex digest of the raw machine ID (what the server expects)."""
    raw = raw.strip().lower()
    if not raw:
        return ""
    return hashlib.sha256(raw.encode()).hexdigest()


def new_machine_uuid() -> str:
    """Generate a fresh random UUIDv4 for a per-account machine fingerprint."""
    return str(uuid.uuid4())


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


# ── Upstream error taxonomy (mirror Go HTTPError) ────────────────────────────


class DeepAIHTTPError(Exception):
    """A non-2xx response from the DeepAI upstream.

    The upstream reports failures as ``{"error": {"message", "type", "code"}}``;
    the classifiers below mirror the Go gateway's scheduling decisions so callers
    can tell terminal states (wrong lane, blocked account, exhausted quota)
    from retryable ones (capacity, rate limit, 5xx).
    """

    def __init__(self, op: str, status: int, body: bytes | str = b"") -> None:
        self.op = op
        self.status = status
        self.body = body.encode("utf-8", "replace") if isinstance(body, str) else (body or b"")
        super().__init__(self._render())

    # -- payload access -----------------------------------------------------

    def _payload(self) -> dict[str, Any]:
        try:
            data = json.loads(self.body.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def error_obj(self) -> dict[str, Any]:
        err = self._payload().get("error")
        return err if isinstance(err, dict) else {}

    @property
    def code(self) -> str:
        return str(self.error_obj.get("code") or "")

    @property
    def message(self) -> str:
        return str(self.error_obj.get("message") or "")

    def _render(self) -> str:
        msg = self.message
        if not msg:
            text = self.body.decode("utf-8", "replace").strip()
            msg = text[:200] + ("…" if len(text) > 200 else "")
        if msg:
            return f"{self.op}: HTTP {self.status}: {msg}"
        return f"{self.op}: HTTP {self.status}"

    # -- classifiers ---------------------------------------------------------

    @property
    def retryable(self) -> bool:
        """Worth retrying / failing over: capacity, rate limit, auth, 5xx.

        400 / 404 / 422 are request problems; the policy codes are terminal.
        """
        if self.code in (CODE_SOCIAL_LOGIN, CODE_MACHINE_REQUIRED, CODE_LANE_UNSUPPORTED):
            return False
        if self.status in (401, 403, 409, 429, 500, 502, 503, 504):
            return True
        return self.status >= 500

    @property
    def auth_failed(self) -> bool:
        if self.status == 401:
            return True
        return self.code in (CODE_AUTH_REQUIRED, CODE_INVALID_API_KEY, CODE_EMAIL_UNVERIFIED)

    @property
    def social_login_required(self) -> bool:
        return self.code == CODE_SOCIAL_LOGIN

    @property
    def machine_required(self) -> bool:
        return self.code == CODE_MACHINE_REQUIRED

    @property
    def email_unverified(self) -> bool:
        return self.code == CODE_EMAIL_UNVERIFIED

    @property
    def lane_unsupported(self) -> bool:
        return self.status == 426 or self.code == CODE_LANE_UNSUPPORTED

    @property
    def body_rejected(self) -> bool:
        """Upstream rejected the request *shape* (not a DeepAI Code body).

        Two measured wordings plus a ``invalid_request_error`` 400 fallback;
        the chat path uses this to retry with a desktop-shaped body.
        """
        if self.status != 400:
            return False
        lowered = self.body.decode("utf-8", "replace").lower()
        if CODE_NOT_DEEPAI_CODE_MSG in lowered or CODE_NOT_ACCEPTED_MSG in lowered:
            return True
        return self.code == CODE_INVALID_REQ

    @property
    def quota_exhausted(self) -> bool:
        """Account's daily quota is spent (paid models / negative balance)."""
        return self.code == CODE_THEOS_EXHAUSTED

    @property
    def check_in_refused(self) -> bool:
        """Daily check-in restart budget exhausted; inference still works."""
        return self.code == CODE_CHECK_IN_REFUSED

    @property
    def capacity_waiting(self) -> bool:
        """409 ``session_busy`` + Retry-After: the account is busy, retry later."""
        return self.status == 409 and self.code == CODE_SESSION_BUSY

    def quota_reset_at(self, fallback_seconds: float = 6 * 3600) -> float:
        """Epoch time when a quota exhaustion resets (``refresh_at`` or fallback)."""
        raw = str(self.error_obj.get("refresh_at") or "")
        if raw:
            with contextlib.suppress(ValueError, OverflowError):
                from datetime import datetime

                ts = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
                if ts > time.time():
                    return ts
        return time.time() + fallback_seconds


# ── HTTP layer ───────────────────────────────────────────────────────────────


class _NoRedirect(HTTPRedirectHandler):
    """Refuse to follow redirects: an invalid key 302s to the login page, and
    following it would disguise an auth failure as a 200 HTML page."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = build_opener(_NoRedirect)


def _request(
    creds: DeepAICredentials,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
    timeout: float,
    op: str,
    lane_version: str | None = None,
    root_path: bool = False,
) -> tuple[int, bytes]:
    """One upstream JSON request. Returns ``(status, body)`` for any HTTP
    response; raises :class:`DeepAIHTTPError` for 3xx (normalized to 401) and
    lets transport errors (URLError / timeout) propagate.

    ``path`` is relative to ``MODEL_BASE`` unless ``root_path`` is set.
    """
    base = get_origin()
    url = f"{base}{path}" if root_path else f"{base}{MODEL_BASE}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = build_headers(creds, lane_version=lane_version)
    if extra_headers:
        headers.update(extra_headers)
    request = Request(url, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(request, timeout=timeout) as resp:
            return resp.status, resp.read(MAX_JSON_BYTES)
    except HTTPError as exc:
        raw = exc.read(MAX_JSON_BYTES)
        if 300 <= exc.code < 400:
            # Mirror the Go gateway: 3xx means the key is invalid; surface a
            # recognizable auth_required 401 instead of a bare redirect.
            synthetic = json.dumps(
                {
                    "error": {
                        "type": CODE_AUTH_REQUIRED,
                        "code": CODE_AUTH_REQUIRED,
                        "message": (
                            "upstream redirected to the login page "
                            f"(API key invalid or expired, status={exc.code})"
                        ),
                    }
                }
            ).encode()
            raise DeepAIHTTPError(op, 401, synthetic) from exc
        return exc.code, raw


def _request_json(
    creds: DeepAICredentials,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    timeout: float,
    op: str,
    lane_version: str | None = None,
    root_path: bool = False,
) -> Any:
    """Like :func:`_request` but parses the JSON body and raises on non-2xx."""
    status, raw = _request(
        creds,
        method,
        path,
        body=body,
        timeout=timeout,
        op=op,
        lane_version=lane_version,
        root_path=root_path,
    )
    if not 200 <= status < 300:
        raise DeepAIHTTPError(op, status, raw)
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise DeepAIHTTPError(op, status, raw) from exc


# ── Check-in (the /theos channel) ────────────────────────────────────────────

#: Minimum interval between two check-in attempts (matches the Go gateway).
CHECK_IN_MIN_INTERVAL = 30.0

#: Silent lock after ``check_in_refused``: the upstream's own wording is
#: "Try again tomorrow"; inference keeps working, only re-check-in is barred.
CHECK_IN_REFUSED_LOCK = 6 * 3600.0


@dataclass
class CheckIn:
    """The ``check_in:{nonce, seconds}`` challenge from a ``/theos`` response."""

    nonce: str = ""
    seconds: int = 0

    @property
    def valid(self) -> bool:
        """Nonce is 32 lowercase hex chars and seconds is positive."""
        if self.seconds <= 0 or len(self.nonce) != 32:
            return False
        return all(c in "0123456789abcdef" for c in self.nonce)


@dataclass
class CheckInOutcome:
    """Result of one :func:`ensure_check_in` call (for logs / metrics)."""

    attempted: bool = False
    waited: float = 0.0
    timed_out: bool = False
    err: Exception | None = None


@dataclass
class _CheckInState:
    """Per-account check-in state (keyed by API key, like the Go store)."""

    check_in: CheckIn | None = None
    noted_at: float = 0.0  # when the challenge was captured
    attempt_at: float = 0.0  # last proactive check-in attempt
    acked_nonce: str = ""  # nonce already echoed back to upstream
    acked_at: float = 0.0  # when the echo completed — the cadence anchor
    refused_until: float = 0.0  # check_in_refused silent lock expiry


_CHECK_IN_STORE: dict[str, _CheckInState] = {}

#: ``lane_version`` observed on the last ``/theos`` response (server-side
#: current lane — the only drift signal once old lanes are accepted).
_UPSTREAM_LANE_VERSION: int = 0


def _check_in_state(api_key: str) -> _CheckInState:
    return _CHECK_IN_STORE.setdefault(api_key, _CheckInState())


def _capture_check_in(api_key: str, body: bytes) -> None:
    """Eat the ``check_in`` challenge from a ``/theos`` body (200 or 403)."""
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return
    if not isinstance(payload, dict):
        return
    raw = payload.get("check_in")
    if not isinstance(raw, dict):
        return
    ci = CheckIn(nonce=str(raw.get("nonce") or ""), seconds=int(raw.get("seconds") or 0))
    if not ci.valid:
        return
    st = _check_in_state(api_key)
    st.check_in = ci
    st.noted_at = time.time()


def _mark_check_in_acked(api_key: str, nonce: str) -> None:
    """Record that ``nonce`` was echoed back — only that counts as checked in."""
    if not nonce:
        return
    st = _check_in_state(api_key)
    st.acked_nonce = nonce
    st.acked_at = time.time()


def _lock_check_in(api_key: str) -> None:
    st = _check_in_state(api_key)
    st.refused_until = time.time() + CHECK_IN_REFUSED_LOCK


def _check_in_budget() -> float:
    raw = os.environ.get("DEEPAI_CHECKIN_BUDGET", "").strip()
    if not raw:
        return DEFAULT_CHECK_IN_BUDGET
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_CHECK_IN_BUDGET
    return value if value > 0 else DEFAULT_CHECK_IN_BUDGET


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    reason = getattr(exc, "reason", None)
    return isinstance(reason, (TimeoutError,)) or "timed out" in str(exc).lower()


@dataclass
class Allowance:
    """``/theos`` quota payload (``balance`` / ``granted`` are strings)."""

    enabled: bool = False
    balance: str = ""
    granted: str = ""
    refresh_at: str = ""
    lane_version: int = 0
    check_in: CheckIn | None = None

    @classmethod
    def from_json(cls, raw: bytes) -> Allowance:
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        ci_raw = data.get("check_in")
        ci = None
        if isinstance(ci_raw, dict):
            ci = CheckIn(
                nonce=str(ci_raw.get("nonce") or ""), seconds=int(ci_raw.get("seconds") or 0)
            )
        try:
            lane = int(data.get("lane_version") or 0)
        except (TypeError, ValueError):
            lane = 0
        return cls(
            enabled=bool(data.get("enabled", False)),
            balance=str(data.get("balance") or ""),
            granted=str(data.get("granted") or ""),
            refresh_at=str(data.get("refresh_at") or ""),
            lane_version=lane,
            check_in=ci,
        )


def theos(creds: DeepAICredentials, timeout: float = THEOS_TIMEOUT) -> Allowance:
    """Query the account's free quota / balance — and run the check-in handshake.

    ``/theos`` is the check-in channel: success *and* refusal bodies carry the
    next ``check_in`` challenge. A nonce we sent back is marked acked (that —
    not merely receiving it — completes the check-in), the fresh challenge is
    captured either way, and ``check_in_refused`` puts the account under a
    6-hour silent lock.
    """
    global _UPSTREAM_LANE_VERSION
    st = _check_in_state(creds.api_key)
    # The nonce we are about to echo (per-object override wins, then the store).
    sent_nonce = creds.check_in_nonce or (st.check_in.nonce if st.check_in else "")
    headers = build_theos_headers(creds)

    status, raw = _request(
        creds, "GET", PATH_THEOS, extra_headers=headers, timeout=timeout, op="theos"
    )
    _mark_check_in_acked(creds.api_key, sent_nonce)
    _capture_check_in(creds.api_key, raw)
    if not 200 <= status < 300:
        err = DeepAIHTTPError("theos", status, raw)
        if err.check_in_refused:
            _lock_check_in(creds.api_key)
        raise err
    allowance = Allowance.from_json(raw)
    if allowance.lane_version > 0:
        _UPSTREAM_LANE_VERSION = allowance.lane_version
    return allowance


def ensure_check_in(creds: DeepAICredentials, budget: float | None = None) -> CheckInOutcome:
    """Complete the check-in before inference (desktop ``ensureCheckedIn``).

    Cadence mirrors the Go gateway:

    - a ``check_in_refused`` lock skips the attempt entirely (inference still
      goes out — it just stays on the substitute branch until tomorrow);
    - once a nonce has been echoed back, re-check-in at ``seconds/2``
      (default 300s) measured from the *ack* time — measuring from the note
      time caused a 30s check-in storm in the Go gateway's 2026-11-13 incident;
    - a 30s minimum interval guards the cold-start window;
    - any failure is swallowed: check-in is context, not admission.
    """
    out = CheckInOutcome()
    if creds is None or not creds.api_key:
        return out
    st = _check_in_state(creds.api_key)
    now = time.time()
    if st.refused_until and now < st.refused_until:
        return out
    ci = st.check_in
    if ci is not None and ci.valid and st.acked_at and now - st.acked_at < ci.seconds / 2:
        return out
    if st.attempt_at and now - st.attempt_at < CHECK_IN_MIN_INTERVAL:
        return out
    st.attempt_at = now

    out.attempted = True
    start = time.time()
    try:
        theos(creds, timeout=budget if budget and budget > 0 else _check_in_budget())
    except Exception as exc:
        out.err = exc
        out.timed_out = _is_timeout(exc)
    out.waited = time.time() - start
    return out


def usage_summary(creds: DeepAICredentials, timeout: float = THEOS_TIMEOUT) -> dict[str, Any]:
    """``GET /get_usage_summary`` — subscription / credit summary."""
    return _request_json(
        creds, "GET", PATH_USAGE_SUMMARY, timeout=timeout, op="usage summary", root_path=True
    )


def web_search(creds: DeepAICredentials, payload: dict[str, Any], timeout: float = 30.0) -> Any:
    """``POST /deepai_code/web_search`` — upstream web search."""
    return _request_json(
        creds, "POST", PATH_WEB_SEARCH, body=payload, timeout=timeout, op="web search"
    )


def find_service(creds: DeepAICredentials, payload: dict[str, Any], timeout: float = 30.0) -> Any:
    """``POST /deepai_code/find_service`` — upstream service recommendation."""
    return _request_json(
        creds, "POST", PATH_FIND_SERVICE, body=payload, timeout=timeout, op="find service"
    )


# ── Lane detection ───────────────────────────────────────────────────────────

#: Lane chosen by :func:`detect_lane` (``None`` = use :data:`LANE_VERSION`).
_ACTIVE_LANE: str | None = None


def _lane_candidates() -> list[str]:
    """Probe order: compiled lane first, then newer guesses, then older ones.

    Must start at the compiled lane — probing old lanes first pins the client
    to a stale lane (the 0.3.37-era ``/models`` accepted everything).
    """
    try:
        base = int(LANE_VERSION)
    except ValueError:
        return [LANE_VERSION]
    out = [str(lane) for lane in range(base, base + 7)]
    out += [str(lane) for lane in range(base - 1, 1, -1)]
    return out


def detect_lane(creds: DeepAICredentials, timeout: float = MODELS_TIMEOUT) -> str:
    """Probe ``/models`` with candidate lanes; first 2xx wins.

    Since 2026-11-19 the upstream accepts every lane ≤ current, so this answers
    "which lane works", not "which lane is current" — the latter is only
    observable via ``/theos`` ``lane_version`` (:func:`upstream_lane_version`).
    """
    global _ACTIVE_LANE
    last_err: Exception | None = None
    for lane in _lane_candidates():
        try:
            status, _ = _request(
                creds, "GET", PATH_MODELS, timeout=timeout, op="lane probe", lane_version=lane
            )
            if 200 <= status < 300:
                _ACTIVE_LANE = lane
                return lane
        except Exception as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return _ACTIVE_LANE or LANE_VERSION


def upstream_lane_version() -> int:
    """The ``lane_version`` the upstream last reported on ``/theos`` (0 = unknown)."""
    return _UPSTREAM_LANE_VERSION


# ── Check-in helpers (legacy per-credentials view) ───────────────────────────
#
# These operate on the per-key store but keep the ``DeepAICredentials`` fields
# in sync so one-shot callers (and tests) can drive the state by hand.


def _sync_creds_check_in(creds: DeepAICredentials) -> None:
    st = _CHECK_IN_STORE.get(creds.api_key)
    if st is None or st.check_in is None:
        return
    creds.check_in_nonce = st.check_in.nonce
    creds.check_in_seconds = st.check_in.seconds
    creds.check_in_noted_at = st.noted_at
    creds.check_in_acked_at = st.acked_at
    creds.check_in_refused_until = st.refused_until


def needs_check_in(creds: DeepAICredentials) -> bool:
    """True when the account should attempt a check-in now (Go cadence)."""
    st = _check_in_state(creds.api_key)
    now = time.time()
    if st.refused_until and now < st.refused_until:
        return False
    ci = st.check_in
    if ci is not None and ci.valid and st.acked_at and now - st.acked_at < ci.seconds / 2:
        return False
    return not (st.attempt_at and now - st.attempt_at < CHECK_IN_MIN_INTERVAL)


def is_check_in_locked(creds: DeepAICredentials) -> bool:
    """True while the account sits under the ``check_in_refused`` silent lock."""
    st = _CHECK_IN_STORE.get(creds.api_key)
    return bool(st and st.refused_until and time.time() < st.refused_until)


def acknowledge_check_in(creds: DeepAICredentials, nonce: str, seconds: int) -> None:
    """Record a successful check-in response (challenge + ack)."""
    st = _check_in_state(creds.api_key)
    st.check_in = CheckIn(nonce=nonce, seconds=max(int(seconds), int(CHECK_IN_MIN_INTERVAL)))
    st.noted_at = time.time()
    _mark_check_in_acked(creds.api_key, nonce)
    _sync_creds_check_in(creds)


def lock_check_in(creds: DeepAICredentials) -> None:
    """Lock check-in after a refusal (6-hour cooldown)."""
    _lock_check_in(creds.api_key)
    creds.check_in_refused_until = time.time() + CHECK_IN_REFUSED_LOCK


# ── Headers builder ──────────────────────────────────────────────────────────


def build_headers(
    creds: DeepAICredentials, lane_version: str | None = None, instance_id: str | None = None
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
    lane = lane_version or _ACTIVE_LANE or LANE_VERSION
    machine_fp = machine_fingerprint(creds.machine_uuid) or creds.machine_id

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        HEADER_KEY_NAME: creds.api_key,
        HEADER_LANE: lane,
        HEADER_MACHINE: machine_fp,
        HEADER_INSTANCE: instance_id or get_instance_id(),
        **DESKTOP_INFERENCE_HEADERS,
    }
    return headers


def build_theos_headers(
    creds: DeepAICredentials, lane_version: str | None = None, instance_id: str | None = None
) -> dict[str, str]:
    """Build headers for a /theos request (adds the check-in nonce and beacon).

    The beacon is ``v=<version>;up=<uptime>;pi=<0|1>``, where ``pi`` reports
    whether this process forwarded an inference request within the current
    check-in window (``seconds``, default 600). The nonce comes from the
    per-key check-in store, with the per-credentials field as an override.
    """
    headers = build_headers(creds, lane_version, instance_id)

    st = _CHECK_IN_STORE.get(creds.api_key)
    store_ci = st.check_in if st else None
    nonce = creds.check_in_nonce or (store_ci.nonce if store_ci else "")
    if nonce:
        headers[HEADER_CHECK_IN] = nonce

    seconds = creds.check_in_seconds
    if store_ci is not None and store_ci.seconds > 0:
        seconds = store_ci.seconds
    window = seconds if seconds > 0 else 600
    uptime = int(time.time() - creds.process_start)
    pi = 1 if _LAST_RELAY_AT and time.time() - _LAST_RELAY_AT < window else 0
    headers[HEADER_BEACON] = f"v={APP_VERSION};up={uptime};pi={pi}"

    return headers


# ── Chat body shaping (desktop request shape) ────────────────────────────────

#: Fallback system prompt when the upstream rejects a body-less request.
DEFAULT_SYSTEM_PROMPT = "You are a helpful AI assistant. Answer the user's request directly."

#: Fields the desktop client sends on chat requests (plus sampling knobs that
#: change semantics — dropping them would silently alter the request).
_DESKTOP_CHAT_KEYS = {
    "model",
    "messages",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "max_tokens",
    "max_completion_tokens",
    "temperature",
    "top_p",
    "stop",
    "stream",
    "stream_options",
    "store",
    "seed",
    "service_tier",
    "reasoning_effort",
    "prompt_cache_key",
}


def _has_system_message(messages: list[Any]) -> bool:
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") in ("system", "developer"):
            return True
    return False


def ensure_system_message(
    body: dict[str, Any], system_prompt: str = ""
) -> tuple[dict[str, Any], bool]:
    """Insert a default system message when the body has none.

    Unlike :func:`chat_body_fallback` this does **not** touch any other field,
    so it is safe to run preemptively. Returns ``(body, inserted)``.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return body, False
    if _has_system_message(messages):
        return body, False
    prompt = system_prompt or DEFAULT_SYSTEM_PROMPT
    new_body = dict(body)
    new_body["messages"] = [{"role": "system", "content": prompt}, *messages]
    return new_body, True


def chat_body_fallback(body: dict[str, Any], system_prompt: str = "") -> dict[str, Any] | None:
    """Converge a chat body to the desktop shape after a 400 shape rejection.

    Keeps only the desktop whitelist fields and guarantees a leading system
    message. Returns ``None`` when the body cannot be reshaped (retry is
    pointless). Mirrors the Go ``ChatBodyFallback``.
    """
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return None
    prompt = system_prompt or DEFAULT_SYSTEM_PROMPT
    strict = {k: v for k, v in body.items() if k in _DESKTOP_CHAT_KEYS}
    if not _has_system_message(messages):
        strict["messages"] = [{"role": "system", "content": prompt}, *messages]
    else:
        strict["messages"] = messages
    return strict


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

    Free-model rule mirrors the Go ``Model.Free()``: an explicit
    ``theosPerRequest`` decides (``"0"`` / ``"0.0"`` / ``"0.00"`` = free),
    and only when the field is absent does ``premier`` decide.
    """
    global _last_models_error

    creds = load_deepai_credentials()
    if creds is None:
        _last_models_error = "no DeepAI credentials"
        return []

    try:
        status, raw = _request(
            creds, "GET", PATH_MODELS, timeout=MODELS_TIMEOUT, op="model catalog"
        )
    except DeepAIHTTPError as exc:
        _last_models_error = str(exc)
        return []
    except Exception as exc:
        _last_models_error = f"{type(exc).__name__} fetching /models: {exc}"
        return []
    if not 200 <= status < 300:
        detail = raw[:200].decode("utf-8", "replace").strip()
        _last_models_error = f"HTTP {status} from /models: {detail}"
        return []
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        _last_models_error = f"invalid JSON from /models: {exc}"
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
        theos = str(m.get("theosPerRequest") or "")
        is_free = theos in ("0", "0.0", "0.00") if theos else not premier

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


def _deepai_retry_delay(info: dict[str, Any], context: dict[str, Any]) -> float | None:
    """``before_provider_retry`` listener: honor ``409 session_busy``.

    The upstream rejects with ``session_busy`` + ``Retry-After`` when the
    account's coding capacity is in use (the Go gateway waits it out and
    retries). Only DeepAI requests get the delay; everything else returns
    ``None`` and the transport raises as usual.
    """
    if context.get("provider", "").lower() != "deepai":
        return None
    if int(info.get("status") or 0) != 409:
        return None
    body = str(info.get("body") or "")
    if CODE_SESSION_BUSY not in body:
        return None
    headers = info.get("headers")
    raw: Any = None
    get = getattr(headers, "get", None)
    if get is not None:
        raw = get("Retry-After") or get("retry-after")
    elif isinstance(headers, dict):
        raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None or str(raw).strip() == "":
        return 2.0  # Go fallback when the header is absent
    try:
        secs = int(str(raw).strip())
    except (TypeError, ValueError):
        return 2.0
    return float(min(max(secs, 1), 30))


def register_deepai_headers_listener() -> None:
    """Register the DeepAI provider hooks (headers + capacity retry).

    Call once at import time so every SDK request for the ``deepai`` provider
    carries the correct lane protocol headers — and completes the /theos
    check-in first (cadence-gated, off the event loop, never fatal). The error
    listener honors ``409 session_busy`` by asking the transport to wait
    ``Retry-After`` and retry.
    """
    from ctx.ai.provider_hooks import register_error_listener, register_headers_listener

    @register_error_listener
    def _deepai_error_listener(info: dict[str, Any], context: dict[str, Any]) -> float | None:
        return _deepai_retry_delay(info, context)

    @register_headers_listener
    async def _deepai_headers(headers: dict[str, str | None], context: dict[str, Any]) -> None:
        if context.get("provider", "").lower() != "deepai":
            return
        creds = load_deepai_credentials()
        if creds is None:
            return
        # The check-in is what moves the account from the substitute model
        # branch to the real one; it is cadence-gated and failure-tolerant.
        await asyncio.to_thread(ensure_check_in, creds)
        h = build_headers(creds)
        # Remove the default "Authorization: Bearer" header — DeepAI uses Api-Key
        headers["Authorization"] = None  # type: ignore[index]
        headers.update(h)  # type: ignore[arg-type]
        # The beacon's ``pi`` bit reports whether this process relayed inference
        # inside the check-in window, so this is where that fact is recorded.
        mark_relay()


# Auto-register on import so the SDK layer picks it up
register_deepai_headers_listener()
