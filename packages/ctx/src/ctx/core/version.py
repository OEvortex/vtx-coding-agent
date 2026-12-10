import json
import logging
import tomllib
from importlib import metadata
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

logger = logging.getLogger(__name__)


def _get_project_metadata() -> tuple[str, str]:
    pyproject_path = Path(__file__).resolve().parents[3] / "pyproject.toml"
    if pyproject_path.exists():
        try:
            data = tomllib.loads(pyproject_path.read_text())
            project = data["project"]
            return project["name"], project["version"]
        except Exception:  # noqa: BLE001
            logger.debug("project metadata read failed", exc_info=True)
    return "ctx-sdk", "2.0.3"


PACKAGE_NAME, _FALLBACK_VERSION = _get_project_metadata()


def _is_editable_install() -> bool:
    try:
        dist = metadata.distribution(PACKAGE_NAME)
    except PackageNotFoundError:
        return False
    direct_url = dist.read_text("direct_url.json")
    if not direct_url:
        return False
    try:
        return json.loads(direct_url).get("dir_info", {}).get("editable", False)
    except json.JSONDecodeError:
        return False


if _is_editable_install():
    VERSION = "editable"  # Local editable build, not a released version
else:
    try:
        VERSION = version(PACKAGE_NAME)
    except PackageNotFoundError:
        VERSION = _FALLBACK_VERSION


def format_version() -> str:
    """Human-friendly version label for display (e.g. ``v0.2.3`` / ``v-editable``)."""
    return "v-editable" if VERSION == "editable" else f"v{VERSION}"
