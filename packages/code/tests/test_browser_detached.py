"""Browser launches must not inherit the TUI's stdout/stderr.

Regression: ``webbrowser.open`` spawns xdg-open/Chromium with our fds
inherited; Chromium's zygote wrote ``ERROR: … write: Broken pipe`` straight
onto the fullscreen frame, painting garbage over the footer. The launcher
now detaches stdio (and its own session) so its diagnostics never reach
the terminal.
"""

from __future__ import annotations

import subprocess
import sys

import pytest
from ctx.code import browser


@pytest.fixture
def popen_calls(monkeypatch):
    calls = []

    def fake_popen(argv, **kwargs):
        calls.append((argv, kwargs))
        return object()

    monkeypatch.setattr(browser.subprocess, "Popen", fake_popen)
    monkeypatch.delenv("BROWSER", raising=False)
    return calls


class TestOpenUrlDetached:
    def test_linux_uses_xdg_open_detached(self, monkeypatch, popen_calls):
        monkeypatch.setattr(sys, "platform", "linux")

        browser.open_url_detached("https://example.com/?a=1&b=2")

        [(argv, kwargs)] = popen_calls
        assert argv == ["xdg-open", "https://example.com/?a=1&b=2"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        assert kwargs["close_fds"] is True

    def test_macos_uses_open(self, monkeypatch, popen_calls):
        monkeypatch.setattr(sys, "platform", "darwin")

        browser.open_url_detached("https://example.com")

        [(argv, _kwargs)] = popen_calls
        assert argv == ["open", "https://example.com"]

    def test_browser_env_with_placeholder(self, monkeypatch, popen_calls):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setenv("BROWSER", "chromium --new-window %s")

        browser.open_url_detached("https://example.com")

        [(argv, _kwargs)] = popen_calls
        assert argv == ["chromium", "--new-window", "https://example.com"]

    def test_browser_env_without_placeholder_appends_url(self, monkeypatch, popen_calls):
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setenv("BROWSER", "firefox")

        browser.open_url_detached("https://example.com")

        [(argv, _kwargs)] = popen_calls
        assert argv == ["firefox", "https://example.com"]

    def test_browser_is_detached_from_terminal_session(self, monkeypatch, popen_calls):
        monkeypatch.setattr(sys, "platform", "linux")

        browser.open_url_detached("https://example.com")

        [(argv, kwargs)] = popen_calls
        assert argv[0] == "xdg-open"
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.DEVNULL
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["start_new_session"] is True
        assert kwargs["close_fds"] is True

    def test_popen_failure_falls_back_to_webbrowser(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        opened = []

        def boom(*args, **kwargs):
            raise OSError("xdg-open missing")

        monkeypatch.setattr(browser.subprocess, "Popen", boom)
        monkeypatch.setattr(browser.webbrowser, "open", lambda url: opened.append(url))

        browser.open_url_detached("https://example.com")

        assert opened == ["https://example.com"]
