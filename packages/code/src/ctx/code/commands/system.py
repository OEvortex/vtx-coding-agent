"""``/skills``, ``/tools``, ``/reload`` and ``/update``.

These are the commands that talk about the environment rather than the
conversation, ported from ctx-code's catalog, reload and update mixins.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from ctx.agent.tools import get_tools_with_extras
from ctx.code.commands.base import CommandSupport
from ctx.core.config import config, reload_config

#: Category title when a skill declares none.
UNCATEGORIZED = "general"


def _is_local_skill(skill: object) -> bool:
    """A project skill rather than the global catalog."""
    if getattr(skill, "bundled", False):
        return False
    path = getattr(skill, "path", "") or ""
    if not path:
        return False
    try:
        from ctx.core.paths import get_agents_dir

        global_dir = (get_agents_dir() / "skills").resolve(strict=False)
        return not Path(path).resolve(strict=False).is_relative_to(global_dir)
    except Exception:  # noqa: BLE001
        return False


def _skill_sections(skills: list[object]) -> list[tuple[str, list[tuple[str, str]]]]:
    """Skills grouped by category, local ones marked, counts in the titles."""
    groups: dict[str, list[object]] = {}
    for skill in skills:
        category = getattr(skill, "category", None) or UNCATEGORIZED
        groups.setdefault(category, []).append(skill)
    sections: list[tuple[str, list[tuple[str, str]]]] = []
    for category in sorted(groups):
        members = sorted(groups[category], key=lambda s: getattr(s, "name", ""))
        rows = [
            (
                getattr(skill, "name", ""),
                ("local · " if _is_local_skill(skill) else "")
                + " ".join((getattr(skill, "description", "") or "").split())[:70],
            )
            for skill in members
        ]
        sections.append((f"{category} ({len(members)})", rows))
    return sections


def _tool_sections(tools: list[object]) -> list[tuple[str, list[tuple[str, str]]]]:
    """Every available tool by name, under one built-in section."""
    names = sorted(str(getattr(tool, "name", "")) for tool in tools)
    if not names:
        return []
    return [(f"built-in ({len(names)})", [(name, "") for name in names])]


class SystemCommands(CommandSupport):
    # -- /attach ---------------------------------------------------------

    def _handle_attach_command(self, args: str) -> None:
        """``/attach path.png`` binds an image to the next prompt.

        ctrl+v is the quick road, but a terminal that eats the key or a file
        found by name needs a word, so the same list also shows and clears.
        """
        from ctx.code import attachments as attach

        pending = getattr(self, "_attachments", None)
        if pending is None:
            self._warn("this build cannot carry images")
            return
        argument = args.strip()
        if not argument:
            if not pending:
                self._notice("no images attached · /attach <path> or ctrl+v")
                return
            self._report(
                f"Attached — {len(pending)} image{'s' if len(pending) > 1 else ''}",
                [
                    (
                        "Images",
                        [
                            (item.label, " ".join(filter(None, [item.size_label, item.mime_type])))
                            for item in pending
                        ],
                    )
                ],
            )
            return
        if argument in ("clear", "none", "off"):
            pending.clear()
            self._ok("cleared the attached images")
            return
        found = attach.from_path(argument, self.cwd)
        if found is None:
            self._fail(f"not an image: {argument}")
            return
        pending.append(found)
        chip = f"{found.label} {found.size_label}".strip()
        self._ok(f"attached {chip}")

    # -- /skills and /tools ----------------------------------------------

    def _handle_skills_command(self) -> None:
        rt = self.runtime
        context = getattr(rt, "context", None) if rt else None
        skills = list(getattr(context, "skills", None) or [])
        if not skills:
            self._warn("no skills are loaded in this session")
            return
        for path, message in getattr(context, "skill_warnings", None) or []:
            self._warn(f"warning in {path}: {message}")
        self._report(f"Skills — {len(skills)} loaded", _skill_sections(skills))

    def _handle_tools_command(self) -> None:
        tools = list(getattr(self.runtime, "tools", None) or [])
        if not tools:
            self._warn("no tools are loaded in this session")
            return
        self._report(f"Tools — {len(tools)} available", _tool_sections(tools))

    # -- /reload ---------------------------------------------------------

    def _handle_reload_command(self, args: str) -> None:
        if args.strip():
            self._warn("usage: /reload")
            return
        if not self._require_idle("reload"):
            return
        rt = self.runtime
        if rt is None:
            return
        self._spawn(self._do_reload())

    async def _do_reload(self) -> None:
        from ctx.plugins.bootstrap import active_host
        from ctx.plugins.bus import ExtensionBus
        from ctx.plugins.event_contract import SESSION_SHUTDOWN

        rt = self.runtime
        if rt is None:
            return

        before = self._reload_snapshot()

        # 1. Let the outgoing composition release what it cached.
        host = active_host()
        old_bus = ExtensionBus(host.hub) if host is not None else None
        if old_bus is not None:
            with contextlib.suppress(Exception):
                old_bus.emit_sync(
                    SESSION_SHUTDOWN,
                    cwd=self.cwd,
                    session_id=rt.session.id if rt.session else "",
                    reason="reload",
                )

        # 2. Config first: agent discovery reads it.
        try:
            reload_config()
        except Exception as exc:  # noqa: BLE001
            self._fail(f"config reload failed: {exc}")

        # 3. Custom provider files.
        self._reload_custom_providers()

        # 4. Agents, keeping the active profile if it still resolves.
        from ctx.agent.agents import load_all_agents

        agent_loaded, agent_errors = load_all_agents(
            cwd=self.cwd, configured=list(config.agents.files)
        )
        for error in agent_errors:
            self._fail(f"agent: {error}")
        rt.agent_registry.agents = agent_loaded
        rt.agent_registry.errors = agent_errors
        previous: str | None = before.get("active_agent") or None
        if previous is not None and rt.agent_registry.set_active(previous) is None:
            self._warn(f"active agent {previous!r} no longer resolves; continuing without it")
        active = rt.agent_registry.active

        # 5. Rebuild the tool set from the new inventory.
        ext_tools: list[Any] = []
        if active is not None:
            ext_tools.extend(active.local_tools.values())
        tools = (
            get_tools_with_extras(None, ext_tools)  # type: ignore[arg-type]
            if ext_tools
            else get_tools_with_extras()
        )

        # 6. Rebind resources, then tell codemode to re-snapshot its sandbox.
        try:
            rt.rebind_resources(
                tools=tools,
                extensions=old_bus,
                agent_registry=rt.agent_registry,
                active_agent=active,
            )
        except Exception as exc:  # noqa: BLE001
            self._fail(f"rebind failed: {exc}")
        for tool in getattr(rt, "tools", []):
            refresh = getattr(tool, "refresh", None)
            if callable(refresh):
                with contextlib.suppress(Exception):
                    refresh()

        # 7. Context and system prompt.
        try:
            rt.reload_context()
        except Exception as exc:  # noqa: BLE001
            self._fail(f"context reload failed: {exc}")

        after = self._reload_snapshot()
        self._report_reload(before, after)

    def _reload_snapshot(self) -> dict[str, Any]:
        rt = self.runtime
        context = getattr(rt, "context", None) if rt else None
        active = rt.agent_registry.active if rt else None
        return {
            "tools": sorted(str(getattr(t, "name", "")) for t in getattr(rt, "tools", []) or []),
            "skills": len(getattr(context, "skills", None) or []),
            "agents": len(rt.agent_registry.agents) if rt else 0,
            "commands": len(rt.active_commands()) if rt is not None else 0,
            "providers": self._provider_count(),
            "theme": config.ui.theme,
            "permissions": config.permissions.mode,
            "active_agent": (active.definition.name if active else None),
        }

    @staticmethod
    def _provider_count() -> int:
        try:
            from ctx.ai.provider_catalog import custom_provider_slugs

            return len(custom_provider_slugs())
        except Exception:  # noqa: BLE001
            return 0

    def _reload_custom_providers(self) -> None:
        try:
            from ctx.ai.provider_catalog import reload_custom_providers

            reload_custom_providers()
        except Exception as exc:  # noqa: BLE001
            self._fail(f"provider reload failed: {exc}")

    def _report_reload(self, before: dict[str, Any], after: dict[str, Any]) -> None:
        changes: list[str] = []
        before_tools = set(before.get("tools") or [])
        after_tools = set(after.get("tools") or [])
        added = sorted(after_tools - before_tools)
        removed = sorted(before_tools - after_tools)
        if added:
            changes.append(f"+{', '.join(added)}")
        if removed:
            changes.append(f"-{', '.join(removed)}")
        for key, label in (
            ("skills", "skills"),
            ("agents", "agents"),
            ("commands", "commands"),
            ("providers", "providers"),
        ):
            delta = int(after.get(key, 0) or 0) - int(before.get(key, 0) or 0)
            if delta:
                changes.append(f"{label} {delta:+d}")
        rows = [
            ("tools", f"{len(after_tools)} available"),
            ("skills", str(after.get("skills", 0))),
            ("agents", str(after.get("agents", 0))),
            ("commands", str(after.get("commands", 0))),
            ("providers", str(after.get("providers", 0))),
            ("theme", str(after.get("theme", ""))),
            ("permissions", str(after.get("permissions", ""))),
        ]
        self._report(
            "Reloaded config, agents, tools, skills, hooks, providers, UI",
            [("current", rows)],
            detail="; ".join(changes) if changes else "no visible changes",
        )
        self._refresh_stats(force=True)

    # -- /update ---------------------------------------------------------

    def _handle_update_command(self) -> None:
        if not self._require_idle("update"):
            return
        self._notice("checking for updates…", topic="update")
        self._spawn(self._do_update())

    async def _do_update(self) -> None:
        try:
            from ctx.code.update import self_update

            ok, message = await asyncio.to_thread(self_update)
        except Exception as exc:  # noqa: BLE001
            self._fail(f"update failed: {exc}", topic="update")
            return
        if not ok:
            self._fail(f"update failed: {message}", topic="update")
            return
        if "already up to date" in message.lower():
            self._ok(message, topic="update")
            return
        self._ok(f"{message} — restart vx to apply the change", topic="update")
