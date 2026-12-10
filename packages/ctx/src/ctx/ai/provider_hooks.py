"""Provider request interception — ``before_provider_headers`` /
``before_provider_request`` hooks, available to every transport.

SDK wrappers call :func:`prepare_request` right before sending an LLM
request. Listeners registered here can:

- **headers**: mutate the ``headers`` dict in place. Set a key to a string
  to add or override it, or to ``None`` to delete it.
- **payload**: mutate the wire payload in place, or return
  ``{"payload": {...}}`` to replace it for subsequent listeners and the
  actual request. Payload listeners run before header listeners, whose
  ``context`` carries the final body as ``context["payload"]``.

Retries reuse the prepared values: listeners are *not* re-fired on
transient-error retries.

The composition bridge (:func:`install_provider_bridge`) registers itself
here when a composition boots, so these hook points are reachable from plugin
rows via ``ctx.on("before_provider_headers", ...)`` /
``ctx.on("before_provider_request", ...)`` with full context support.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger("ai.provider_hooks")

HeadersListener = Callable[..., Any]
RequestListener = Callable[..., Any]
ErrorListener = Callable[..., Any]

_headers_listeners: list[HeadersListener] = []
_request_listeners: list[RequestListener] = []
_error_listeners: list[ErrorListener] = []


def register_headers_listener(fn: HeadersListener) -> HeadersListener:
    """Register a listener receiving ``(headers, context)``; mutating in place."""
    _headers_listeners.append(fn)
    return fn


def register_request_listener(fn: RequestListener) -> RequestListener:
    """Register a listener receiving ``(payload, context) -> {"payload": ...} | None``."""
    _request_listeners.append(fn)
    return fn


def register_error_listener(fn: ErrorListener) -> ErrorListener:
    """Register a listener for failed provider requests.

    Called as ``fn(info, context)`` right after a non-2xx provider response,
    before the transport raises. ``info`` carries ``provider``, ``status``,
    ``headers`` and ``body``. Return a positive number of seconds to ask the
    transport to wait and retry (first positive delay wins), ``{"delay": n}``,
    or ``None`` for no opinion. Listener exceptions are logged and ignored.
    """
    _error_listeners.append(fn)
    return fn


def reset_listeners() -> None:
    """Remove all listeners (test isolation helper)."""
    _headers_listeners.clear()
    _request_listeners.clear()
    _error_listeners.clear()


_bridge_bus: Any = None


class ProviderRetryableError(RuntimeError):
    """A provider error a ``before_provider_retry`` hook asked to retry.

    Carries the delay (seconds) the hook returned; the transport sleeps it
    and re-sends the request. Raised by SDK transports, never by hooks.
    """

    def __init__(self, message: str, delay: float) -> None:
        super().__init__(message)
        self.delay = delay


def install_provider_bridge(bus: Any) -> None:
    """Expose these hook points to the composition's event bus.

    Wires this registry to ``bus`` so ``before_provider_headers`` and
    ``before_provider_request`` handlers run with full context support right
    before an LLM request is sent. Idempotent: only the first bus in a process is
    bridged, matching the one active runtime.

    Called by :func:`ctx.plugins.bootstrap.boot` once the composition is
    mounted, so a plugin row that subscribes to ``before_provider_headers`` or
    ``before_provider_request`` reaches the transport.
    """
    global _bridge_bus
    if _bridge_bus is not None:
        return
    _bridge_bus = bus

    from ctx.plugins.event_contract import BEFORE_PROVIDER_HEADERS, BEFORE_PROVIDER_REQUEST

    async def on_headers(headers: dict[str, str | None], context: dict[str, Any]) -> None:
        await bus.emit(
            BEFORE_PROVIDER_HEADERS,
            provider=context.get("provider", ""),
            model=context.get("model", ""),
            headers=headers,
        )

    async def on_request(payload: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        merged = await bus.emit(
            BEFORE_PROVIDER_REQUEST,
            provider=context.get("provider", ""),
            model=context.get("model", ""),
            payload=payload,
        )
        # Handlers either mutate ``payload["payload"]`` in place — already
        # visible, since the same object is passed — or return
        # ``{"payload": {...}}``, which the bus writes back for chaining.
        result = merged.get("payload")
        return {"payload": result if isinstance(result, dict) else payload}

    register_headers_listener(on_headers)
    register_request_listener(on_request)


async def _run(fn: Callable[..., Any], *args: Any) -> Any:
    result = fn(*args)
    if inspect.isawaitable(result):
        result = await result
    return result


async def prepare_request(
    *, provider: str, payload: dict[str, Any], drop: set[str] | None = None
) -> tuple[dict[str, str], dict[str, Any]]:
    """Run header and payload listeners for an outgoing LLM request.

    Returns ``(extra_headers, final_payload)``. ``extra_headers`` merges over
    the transport's default headers at send time. A listener deletes a default
    header by setting it to ``None``; those names are collected into ``drop``
    (when the caller passes a set), because a per-request header map can add or
    override but never remove — the transport has to build the request without
    them. Filtering them out of ``extra_headers`` alone left the default in
    place, which is how DeepAI requests ended up carrying both ``Api-Key`` and
    an ``Authorization: Bearer`` it never wanted.
    Listener exceptions are logged and never fail the request.
    """
    context = {"provider": provider, "model": str(payload.get("model", "") or "")}

    # Payload listeners run first so header listeners see the exact body that
    # will be sent (a signed body tag has to be computed over it).
    working = payload
    for fn in list(_request_listeners):
        try:
            result = await _run(fn, working, dict(context))
        except Exception:
            log.exception("before_provider_request listener %r failed", fn)
            continue
        if isinstance(result, dict) and isinstance(result.get("payload"), dict):
            working = result["payload"]

    headers: dict[str, str | None] = {}
    header_context = {**context, "payload": working}
    for fn in list(_headers_listeners):
        try:
            await _run(fn, headers, dict(header_context))
        except Exception:
            log.exception("before_provider_headers listener %r failed", fn)
    if drop is not None:
        drop.update(k for k, v in headers.items() if v is None)
    extra_headers = {k: v for k, v in headers.items() if v is not None}

    return extra_headers, working


def _coerce_retry_delay(result: Any) -> float | None:
    """Normalize an error-listener result into a delay in seconds."""
    if isinstance(result, bool):
        return None
    if isinstance(result, (int, float)) and result > 0:
        return float(result)
    if isinstance(result, dict):
        delay = result.get("delay")
        if isinstance(delay, (int, float)) and not isinstance(delay, bool) and delay > 0:
            return float(delay)
    return None


async def before_provider_retry(
    *, provider: str, status: int, headers: Any, body: str
) -> float | None:
    """Ask error listeners whether a failed provider request should be retried.

    Returns the delay in seconds (first listener to give a positive delay
    wins) or ``None`` when nobody wants a retry-aware wait. This is the
    response-side counterpart of :func:`prepare_request`: transports call it
    on non-2xx responses and sleep the returned delay before re-sending.
    """
    info = {"provider": provider, "status": status, "headers": headers, "body": body}
    for fn in list(_error_listeners):
        try:
            result = await _run(fn, dict(info), {"provider": provider})
        except Exception:
            log.exception("before_provider_retry listener %r failed", fn)
            continue
        delay = _coerce_retry_delay(result)
        if delay is not None:
            return delay
    return None
