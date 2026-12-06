"""
AGENTS.md discovery and loading.

Discovers AGENTS.md (or CLAUDE.md) files from:
1. Global config dir (~/.ctx/)
2. Ancestor directories from cwd up to git root or home directory (closest last)
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from ctx.core.paths import get_config_dir

from ._xml import escape_xml

logger = logging.getLogger(__name__)

CONTEXT_FILE_CANDIDATES = ["AGENTS.md", "CLAUDE.md"]


@dataclass
class ContextFile:
    path: str
    content: str


def _find_git_root(start: Path, boundary: Path | None = None) -> Path | None:
    if boundary is not None:
        boundary = boundary.resolve()
    current = start.resolve()
    while True:
        if (current / ".git").is_dir():
            return current
        parent = current.parent
        if parent == current:
            return None
        if boundary is not None and not parent.is_relative_to(boundary):
            return None
        current = parent


def _get_stop_directory(cwd: Path, boundary: Path | None = None) -> Path:
    home = Path.home()
    git_root = _find_git_root(
        cwd, boundary=boundary or (home if cwd.is_relative_to(home) else None)
    )
    if git_root:
        return git_root
    try:
        cwd.relative_to(home)
        return home
    except ValueError:
        return cwd


def _load_context_from_dir(directory: Path) -> ContextFile | None:
    for filename in CONTEXT_FILE_CANDIDATES:
        filepath = directory / filename
        if filepath.is_file():
            try:
                content = filepath.read_text(encoding="utf-8")
                return ContextFile(path=str(filepath), content=content)
            except Exception:  # noqa: BLE001
                logger.debug("AGENTS.md read failed: %s", filepath, exc_info=True)
    return None


def load_agent_mds(cwd: str | None = None) -> list[ContextFile]:
    """
    Load all AGENTS.md files from config dir and ancestor directories.

    Discovery order:
    1. Global config dir (~/.ctx/) - loaded first
    2. Ancestor directories from stop dir down to cwd - closest to cwd loaded last

    Stop directory is determined by:
    - Git root (if cwd is inside a git repository)
    - Home directory (otherwise)

    This means project-specific instructions appear after global ones.
    """
    resolved_cwd = Path(cwd) if cwd else Path.cwd()
    resolved_cwd = resolved_cwd.resolve()

    context_files: list[ContextFile] = []
    seen_paths: set[str] = set()

    # 1. Load from global agents dir
    agents_dir = get_config_dir()
    if agents_dir.exists():
        global_context = _load_context_from_dir(agents_dir)
        if global_context:
            context_files.append(global_context)
            seen_paths.add(global_context.path)

    # 2. Determine stop directory (git root or home)
    stop_dir = _get_stop_directory(resolved_cwd)

    # 3. Collect from ancestors (stop_dir to cwd, so closest is last)
    ancestor_files: list[ContextFile] = []
    current = resolved_cwd

    while True:
        context_file = _load_context_from_dir(current)
        if context_file and context_file.path not in seen_paths:
            ancestor_files.insert(0, context_file)
            seen_paths.add(context_file.path)
        if current == stop_dir:
            break
        current = current.parent

    context_files.extend(ancestor_files)

    return context_files


def formatted_agent_mds(agents_files: list[ContextFile]) -> str:
    if not agents_files:
        return ""

    lines = [
        "# Project Context",
        "",
        "Project guidelines for coding agents.",
        "",
        "<project_guidelines>",
    ]

    for ctx in agents_files:
        lines.append(f'<file path="{escape_xml(ctx.path)}">')
        # The body is prose and code, not markup. Escaping it turned every
        # apostrophe into ``&apos;`` and every ``<placeholder>`` into
        # ``&lt;placeholder&gt;``, so the model read mangled text and mangled
        # examples. The tags delimit the file; they do not make it XML.
        lines.append(ctx.content)
        lines.append("</file>")

    lines.append("</project_guidelines>")

    return "\n".join(lines)
