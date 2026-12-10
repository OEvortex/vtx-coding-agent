"""/login must survive one provider's broken credential check.

Regression: ``_oauth_providers()`` called every ``is_*_logged_in()`` bare,
so a single loader raising (e.g. ``UnicodeDecodeError`` on DeepAI's binary
``DAS1`` secrets file in the installed 2.0.2 build) killed ``/login``
before the picker ever opened: ``/login failed: 'utf-8' codec can't
decode byte 0x98 in position 4``.
"""

from __future__ import annotations

from ctx.code.commands import auth


def _boom() -> bool:
    raise UnicodeDecodeError("utf-8", b"DAS1\x98", 4, 5, "invalid start byte")


class TestLoginResilience:
    def test_oauth_providers_survives_raising_check(self, monkeypatch):
        monkeypatch.setattr(auth, "is_deepai_logged_in", _boom)
        monkeypatch.setattr(auth, "is_codex_logged_in", lambda: True)

        providers = dict()
        for oauth_id, _label, saved in auth._oauth_providers():
            providers[oauth_id] = saved

        assert providers["deepai"] is False  # broken check reads as signed out
        assert providers["codex"] is True  # other providers unaffected
        assert set(providers) == {"github-copilot", "codex", "cline", "devin", "junie", "deepai"}

    def test_status_label_survives_raising_status(self, monkeypatch):
        def boom(provider: str):
            raise UnicodeDecodeError("utf-8", b"\x98", 0, 1, "invalid start byte")

        monkeypatch.setattr(auth, "get_provider_status", boom)
        assert auth._status_label("deepai") == ""
