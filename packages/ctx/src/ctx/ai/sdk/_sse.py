"""Incremental SSE decoder shared by the raw-HTTP OpenAI SDKs.

The wire format is line-based UTF-8, and the interesting failure is not a
malformed line but a stream that *stops*: a proxy resets the connection, a
gateway closes at a byte budget, and what arrives is a 200 with half an answer
in it. Nothing raises, because a body that ends is a body that ended.

So the decoder keeps a small record of what it saw (:class:`SSEState`), and the
callers use it to tell a finished stream from a cut one. That distinction is
the difference between "the model finished" and "the model was interrupted",
and only the caller knows which one it just displayed.
"""

from __future__ import annotations

import codecs
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import aiohttp


@dataclass
class SSEState:
    """What the decoder saw, so a caller can tell a finished stream from a cut one."""

    #: Payloads delivered (malformed ones are counted separately and not delivered).
    events: int = 0
    #: ``data: [DONE]`` arrived: the provider said the response was complete.
    done: bool = False
    #: ``data:`` lines that were not valid JSON — a proxy rewriting the body, or a
    #: frame mangled in flight.
    malformed: int = 0
    #: The body ended in the middle of a line. The line is still dispatched (the
    #: SSE spec says a stream may end without a final blank line), but a body cut
    #: this way is a strong hint the connection died rather than the stream ended.
    incomplete_tail: bool = False


async def iter_sse_json(
    response: aiohttp.ClientResponse, state: SSEState | None = None
) -> AsyncIterator[dict[str, Any]]:
    """Yield the JSON payload of each ``data:`` line in an SSE response.

    Decoding is incremental so a chunk boundary may split a multi-byte character
    or a line. Blank lines are skipped, ``[DONE]`` is recorded in ``state`` rather
    than yielded, and a malformed payload is counted instead of raising: one bad
    frame should not discard the rest of a working stream.
    """
    state = state if state is not None else SSEState()
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    buffer = ""

    def payload(line: str) -> dict[str, Any] | None:
        line = line.rstrip("\r")
        if not line.startswith("data:"):
            return None
        data = line[5:].strip()
        if not data:
            return None
        if data == "[DONE]":
            state.done = True
            return None
        try:
            value = json.loads(data)
        except json.JSONDecodeError:
            state.malformed += 1
            return None
        return value if isinstance(value, dict) else None

    async for raw in response.content.iter_any():
        buffer += decoder.decode(raw)
        while "\n" in buffer:
            line, buffer = buffer.split("\n", 1)
            value = payload(line)
            if value is not None:
                state.events += 1
                yield value
    # The body ended. A trailing ``data:`` line with no newline is still a
    # dispatchable event, and it is where providers put the last chunk — the one
    # carrying ``finish_reason``. Dropping it silently was costing both the text
    # and the end marker of any stream whose final newline was lost in transit.
    buffer += decoder.decode(b"", final=True)
    if buffer.strip():
        state.incomplete_tail = True
        value = payload(buffer)
        if value is not None:
            state.events += 1
            yield value
