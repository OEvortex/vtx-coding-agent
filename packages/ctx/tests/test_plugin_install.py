from importlib import metadata
from types import SimpleNamespace

import pytest
from ctx.plugins.install import verify_installed


@pytest.mark.parametrize("requirement", ["ctx-agent>=0.1.0", "ctx-code>=0.1.0"])
def test_verify_installed_recognizes_runtime_requirement(monkeypatch, requirement: str) -> None:
    distribution = SimpleNamespace(version="0.1.0", requires=[requirement])
    monkeypatch.setattr(metadata, "distribution", lambda _package: distribution)

    plan = verify_installed("sample-plugin")

    assert plan.required_range == requirement
    assert plan.compatible
