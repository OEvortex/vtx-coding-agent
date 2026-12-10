"""Binary/corrupt Junie files must read as absent, not crash the caller.

Regression: the credential loaders caught ``json.JSONDecodeError`` but not
``UnicodeDecodeError`` from ``read_text(encoding="utf-8")``, so a non-UTF-8
auth file raised ``'utf-8' codec can't decode byte 0x98 ...`` straight
through ``load_junie_credentials`` / ``_cached_license_free`` /
``_read_probe_cache`` — the same failure shape that killed ``/login`` when
DeepAI's binary ``DAS1`` secrets file was read as text.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ctx.ai.oauth import junie


@pytest.fixture
def binary_auth(monkeypatch, tmp_path: Path) -> Path:
    path = tmp_path / "junie_auth.json"
    path.write_bytes(b"DAS1" + bytes([0x98]) + b"\x00\xff" * 16)
    monkeypatch.setattr(junie, "get_junie_auth_path", lambda: path)
    monkeypatch.setattr(junie, "_probe_cache_path", lambda: path)
    monkeypatch.setattr(junie, "_load_native_credentials", lambda: None)
    monkeypatch.delenv("JUNIE_API_KEY", raising=False)
    return path


class TestBinaryJunieFiles:
    def test_load_credentials_degrades_to_none(self, binary_auth):
        assert junie.load_junie_credentials() is None

    def test_cached_license_free_defaults_true(self, binary_auth):
        assert junie._cached_license_free() is True

    def test_read_probe_cache_degrades_to_empty(self, binary_auth):
        assert junie._read_probe_cache() == {}
