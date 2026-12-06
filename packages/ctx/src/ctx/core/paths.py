import logging
import os
from pathlib import Path

CONFIG_DIR_NAME = "ctx"

logger = logging.getLogger(__name__)


def get_config_dir() -> Path:
    # ~/.ctx is the one config home. XDG_CONFIG_HOME is deliberately not
    # honoured: GUI terminals routinely export it while shell sessions do
    # not, and the flip silently switched users between ~/.ctx and
    # ~/.config/ctx -- different DB, config, and API keys, depending on
    # how ctx happened to be launched.
    #
    # Be robust when HOME is empty/unset (e.g. `env -i`, some `uv tool`
    # shims, or sudo without -H). Path.home() then returns `/` and
    # `/.ctx` is not writable -> `Failed to write model cache for ...:
    # Permission denied: '/.ctx'` and the user sees "not writing to
    # ~/.ctx". Prefer HOME, then fallbacks.
    home = os.environ.get("HOME")
    if home:
        p = Path(home)
        if str(p) not in ("", "/"):
            return p / f".{CONFIG_DIR_NAME}"
    # Fallback: Path.home() may still be `/` when HOME is empty, so
    # try to expand `~` via os.path.expanduser and guard against `/`.
    try:
        h = Path.home()
        if str(h) not in ("", "/"):
            return h / f".{CONFIG_DIR_NAME}"
    except Exception:  # noqa: BLE001
        logger.debug("home-based config dir lookup failed", exc_info=True)
    # Try pwd database (works even when HOME is unset).
    try:
        import pwd

        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir and pw_dir != "/":
            return Path(pw_dir) / f".{CONFIG_DIR_NAME}"
    except Exception:  # noqa: BLE001
        logger.debug("pwd-based config dir lookup failed", exc_info=True)
    # Last resort: use current directory's `.ctx` so we don't silently
    # write to `/.ctx` and lose data.
    return Path.cwd() / f".{CONFIG_DIR_NAME}"


def get_agents_dir() -> Path:
    # Keep consistent with get_config_dir for HOME handling, but agents
    # have historically lived at `~/.agents`.
    home = os.environ.get("HOME")
    if home and str(Path(home)) not in ("", "/"):
        return Path(home) / ".agents"
    try:
        h = Path.home()
        if str(h) not in ("", "/"):
            return h / ".agents"
    except Exception:  # noqa: BLE001
        logger.debug("home-based agents dir lookup failed", exc_info=True)
    try:
        import pwd

        pw_dir = pwd.getpwuid(os.getuid()).pw_dir
        if pw_dir and pw_dir != "/":
            return Path(pw_dir) / ".agents"
    except Exception:  # noqa: BLE001
        logger.debug("pwd-based agents dir lookup failed", exc_info=True)
    return Path.cwd() / ".agents"


def shorten_path(path: str) -> str:
    """Shorten path for display (replace $HOME with ~)."""
    try:
        home = str(Path.home())
        if path.startswith(home):
            return "~" + path[len(home) :]
    except Exception:  # noqa: BLE001
        logger.debug("shorten_path failed", exc_info=True)
    return path
