"""Providers that reject ``oneOf`` in tool schemas get a flattened retry.

Regression guard: pydantic discriminated unions emit ``oneOf`` +
``discriminator``; OpenAI strict mode and grammar-compiled gateways
(ModelRun-backed routes via Cline/Kilo/OpenRouter) 400 on it, and some
strict validators additionally demand a sibling ``type`` next to
``anyOf``. The transports' downgrade path now rewrites ``oneOf`` ->
``anyOf`` (adding the shared sibling ``type``, dropping ``discriminator``)
and retries once, instead of failing the turn.
"""

from __future__ import annotations

import copy

from ctx.ai.sdk.anthropic import _downgrade_body as anthropic_downgrade
from ctx.ai.sdk.openai import _downgrade_body as openai_downgrade


def _body_with_oneof() -> dict:
    return {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "apply_patch",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "ops": {
                                "type": "array",
                                "items": {
                                    "discriminator": {"propertyName": "op"},
                                    "oneOf": [
                                        {
                                            "type": "object",
                                            "properties": {"op": {"const": "replace"}},
                                        },
                                        {
                                            "type": "object",
                                            "properties": {"op": {"const": "create"}},
                                        },
                                    ],
                                },
                            }
                        },
                    },
                },
            }
        ],
    }


def _items(body: dict) -> dict:
    return body["tools"][0]["function"]["parameters"]["properties"]["ops"]["items"]


class TestOpenAIDowngradeFlatten:
    def test_oneof_rejection_retries_flattened(self):
        body = _body_with_oneof()
        tried: set[str] = set()

        out = openai_downgrade(
            body, "400 tools.0.function.parameters: unsupported schema keyword: oneOf", tried
        )

        assert out is not None
        items = _items(out)
        assert "oneOf" not in items
        assert "discriminator" not in items
        assert items["type"] == "object"  # sibling type added for strict validators
        assert [v["properties"]["op"]["const"] for v in items["anyOf"]] == ["replace", "create"]
        assert tried == {"tools"}
        # Original body untouched (deepcopy before rewrite).
        assert "oneOf" in _items(body)

    def test_flatten_only_once(self):
        tried = {"tools"}
        assert (
            openai_downgrade(_body_with_oneof(), "400 unsupported schema keyword: oneOf", tried)
            is None
        )

    def test_unrelated_param_error_does_not_flatten(self):
        body = _body_with_oneof()
        body["temperature"] = 0.5

        out = openai_downgrade(body, "400 temperature is not supported", set())

        assert out is not None
        assert "temperature" not in out
        assert "oneOf" in _items(out)  # schema untouched on unrelated errors


class TestAnthropicDowngradeFlatten:
    def test_oneof_rejection_retries_flattened(self):
        body = {
            "model": "m",
            "tools": [
                {
                    "name": "apply_patch",
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "ops": {"items": {"oneOf": [{"type": "object"}, {"type": "object"}]}}
                        },
                    },
                }
            ],
        }
        original = copy.deepcopy(body)

        out = anthropic_downgrade(
            body, "400 tools.0.custom.input_schema: unsupported schema keyword: oneOf", set()
        )

        assert out is not None
        items = out["tools"][0]["input_schema"]["properties"]["ops"]["items"]
        assert "oneOf" not in items
        assert items["anyOf"] == [{"type": "object"}, {"type": "object"}]
        assert items["type"] == "object"
        assert body == original
