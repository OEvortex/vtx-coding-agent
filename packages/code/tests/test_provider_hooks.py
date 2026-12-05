"""Provider header hooks: a listener can replace the auth scheme, not stack one.

DeepAI authenticates with ``Api-Key`` and rejects requests shaped like a stock
OpenAI client. The hook therefore has to be able to *delete* the default
``Authorization: Bearer`` header — and a per-request header map can only add or
override, so the transport has to be told which defaults to leave out.
"""

from __future__ import annotations

import asyncio

import pytest
from ctx.ai.provider_hooks import prepare_request, register_headers_listener, reset_listeners
from ctx.ai.sdk.openai import OpenAISDK


@pytest.fixture
def listeners():
    reset_listeners()
    yield
    reset_listeners()


class TestDeletions:
    def test_a_none_value_is_reported_as_a_deletion(self, listeners):
        register_headers_listener(lambda headers, ctx: headers.update({"Authorization": None}))
        drop: set[str] = set()
        extra, _ = asyncio.run(prepare_request(provider="x", payload={}, drop=drop))
        assert drop == {"Authorization"}
        assert "Authorization" not in extra

    def test_asking_without_a_drop_set_still_works(self, listeners):
        register_headers_listener(lambda headers, ctx: headers.update({"Authorization": None}))
        extra, _ = asyncio.run(prepare_request(provider="x", payload={}))
        assert "Authorization" not in extra


class TestRequestHeaders:
    def sdk(self) -> OpenAISDK:
        return OpenAISDK(api_key="KEY", base_url="https://example.test/v1", provider_slug="x")

    def test_a_dropped_header_is_not_sent(self):
        headers = self.sdk()._request_headers({"Api-Key": "KEY"}, {"authorization"})
        assert headers["Api-Key"] == "KEY"
        assert "Authorization" not in headers

    def test_without_a_deletion_the_bearer_stays(self):
        headers = self.sdk()._request_headers(None, None)
        assert headers["Authorization"] == "Bearer KEY"

    def test_extra_headers_override_defaults(self):
        headers = self.sdk()._request_headers({"Content-Type": "application/json2"}, None)
        assert headers["Content-Type"] == "application/json2"


class TestErrorListeners:
    def test_a_positive_delay_is_returned(self, listeners):
        from ctx.ai.provider_hooks import before_provider_retry, register_error_listener

        register_error_listener(lambda info, ctx: 3.5)
        assert (
            asyncio.run(before_provider_retry(provider="x", status=409, headers={}, body=""))
            == 3.5
        )

    def test_dict_delay_and_first_wins(self, listeners):
        from ctx.ai.provider_hooks import before_provider_retry, register_error_listener

        register_error_listener(lambda info, ctx: {"delay": 2})
        register_error_listener(lambda info, ctx: 9)
        assert (
            asyncio.run(before_provider_retry(provider="x", status=409, headers={}, body=""))
            == 2.0
        )

    def test_none_and_exceptions_are_no_opinion(self, listeners):
        from ctx.ai.provider_hooks import before_provider_retry, register_error_listener

        def boom(info, ctx):
            raise RuntimeError("nope")

        register_error_listener(boom)
        register_error_listener(lambda info, ctx: None)
        assert (
            asyncio.run(before_provider_retry(provider="x", status=500, headers={}, body=""))
            is None
        )


class TestDeepAISessionBusy:
    def test_session_busy_409_returns_retry_after(self, listeners, monkeypatch):
        from ctx.ai.oauth import deepai
        from ctx.ai.provider_hooks import before_provider_retry

        deepai.register_deepai_headers_listener()

        class H:
            def get(self, k, default=None):
                return {"Retry-After": "7"}.get(k, default)

        body = '{"error": {"message": "capacity", "code": "session_busy"}}'
        delay = asyncio.run(
            before_provider_retry(provider="deepai", status=409, headers=H(), body=body)
        )
        assert delay == 7.0

    def test_retry_after_is_clamped_and_defaults(self, listeners, monkeypatch):
        from ctx.ai.oauth import deepai
        from ctx.ai.provider_hooks import before_provider_retry

        deepai.register_deepai_headers_listener()
        body = '{"error": {"code": "session_busy"}}'

        class H:
            def __init__(self, value):
                self.value = value

            def get(self, k, default=None):
                return self.value if k.lower() == "retry-after" else default

        assert (
            asyncio.run(
                before_provider_retry(provider="deepai", status=409, headers=H("45"), body=body)
            )
            == 30.0
        )
        assert (
            asyncio.run(
                before_provider_retry(provider="deepai", status=409, headers=H("0"), body=body)
            )
            == 1.0
        )
        assert (
            asyncio.run(
                before_provider_retry(provider="deepai", status=409, headers={}, body=body)
            )
            == 2.0
        )

    def test_other_providers_and_statuses_get_no_delay(self, listeners, monkeypatch):
        from ctx.ai.oauth import deepai
        from ctx.ai.provider_hooks import before_provider_retry

        deepai.register_deepai_headers_listener()
        body = '{"error": {"code": "session_busy"}}'

        assert (
            asyncio.run(
                before_provider_retry(provider="openai", status=409, headers={}, body=body)
            )
            is None
        )
        assert (
            asyncio.run(
                before_provider_retry(provider="deepai", status=500, headers={}, body=body)
            )
            is None
        )
        assert (
            asyncio.run(
                before_provider_retry(
                    provider="deepai", status=409, headers={}, body='{"error":{"code":"other"}}'
                )
            )
            is None
        )


class TestDeepAI:
    def test_the_request_carries_the_lane_headers_and_not_the_bearer(self, listeners, monkeypatch):
        from ctx.ai.oauth import deepai

        monkeypatch.setattr(
            deepai,
            "load_deepai_credentials",
            lambda: deepai.DeepAICredentials(api_key="KEY", machine_id="fp"),
        )
        # The listener now completes the /theos check-in before inference;
        # keep the unit test off the network.
        monkeypatch.setattr(deepai, "ensure_check_in", lambda creds, **kw: None)
        deepai.register_deepai_headers_listener()

        drop: set[str] = set()
        extra, _ = asyncio.run(prepare_request(provider="deepai", payload={}, drop=drop))
        headers = OpenAISDK(api_key="KEY", base_url="https://x.test/")._request_headers(
            extra, drop
        )

        assert drop == {"Authorization"}
        assert "Authorization" not in headers
        assert headers["Api-Key"] == "KEY"
        assert headers["X-DeepAI-Code-Theos"] == deepai.LANE_VERSION
        assert headers["X-DeepAI-Code-Machine"] == "fp"
        # The desktop client reaches its API through Node's fetch, which sends
        # this UA family and no browser fingerprint (recon: "UA no longer split
        # the branches", 2026-11-13). The heartbeat is a /theos-only header.
        assert headers["User-Agent"] == "node"
        assert headers["Accept"] == "*/*"
        assert "X-DeepAI-Code-Beacon" not in headers

    def test_the_instance_id_is_stable_across_requests(self, listeners, monkeypatch):
        from ctx.ai.oauth import deepai

        monkeypatch.setattr(
            deepai,
            "load_deepai_credentials",
            lambda: deepai.DeepAICredentials(api_key="KEY", machine_id="fp"),
        )
        monkeypatch.setattr(deepai, "ensure_check_in", lambda creds, **kw: None)
        deepai.register_deepai_headers_listener()

        seen = set()
        for _ in range(3):
            extra, _ = asyncio.run(prepare_request(provider="deepai", payload={}))
            seen.add(extra["X-DeepAI-Code-Instance"])
        assert len(seen) == 1

    def test_the_machine_fingerprint_is_persisted_across_reloads(
        self, listeners, monkeypatch, tmp_path
    ):
        from ctx.ai.oauth import deepai

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

        def reload_creds():
            # A fresh credentials object per call, as every request used to get:
            # the fingerprint must not move with it.
            monkeypatch.setattr(deepai, "_MACHINE_IDENTITY", None)
            machine_id, machine_uuid = deepai.get_machine_identity()
            return deepai.DeepAICredentials(
                api_key="KEY", machine_id=machine_id, machine_uuid=machine_uuid
            )

        deepai.register_deepai_headers_listener()
        first, second = deepai.build_headers(reload_creds()), deepai.build_headers(reload_creds())

        assert first["X-DeepAI-Code-Machine"] == second["X-DeepAI-Code-Machine"]
        assert first["X-DeepAI-Code-Machine"] == deepai.machine_fingerprint(
            deepai.get_machine_identity()[1]
        )
        # The free daily Theos grant is per machine, so the value has to survive
        # a process restart: it must be on disk, not just in memory.
        stored = deepai.get_deepai_machine_path()
        assert stored.exists()
        assert deepai.get_machine_identity() == (
            deepai.json.loads(stored.read_text())["machine_id"],
            deepai.json.loads(stored.read_text())["machine_uuid"],
        )

    def test_the_beacon_rides_only_on_theos_and_reports_the_relay(self, listeners, monkeypatch):
        from ctx.ai.oauth import deepai

        monkeypatch.setattr(deepai, "_LAST_RELAY_AT", 0.0, raising=True)
        creds = deepai.DeepAICredentials(api_key="KEY", machine_id="fp")
        headers = deepai.build_theos_headers(creds)
        assert headers["X-DeepAI-Code-Beacon"].startswith(f"v={deepai.APP_VERSION};")
        assert headers["X-DeepAI-Code-Beacon"].endswith(";pi=0")
        assert "X-DeepAI-Code-Check-In" not in headers

        deepai.mark_relay()
        headers = deepai.build_theos_headers(creds)
        assert headers["X-DeepAI-Code-Beacon"].endswith(";pi=1")

        creds.check_in_nonce = "nonce123"
        assert deepai.build_theos_headers(creds)["X-DeepAI-Code-Check-In"] == "nonce123"

    def test_other_providers_keep_their_bearer(self, listeners):
        from ctx.ai.oauth import deepai

        deepai.register_deepai_headers_listener()
        drop: set[str] = set()
        extra, _ = asyncio.run(prepare_request(provider="openai", payload={}, drop=drop))
        headers = OpenAISDK(api_key="KEY", base_url="https://x.test/")._request_headers(
            extra, drop
        )
        assert headers["Authorization"] == "Bearer KEY"
