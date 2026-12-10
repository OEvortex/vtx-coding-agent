"""Open URLs without letting the browser launcher scribble on the TUI.

Detaching a launcher's stdout/stderr is not enough: xdg-open and similar
helpers may exit as soon as the browser accepts the URL, leaving the browser
process attached to the TUI's controlling terminal. Its later diagnostics can
then overwrite the frame. Run the launcher in a new session with all standard
streams detached, so the browser cannot write into the terminal either.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import subprocess
import sys
import webbrowser


def _browser_candidates() -> list[list[str]]:
    """Argv templates for opening a URL, honoring ``$BROWSER`` like ``webbrowser``."""
    env = os.environ.get("BROWSER", "").strip()
    if env:
        candidates = []
        for entry in env.split(os.pathsep):
            entry = entry.strip()
            if not entry:
                continue
            try:
                argv = shlex.split(entry)
            except ValueError:
                continue
            if any("%s" in part for part in argv):
                argv = [part.replace("%s", "{url}") for part in argv]
                candidates.append(argv)
            else:
                candidates.append([*argv, "{url}"])
        if candidates:
            return candidates
    if sys.platform == "darwin":
        return [["open", "{url}"]]
    if sys.platform == "win32":
        return []  # handled by os.startfile in open_url_detached
    return [["xdg-open", "{url}"]]


def open_url_detached(url: str) -> None:
    """Open ``url`` in the user's browser with stdio detached from ours."""
    if sys.platform == "win32":
        with contextlib.suppress(OSError):
            os.startfile(url)  # ShellExecute: no console child inheriting our fds
            return
    for template in _browser_candidates():
        argv = [part.format(url=url) for part in template]
        try:
            subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
            return
        except OSError:
            continue
    with contextlib.suppress(Exception):
        webbrowser.open(url)
