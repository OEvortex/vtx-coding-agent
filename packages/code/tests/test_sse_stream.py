"""The SSE layer: finished streams stay quiet, cut streams must not.

An interrupted response used to be indistinguishable from a completed one: the
last delta was displayed, the body ended, and the turn closed mid-sentence with
no error. These tests pin the difference, because the whole point of the
detection is that silence is the bug.
"""

import asyncio
from typing import Any, cast

import pytest
from ctx.ai.sdk._sse import SSEState, iter_sse_json
from ctx.ai.sdk.openai import _openai_stream_chunks


class FakeContent:
    def __init__(self, pieces: list[bytes]) -> None:
        self._pieces = pieces

    async def iter_any(self):
        for piece in self._pieces:
            yield piece


class FakeResponse:
    """The little of ``aiohttp.ClientResponse`` the decoder touches."""

    def __init__(self, pieces: list[bytes]) -> None:
        self.content = FakeContent(pieces)


async def chunks(pieces: list[bytes], state: SSEState | None = None) -> list[dict]:
    state = state if state is not None else SSEState()
    stream = iter_sse_json(cast(Any, FakeResponse(pieces)), state)
    return [chunk async for chunk in _openai_stream_chunks(stream, state=state)]


TEXT = b'data: {"choices":[{"delta":{"content":"half an answer"}}]}\n\n'
FINISH = b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
DONE = b"data: [DONE]\n\n"


class TestFinishedStreams:
    def test_a_complete_stream_yields_its_text_and_finish_reason(self):
        out = asyncio.run(chunks([TEXT, FINISH, DONE]))
        assert [c["type"] for c in out] == ["text", "finish_reason"]
        assert out[0]["content"] == "half an answer"

    def test_finish_reason_without_done_is_still_complete(self):
        # Some gateways close straight after the finish frame and never send
        # the sentinel; that is a finished stream, not a cut one.
        out = asyncio.run(chunks([TEXT, FINISH]))
        assert [c["type"] for c in out] == ["text", "finish_reason"]

    def test_an_empty_body_is_left_to_the_turn_runner(self):
        # Nothing arrived, so there is nothing to have been cut short. The
        # harness already retries empty turns with its own hint.
        assert asyncio.run(chunks([b""])) == []

    def test_the_sentinel_is_recorded_not_yielded(self):
        state = SSEState()
        asyncio.run(chunks([TEXT, FINISH, DONE], state))
        assert state.done is True
        assert state.incomplete_tail is False


class TestCutStreams:
    def test_a_stream_that_stops_after_text_raises(self):
        with pytest.raises(RuntimeError, match="cut off mid-stream"):
            asyncio.run(chunks([TEXT]))

    def test_a_body_cut_inside_a_line_raises_even_before_any_text(self):
        with pytest.raises(RuntimeError, match="cut off mid-stream"):
            asyncio.run(chunks([b'data: {"choices":[{"delta":{"cont']))

    def test_a_mid_stream_error_frame_is_raised_with_its_code(self):
        error = b'data: {"error":{"message":"theos_exhausted","code":403}}\n\n'
        with pytest.raises(RuntimeError, match="403: theos_exhausted"):
            asyncio.run(chunks([TEXT, error, DONE]))


class TestDecoder:
    def test_the_last_unterminated_line_is_still_dispatched(self):
        # The final frame carries finish_reason, and losing its newline in
        # transit used to cost both the text and the end marker.
        body = [
            b'data: {"choices":[{"delta":{"content":"one"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"two"},"finish_reason":"stop"}]}',
        ]
        out = asyncio.run(chunks(body))
        assert [c["type"] for c in out] == ["text", "text", "finish_reason"]
        assert "".join(c["content"] for c in out if c["type"] == "text") == "onetwo"

    def test_a_multibyte_character_split_across_chunks_still_decodes(self):
        payload = 'data: {"choices":[{"delta":{"content":"café ☕"}}]}\n\n'.encode()
        body = [payload[:20], payload[20:34], payload[34:], FINISH]
        out = asyncio.run(chunks(body))
        assert out[0]["content"] == "café ☕"

    def test_malformed_frames_are_counted_and_skipped(self):
        state = SSEState()
        body = [b"data: {not json}\n\n", TEXT, FINISH]
        out = asyncio.run(chunks(body, state))
        assert state.malformed == 1
        assert out[0]["content"] == "half an answer"
