"""Minimal MCP config editing for vx, independent of ctx-agent."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def write_mcp_config(path: Path, parsed: dict[str, Any]) -> None:
    """Write atomically, matching the indentation the file already used."""
    indent = 2
    if path.is_file():
        text = path.read_text(encoding="utf-8")
        match = re.search(r"^([ \t]+)\S", text, re.MULTILINE)
        if match:
            indent = len(match.group(1))
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(parsed, indent=indent) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_mcp_server_config(path: Path, name: str, patch: dict[str, Any]) -> None:
    """Apply ``patch`` to one server in ``mcp.json``, creating the file if needed.

    Other content in the file is preserved. ``enabled: True`` removes the key
    rather than writing it, so a file never accumulates explicit defaults.
    """
    parsed: dict[str, Any] = {}
    if path.is_file():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not _is_record(loaded):
            raise ValueError(f"{path}: expected a JSON object")
        parsed = loaded
    raw_entries = parsed.get("mcpServers")
    entries: dict[str, Any] = {}
    if raw_entries is not None:
        if not _is_record(raw_entries):
            raise ValueError(f'{path}: expected an "mcpServers" object')
        entries = dict(raw_entries)
    if name not in entries:
        raise ValueError(f'{path} does not define MCP server "{name}"')

    server = dict(entries[name])
    for key, value in patch.items():
        if key == "enabled":
            if value:
                server.pop("enabled", None)
            else:
                server["enabled"] = False
        else:
            server[key] = value
    entries[name] = server
    parsed["mcpServers"] = entries
    write_mcp_config(path, parsed)
