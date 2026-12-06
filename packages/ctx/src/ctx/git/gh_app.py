"""GitHub App authentication + bot commit identity for the Ctx coding agent.

A GitHub App (not a plain machine-user account) is what gives Ctx commits the
``ctx-code[bot]`` attribution that ``claude[bot]`` / ``dependabot[bot]``
use. GitHub generates the app's RSA private key (PEM) for you when the app is
created via the manifest flow — it is never generated here.

Flow:
  1. Create the app via ``.agents/skills/ctx-gh-app/`s SKILL.md` (one browser click).
  2. `GitHubAppConfig` holds the App ID + PEM path + slug (written by the skill).
  3. At commit time the bash tool injects ``GIT_AUTHOR_*`` / ``GIT_COMMITTER_*``
     env vars pointing at the bot identity, so every Ctx commit is attributed to
     ``ctx-code[bot]`` without touching the user's personal git config.
  4. Push auth (1h installation token) is wired per-repo by ``configure_repo``.

Two non-obvious facts the implementation bakes in (both flagged in the
referenced dev-to / josh-ops write-ups):
  * the noreply email uses the **bot user's** numeric ID, NOT the App ID;
  * the bot user (``slug[bot]``) only exists after the app is **installed** on a repo.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from ctx.core.paths import get_config_dir


# JWT signing uses ``cryptography`` from the ``gh-app`` extra, imported at its
# point of use so a plain install can import this module. HTTP uses aiohttp,
# which is a hard dependency of ``ctx``.
def _run_async(coro: Any) -> Any:
    """Run *coro* from a synchronous caller, including from inside a loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _request_json(
    method: str, url: str, headers: dict[str, str], *, body: dict[str, Any] | None = None
) -> tuple[int, Any]:
    timeout = aiohttp.ClientTimeout(total=5)
    async with (
        aiohttp.ClientSession(timeout=timeout) as session,
        session.request(method, url, headers=headers, json=body) as response,
    ):
        return response.status, await response.json(content_type=None)


_APP_DIR = get_config_dir() / "gh_app"
_CONFIG_PATH = _APP_DIR / "config.json"
_BOT_ID_CACHE = _APP_DIR / "bot_user_id.json"

# Installation tokens live 1h; refresh a bit early to avoid edge expiry.
_TOKEN_TTL_SECONDS = 55 * 60
# Bot user IDs are stable (they only change if the app is recreated); cache on
# disk keyed by App ID so we don't hit the API on every process start.
_BOT_ID_CACHE_TTL = 24 * 3600

_GITHUB_API = "https://api.github.com"


@dataclass
class GitHubAppConfig:
    """Persistent configuration for the Ctx GitHub App identity."""

    app_id: str
    app_slug: str
    pem_path: str
    commit_as_bot: bool = True
    # owner/repo the app's installation token should target; set by configure_repo.
    push_remote_owner: str = ""
    push_remote_repo: str = ""

    @classmethod
    def load(cls, path: Path | None = None) -> GitHubAppConfig | None:
        p = path or _CONFIG_PATH
        if not p.exists():
            return None
        data = json.loads(p.read_text())
        return cls(
            app_id=str(data["app_id"]),
            app_slug=data["app_slug"],
            pem_path=data["pem_path"],
            commit_as_bot=data.get("commit_as_bot", True),
            push_remote_owner=data.get("push_remote_owner", ""),
            push_remote_repo=data.get("push_remote_repo", ""),
        )

    def save(self, path: Path | None = None) -> None:
        p = path or _CONFIG_PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "app_id": self.app_id,
            "app_slug": self.app_slug,
            "pem_path": self.pem_path,
            "commit_as_bot": self.commit_as_bot,
            "push_remote_owner": self.push_remote_owner,
            "push_remote_repo": self.push_remote_repo,
        }
        p.write_text(json.dumps(data, indent=2))
        os.chmod(p, 0o600)

    @property
    def pem(self) -> str:
        return Path(self.pem_path).read_text()


def is_configured() -> bool:
    """True if a GitHub App config exists and looks usable."""
    cfg = GitHubAppConfig.load()
    if cfg is None:
        return False
    try:
        Path(cfg.pem_path).read_text()
    except OSError:
        return False
    return True


def _b64url(data: bytes) -> str:
    """Unpadded URL-safe base64, as required by the JWT spec."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_jwt(cfg: GitHubAppConfig) -> str:
    """Sign a short-lived (10 min) JWT with the App's private key (RS256).

    GitHub App authentication needs only three claims and a plain RS256
    signature, so signing directly with ``cryptography`` (already part of the
    ``gh-app`` extra) avoids carrying a separate JWT package.
    """
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {"iat": now - 30, "exp": now + 600, "iss": cfg.app_id}
    compact = ".".join(
        _b64url(json.dumps(part, separators=(",", ":")).encode()) for part in (header, payload)
    )
    key = serialization.load_pem_private_key(cfg.pem.encode(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("GitHub App private key must be RSA")
    signature = key.sign(compact.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{compact}.{_b64url(signature)}"


def _headers(jwt_or_token: str, as_app: bool = True) -> dict[str, str]:
    return {
        "Authorization": (f"Bearer {jwt_or_token}") if as_app else f"token {jwt_or_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


# (token, expires_at) in-memory cache across the process lifetime.
_cached_token: tuple[str, float] = ("", 0.0)


async def _mint_installation_token(cfg: GitHubAppConfig, owner: str, repo: str) -> str:
    global _cached_token
    jwt_token = make_jwt(cfg)
    installation_id = await _resolve_installation_id(cfg, jwt_token, owner, repo)
    status, body = await _request_json(
        "POST",
        f"{_GITHUB_API}/app/installations/{installation_id}/access_tokens",
        _headers(jwt_token),
        body={"repository": f"{owner}/{repo}"},
    )
    if status >= 400:
        raise RuntimeError(f"GitHub App token request failed with HTTP {status}")
    token = body["token"]
    raw_expiry = body.get("expires_at")
    if raw_expiry:
        # GitHub returns ISO-8601, e.g. "2026-09-12T00:00:00Z".
        expires_at = time.strptime(raw_expiry, "%Y-%m-%dT%H:%M:%SZ")
        expires_at = time.mktime(expires_at)
    else:
        expires_at = time.time() + _TOKEN_TTL_SECONDS
    # Refresh 5 min before real expiry so we never hand out a dead token.
    _cached_token = (token, expires_at - 300)
    return token


def get_installation_token(cfg: GitHubAppConfig, owner: str, repo: str) -> str:
    """Mint (or reuse a still-valid) installation token for owner/repo.

    Tokens live up to 1h. We cache for the process lifetime and refresh ~5 min
    before expiry to avoid hitting the API on every push.
    """
    token, expires_at = _cached_token
    if token and time.time() < expires_at:
        return token
    return _run_async(_mint_installation_token(cfg, owner, repo))


async def _resolve_installation_id(
    cfg: GitHubAppConfig, jwt_token: str, owner: str, repo: str
) -> int:
    """Find the installation ID for this app on owner/repo."""
    status, body = await _request_json(
        "GET", f"{_GITHUB_API}/repos/{owner}/{repo}/installation", _headers(jwt_token)
    )
    if status == 200:
        return int(body["id"])
    # Fallback: list installations and match by slug + repo.
    status, installations = await _request_json(
        "GET", f"{_GITHUB_API}/app/installations", _headers(jwt_token)
    )
    if status >= 400:
        raise RuntimeError(f"GitHub App installation lookup failed with HTTP {status}")
    for inst in installations:
        if inst.get("app_slug") != cfg.app_slug:
            continue
        if f"{owner}/{repo}" in {
            f"{r['owner']}/{r['name']}" for r in inst.get("repositories", [])
        }:
            return int(inst["id"])
    raise RuntimeError(
        f"App '{cfg.app_slug}' is not installed on {owner}/{repo}. "
        "Install it via the app settings page."
    )


_cached_bot_id: tuple[str, int] = ("", 0)
_cached_bot_id_at = 0.0


def _load_bot_id_from_disk(cfg: GitHubAppConfig) -> tuple[int, float] | None:
    if not _BOT_ID_CACHE.exists():
        return None
    try:
        data = json.loads(_BOT_ID_CACHE.read_text())
        if data.get("app_id") != cfg.app_id:
            return None
        cached_at = float(data.get("cached_at", 0))
        if time.time() - cached_at > _BOT_ID_CACHE_TTL:
            return None
        return int(data["bot_user_id"]), cached_at
    except (json.JSONDecodeError, KeyError, ValueError, TypeError):
        return None


def _save_bot_id_to_disk(cfg: GitHubAppConfig, bot_id: int) -> None:
    try:
        _BOT_ID_CACHE.parent.mkdir(parents=True, exist_ok=True)
        _BOT_ID_CACHE.write_text(
            json.dumps({"app_id": cfg.app_id, "bot_user_id": bot_id, "cached_at": time.time()})
        )
    except OSError:
        pass


def get_bot_user_id(cfg: GitHubAppConfig, jwt_token: str | None = None) -> int:
    """Resolve the bot user's numeric ID from ``GET /users/<slug>[bot]``.

    This is the **bot user's** ID (the ``slug[bot]`` machine account), NOT the
    App ID. Using the App ID in the noreply commit email yields an unverified
    commit without the ``[bot]`` badge — a very common mistake.
    """
    global _cached_bot_id, _cached_bot_id_at
    slug, bot_id = _cached_bot_id
    now = time.time()
    if slug == cfg.app_slug and _cached_bot_id_at and now - _cached_bot_id_at < 3600:
        return bot_id

    # Try disk cache (persists across process restarts)
    disk = _load_bot_id_from_disk(cfg)
    if disk is not None:
        bot_id, cached_at = disk
        _cached_bot_id = (cfg.app_slug, bot_id)
        _cached_bot_id_at = cached_at
        return bot_id

    if jwt_token is None:
        jwt_token = make_jwt(cfg)
    encoded = f"{cfg.app_slug}%5Bbot%5D"  # URL-encode [ and ]
    status, body = _run_async(
        _request_json("GET", f"{_GITHUB_API}/users/{encoded}", _headers(jwt_token))
    )
    if status >= 400:
        raise RuntimeError(f"GitHub App bot user lookup failed with HTTP {status}")
    bot_id = int(body["id"])
    _cached_bot_id = (cfg.app_slug, bot_id)
    _cached_bot_id_at = time.time()
    _save_bot_id_to_disk(cfg, bot_id)
    return bot_id


def committer_identity(cfg: GitHubAppConfig) -> tuple[str, str, int]:
    """Return ``(name, email, bot_user_id)`` for ``git config``.

    name  = ``<slug>[bot]``
    email = ``<bot_user_id>+<slug>[bot]@users.noreply.github.com``
    """
    jwt_token = make_jwt(cfg)
    bot_id = get_bot_user_id(cfg, jwt_token)
    name = f"{cfg.app_slug}[bot]"
    email = f"{bot_id}+{cfg.app_slug}[bot]@users.noreply.github.com"
    return name, email, bot_id


def committer_env_vars(cfg: GitHubAppConfig) -> dict[str, str]:
    """Env vars to inject into bash so git commits are attributed to the bot.

    Returned keys: ``GIT_AUTHOR_NAME``, ``GIT_AUTHOR_EMAIL``,
    ``GIT_COMMITTER_NAME``, ``GIT_COMMITTER_EMAIL``. Empty dict on failure.
    """
    if not cfg.commit_as_bot:
        return {}
    try:
        name, email, _ = committer_identity(cfg)
    except Exception:  # noqa: BLE001
        # Never let identity resolution block a bash command. Fall back to the
        # user's existing git config instead of failing.
        return {}
    return {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }


def resolve_committer_vars() -> dict[str, str]:
    """Public entry point used by the bash tool's environment builder.

    Cheap fast-path: returns cached env vars (or ``{}``) without network on
    cache hits. Only does an API call on the first run in a process (or when the
    disk cache is cold/stale), and fails closed (returns ``{}``) on any error.
    """
    cfg = GitHubAppConfig.load()
    if cfg is None or not cfg.commit_as_bot:
        return {}
    return committer_env_vars(cfg)
