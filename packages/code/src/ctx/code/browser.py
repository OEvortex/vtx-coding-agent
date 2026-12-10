"""Open URLs without letting the browser launcher scribble on the TUI.

``webbrowser.open`` spawns things like ``xdg-open``/Chromium with our
stdout/stderr inherited. Inside the fullscreen TUI those children write
straight to the terminal fd — Chromium's zygote process, for one, logs
``ERROR: … write: Broken pipe`` there on exit — painting garbage over the
frame. Detach the child's stdio instead; the user asked for a browser
window, not for its diagnostics in our transcript.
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
            )
            return
        except OSError:
            continue
    with contextlib.suppress(Exception):
        webbrowser.open(url)
