"""Patches for vx's own TUI: every drawing point a plugin may rewrite.

Two ways in, one registry:

* a **seam** is a named callable declared in this package with
  :func:`seam` — ``footer.hint_row``, ``sidebar.rows``, ``blocks.tool_row``. The
  declaration costs one dict lookup per call, and nothing at all until someone
  patches it.
* a **target** is any other attribute, addressed ``module:attr`` —
  ``ctx.code.tui.blocks:Welcome.rows`` or ``ctx.code.tui.footer:CONTEXT_CELLS``.
  Callables are wrapped; anything else is replaced with a value.

Three operations work on both, here or through the ``ctx.tui`` service the
``tui-ext`` row publishes:

``wrap``     called with the next callable, returns its replacement
``replace``  takes the original's place
``observe``  sees each result; the result is passed on unchanged

Ops apply in registration order and every op returns a disposer, so a plugin
that unloads gives the TUI back exactly what it found. A patched frame repaints
because the change bumps :data:`generation` and the invalidator the app
installed is called; a seam that raises falls back to the unpatched callable
rather than taking the terminal down with it.
"""

from __future__ import annotations

import functools
import importlib
import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("ctx.code.tui.ext")

#: Bumped by every accepted op; the app compares it to decide a repaint is due.
generation: int = 0

_INVALIDATOR: Callable[[], None] | None = None


def set_invalidator(fn: Callable[[], None] | None) -> None:
    """Install the call the TUI runs after a patch changes what it draws."""
    global _INVALIDATOR
    _INVALIDATOR = fn


def _invalidated() -> None:
    global generation
    generation += 1
    if _INVALIDATOR is not None:
        try:
            _INVALIDATOR()
        except Exception:  # noqa: BLE001
            log.debug("tui invalidator raised", exc_info=True)


# -- seams ----------------------------------------------------------------


class _Op:
    __slots__ = ("fn", "kind")

    def __init__(self, kind: str, fn: Callable[..., Any]) -> None:
        self.kind = kind
        self.fn = fn


_SLOTS: dict[str, Callable[..., Any]] = {}
_OPS: dict[str, list[_Op]] = {}
_IMPL: dict[str, Callable[..., Any]] = {}
_IMPL_GENERATION = -1


def seam(slot: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Declare ``fn`` as the base implementation of ``slot``.

    The returned callable is a thin forwarder, so a patch registered after the
    TUI has already drawn still reaches the next call. Decorate functions and
    methods alike: ``@seam("sidebar.rows")`` on ``Sidebar.rows`` names the seam
    once for every sidebar instance.
    """

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        _SLOTS[slot] = fn
        _IMPL.pop(slot, None)

        @functools.wraps(fn)
        def forward(*args: Any, **kwargs: Any) -> Any:
            impl = _impl(slot, fallback=fn)
            if impl is fn:
                return fn(*args, **kwargs)
            try:
                return impl(*args, **kwargs)
            except Exception:  # noqa: BLE001
                # A plugin's mistake costs its own patch, not the frame.
                log.warning("tui seam %r failed; drawing unpatched", slot, exc_info=True)
                return fn(*args, **kwargs)

        forward.__tui_slot__ = slot  # ty: ignore[missing-attribute]
        return forward

    return decorator


def _impl(slot: str, *, fallback: Callable[..., Any] | None = None) -> Callable[..., Any]:
    global _IMPL_GENERATION
    if generation == _IMPL_GENERATION:
        cached = _IMPL.get(slot)
        if cached is not None:
            return cached
    base = _SLOTS.get(slot, fallback)
    if base is None:
        raise KeyError(f"no tui seam named {slot!r}; known: {', '.join(sorted(_SLOTS))}")
    current = base
    for op in _OPS.get(slot, ()):
        # A patch is third-party code: one that cannot even be built is skipped
        # here, where the cost is a log line, not a frame that never draws.
        try:
            if op.kind == "wrap":
                nxt = op.fn(current)
                if not callable(nxt):
                    raise TypeError("a wrap op must return a callable")
                current = nxt
            elif op.kind == "replace":
                if not callable(op.fn):
                    raise TypeError("a replace op must be callable")
                current = op.fn
            elif op.kind == "observe":
                current = _observing(current, op.fn)
        except Exception:  # noqa: BLE001
            log.warning("tui patch on %r could not be built; skipped", slot, exc_info=True)
    _IMPL[slot] = current
    _IMPL_GENERATION = generation
    return current


def _observing(inner: Callable[..., Any], fn: Callable[[Any], Any]) -> Callable[..., Any]:
    @functools.wraps(inner)
    def observed(*args: Any, **kwargs: Any) -> Any:
        result = inner(*args, **kwargs)
        try:
            fn(result)
        except Exception:  # noqa: BLE001
            log.warning("tui observer raised", exc_info=True)
        return result

    return observed


def _ensure_slot(slot: str) -> bool:
    """Import the module that declares ``slot``, so a patch may arrive first.

    A plugin mounts before the frame is drawn, so ``footer.hint_row`` is often
    patched before ``footer`` has ever been imported. The slot's own prefix names
    the module, so the catalogue fills in on demand instead of the patch being
    refused for being early.
    """
    if slot in _SLOTS:
        return True
    prefix = slot.partition(".")[0]
    if not prefix:
        return False
    try:
        importlib.import_module(f"ctx.code.tui.{prefix}")
    except Exception:  # noqa: BLE001
        log.debug("tui module for seam %r did not import", slot, exc_info=True)
        return False
    return slot in _SLOTS


def _add(slot: str, kind: str, fn: Callable[..., Any]) -> Callable[[], None]:
    if not _ensure_slot(slot):
        raise KeyError(f"no tui seam named {slot!r}; known: {', '.join(sorted(_SLOTS))}")
    return _register(_OPS, slot, kind, fn)


def _register(
    table: dict[str, list[_Op]], slot: str, kind: str, fn: Callable[..., Any]
) -> Callable[[], None]:
    op = _Op(kind, fn)
    lst = table.setdefault(slot, [])
    lst.append(op)
    _invalidated()

    def dispose() -> None:
        try:
            lst.remove(op)
        except ValueError:
            return
        if not lst:
            table.pop(slot, None)
        _invalidated()

    return dispose


def wrap(slot: str, fn: Callable[[Callable[..., Any]], Callable[..., Any]]) -> Callable[[], None]:
    """Patch ``slot`` with ``fn(next_callable) -> callable``."""
    return _add(slot, "wrap", fn)


def replace(slot: str, fn: Callable[..., Any]) -> Callable[[], None]:
    """Put ``fn`` in place of ``slot`` entirely."""
    return _add(slot, "replace", fn)


def observe(slot: str, fn: Callable[[Any], Any]) -> Callable[[], None]:
    """Watch ``slot``'s results; the value itself is passed through."""
    return _add(slot, "observe", fn)


def slots() -> tuple[str, ...]:
    """Every declared seam, sorted — the catalogue a plugin reads first."""
    return tuple(sorted(_SLOTS))


def patches(slot: str | None = None) -> tuple[str, ...]:
    """Registered ops as ``kind:slot`` labels, or those of one ``slot``."""
    out: list[str] = []
    if slot is not None:
        out.extend(f"{op.kind}:{slot}" for op in _OPS.get(slot, ()))
    for entry in _ATTRS:
        if slot is None or entry.target == slot:
            out.append(f"{entry.kind}:{entry.target}")
    return tuple(out)


# -- block rows -----------------------------------------------------------


class _BlockOp:
    __slots__ = ("fn",)

    def __init__(self, fn: Callable[[Any, int, list[str]], Any]) -> None:
        self.fn = fn


_BLOCK_OPS: list[_BlockOp] = []
#: Block id -> the generation its ``rows`` wrapper was built at.
_BOUND_GEN: dict[int, int] = {}


def wrap_block_rows(fn: Callable[[Any, int, list[str]], Any]) -> Callable[[], None]:
    """Transform every transcript block's rows.

    ``fn(block, width, rows)`` returns replacement rows (or ``None`` to leave
    them alone). One op covers every block type, including the ones a plugin
    package adds later.
    """
    op = _BlockOp(fn)
    _BLOCK_OPS.append(op)
    _invalidated()

    def dispose() -> None:
        try:
            _BLOCK_OPS.remove(op)
        except ValueError:
            return
        _invalidated()

    return dispose


def bind_block(block: Any) -> None:
    """Route ``block.rows`` through the registered transforms. No-op without them."""
    if not _BLOCK_OPS:
        return
    if _BOUND_GEN.get(id(block)) == generation:
        return
    # The class method is the base every time, so a patch on a block class and
    # a per-block transform compose instead of shadowing each other.
    original = getattr(type(block), "rows", None)
    if original is None:
        return

    def rows(width: int, _original: Callable[..., Any] = original, _block: Any = block) -> Any:
        out = _original(_block, width)
        for op in list(_BLOCK_OPS):
            try:
                changed = op.fn(_block, width, out)
            except Exception:  # noqa: BLE001
                log.warning("tui block transform failed", exc_info=True)
                continue
            if changed is not None:
                out = changed
        return out

    # ``object.__setattr__`` keeps the block's revision where it was: the rows
    # did not change, only how they are produced.
    object.__setattr__(block, "rows", rows)
    _BOUND_GEN[id(block)] = generation


# -- frame contributions ---------------------------------------------------


@dataclass(frozen=True)
class Frame:
    """What the frame is drawing right now, as a plugin needs to know it.

    A contribution is asked per paint, so this is the only channel through which
    a plugin learns which model is in use, how much room the frame has, and what
    the person last said. It carries facts, never the frame itself: a plugin that
    wants to change a row patches a seam, not this object.
    """

    cols: int = 80
    height: int = 24
    provider: str = ""
    model: str = ""
    prompt: str | None = None


#: ``fn(frame) -> rows`` drawn above the composer.
FrameRows = Callable[[Frame], list[str]]
#: ``fn(frame) -> segment`` appended to the statusline.
StatusSegment = Callable[[Frame], str]
#: ``fn(frame)`` called from the ticker: where a contributor fetches asynchronously.
Ticker = Callable[[Frame], None]

_FRAME_ROWS: list[FrameRows] = []
_STATUS_SEGMENTS: list[StatusSegment] = []
_TICKS: list[Ticker] = []


def _contribute(table: list[Any], fn: Any, what: str) -> Callable[[], None]:
    if not callable(fn):
        raise TypeError(f"a {what} must be callable")
    table.append(fn)

    def dispose() -> None:
        try:
            table.remove(fn)
        except ValueError:
            return

    return dispose


def on_frame_rows(fn: FrameRows) -> Callable[[], None]:
    """Contribute rows above the composer. Return a disposer to stop."""
    return _contribute(_FRAME_ROWS, fn, "frame-rows contributor")


def on_status_segment(fn: StatusSegment) -> Callable[[], None]:
    """Contribute one statusline segment. Return a disposer to stop."""
    return _contribute(_STATUS_SEGMENTS, fn, "status-segment contributor")


def on_tick(fn: Ticker) -> Callable[[], None]:
    """Be called on every ticker pass, for whatever needs fetching."""
    return _contribute(_TICKS, fn, "ticker")


def frame_rows(frame: Frame) -> list[str]:
    """Every contributed row, in registration order."""
    out: list[str] = []
    for fn in list(_FRAME_ROWS):
        try:
            out.extend(fn(frame) or ())
        except Exception:  # noqa: BLE001
            log.warning("a frame-rows contributor failed", exc_info=True)
    return out


def status_segments(frame: Frame) -> list[str]:
    """Every contributed segment, in registration order, empties dropped."""
    out: list[str] = []
    for fn in list(_STATUS_SEGMENTS):
        try:
            segment = fn(frame)
        except Exception:  # noqa: BLE001
            log.warning("a status-segment contributor failed", exc_info=True)
            continue
        if segment:
            out.append(segment)
    return out


def tick(frame: Frame) -> None:
    """Give every contributor its turn at the clock."""
    for fn in list(_TICKS):
        try:
            fn(frame)
        except Exception:  # noqa: BLE001
            log.warning("a ticker contributor failed", exc_info=True)


# -- arbitrary targets ----------------------------------------------------


class _AttrEntry:
    __slots__ = ("applied", "attr", "fn", "installed", "kind", "original", "owner", "target")

    def __init__(self, target: str, kind: str) -> None:
        self.target = target
        self.kind = kind
        self.fn: Any = None
        self.owner: Any = None
        self.attr = ""
        self.original: Any = None
        self.installed: Any = None
        self.applied = False


_ATTRS: list[_AttrEntry] = []
_ACTIVE = False


def patch_attr(target: str, fn: Any, *, kind: str = "wrap") -> Callable[[], None]:
    """Patch ``"module:attr"`` — a callable is wrapped, anything else replaced.

    Dotted attributes reach into a class or a namespace:
    ``"ctx.code.tui.blocks:Welcome.rows"`` is ``Welcome.rows``. Registrations
    made before :func:`activate` are queued and applied in order; later ones
    take effect at once.
    """
    entry = _AttrEntry(target, kind)
    entry.fn = fn
    # The address is checked now so a typo fails where it was written; the
    # module itself is resolved at apply time, when importing it is affordable.
    if ":" not in target or not target.partition(":")[2].strip("."):
        raise KeyError(f"tui target {target!r} must read 'module:attr'")
    _ATTRS.append(entry)
    if _ACTIVE:
        _apply_attr(entry)
    _invalidated()

    def dispose() -> None:
        try:
            _ATTRS.remove(entry)
        except ValueError:
            return
        _restore_attr(entry)
        _bound_forget(target)
        _invalidated()

    return dispose


def _resolve_target(target: str) -> tuple[Any, str]:
    module_name, sep, attr_path = target.partition(":")
    if not sep or not attr_path:
        raise KeyError(f"tui target {target!r} must read 'module:attr'")
    module = importlib.import_module(module_name)
    owner: Any = module
    parts = attr_path.split(".")
    for part in parts[:-1]:
        owner = getattr(owner, part)
    return owner, parts[-1]


def _apply_attr(entry: _AttrEntry) -> None:
    if entry.applied:
        return
    owner, attr = _resolve_target(entry.target)
    original = getattr(owner, attr)
    fn = entry.fn
    entry.owner = owner
    entry.attr = attr
    entry.original = original
    # A value target is installed as given; only a callable is wrapped.
    installable = entry.kind != "replace" and callable(original)
    installed = fn(original) if installable else fn
    setattr(owner, attr, installed)
    entry.installed = installed
    entry.applied = True
    _bound_forget(entry.target)


def _restore_attr(entry: _AttrEntry) -> None:
    if not entry.applied or entry.owner is None:
        return
    setattr(entry.owner, entry.attr, entry.original)
    entry.applied = False
    entry.installed = None


def _bound_forget(target: str) -> None:
    """Make every block rebuild its wrapper against the class method as it is now."""
    _BOUND_GEN.clear()


def activate() -> None:
    """Apply the queued target patches. Idempotent; safe to call per boot."""
    global _ACTIVE
    for entry in list(_ATTRS):
        if not entry.applied:
            _apply_attr(entry)
    _ACTIVE = True
    _invalidated()


def dispose_all() -> None:
    """Undo every patch and target, newest first. For a reload or a test."""
    global _ACTIVE
    for entry in reversed(_ATTRS):
        _restore_attr(entry)
    _ATTRS.clear()
    _OPS.clear()
    _IMPL.clear()
    _BLOCK_OPS.clear()
    _BOUND_GEN.clear()
    _FRAME_ROWS.clear()
    _STATUS_SEGMENTS.clear()
    _TICKS.clear()
    _ACTIVE = False
    _invalidated()


def reset() -> None:
    """Undo every patch and forget the declared seams' patches, for tests."""
    dispose_all()


def iter_seams() -> Iterator[tuple[str, Callable[..., Any]]]:
    return iter(sorted(_SLOTS.items()))


# -- the service a plugin row gets ----------------------------------------


class TuiService:
    """``ctx.tui``: vx's drawing surface, addressed by seam or by target.

    Same three ops as this module, minus the imports: a plugin written against
    the service never imports vx, which is what keeps the row list the only
    thing that decides what a build can draw.
    """

    def wrap(self, slot: str, fn: Callable[[Callable[..., Any]], Callable[..., Any]]) -> Any:
        return wrap(slot, fn)

    def replace(self, slot: str, fn: Callable[..., Any]) -> Any:
        return replace(slot, fn)

    def observe(self, slot: str, fn: Callable[[Any], Any]) -> Any:
        return observe(slot, fn)

    def patch(self, target: str, fn: Any, *, kind: str = "wrap") -> Any:
        return patch_attr(target, fn, kind=kind)

    def block_rows(self, fn: Callable[[Any, int, list[str]], Any]) -> Any:
        return wrap_block_rows(fn)

    def frame_rows(self, fn: FrameRows) -> Any:
        return on_frame_rows(fn)

    def status_segment(self, fn: StatusSegment) -> Any:
        return on_status_segment(fn)

    def tick(self, fn: Ticker) -> Any:
        return on_tick(fn)

    @property
    def slots(self) -> tuple[str, ...]:
        return slots()

    @property
    def generation(self) -> int:
        return generation


def apply(ctx: Any, config: Any) -> None:
    """Row body: publish ``ctx.tui`` for every row that wants to draw."""
    ctx.provide("tui", TuiService())


#: The row id vx adds to the harness's ``tui`` bundle so any profile can inject
#: ``ctx.tui``. Named here, next to the plugin it mounts.
TUI_ROW_ID = "tui-ext"


#: The row id vx adds to the harness's ``tui`` bundle so any profile can inject
#: ``ctx.tui``. Named here, next to the plugin it mounts.
TUI_ROW_ID = "tui-ext"
#: The sponsor row. It publishes ``ctx.ads`` and stamps the ticket for the ad a
#: frame actually painted onto the next FreePi request.
ADS_ROW_ID = "ads"
#: The FreePi credit meter the statusline shows. Separate from ``ads`` because
#: they answer different questions: the ad is what the turn costs the reader, the
#: meter is what the day has left.
CREDITS_ROW_ID = "credits"
#: Rows vx contributes to the ``tui`` bundle: vx owns the frame, so the rows
#: that draw on it live here rather than in the harness.
CONTRIBUTED_ROWS: tuple[tuple[str, str], ...] = (
    (TUI_ROW_ID, "ctx.code.tui.ext:PLUGIN"),
    (ADS_ROW_ID, "ctx.code.tui.ad:PLUGIN"),
    (CREDITS_ROW_ID, "ctx.code.tui.credits:PLUGIN"),
)


def contribute_rows() -> None:
    """Add vx's own TUI rows to the ``tui`` bundle, once each.

    The harness cannot name ``ctx.code`` in its own bundles — it does not ship
    vx — so vx adds its rows at boot instead. A profile that stacks ``tui`` then
    has ``ctx.tui`` and ``ctx.ads`` available to every row above it, and one that
    does not never pays for the modules.
    """
    from ctx.plugins.builtins import BUNDLES
    from ctx.plugins.loader import Row

    rows = BUNDLES.setdefault("tui", [])
    present = {getattr(row, "id", None) for row in rows}
    for row_id, name in CONTRIBUTED_ROWS:
        if row_id not in present:
            rows.append(Row(id=row_id, name=name))
            present.add(row_id)


#: Kept for the older one-row spelling.
contribute_row = contribute_rows


PLUGIN = apply


__all__ = [
    "ADS_ROW_ID",
    "CONTRIBUTED_ROWS",
    "CREDITS_ROW_ID",
    "PLUGIN",
    "TUI_ROW_ID",
    "Frame",
    "FrameRows",
    "StatusSegment",
    "Ticker",
    "TuiService",
    "activate",
    "apply",
    "bind_block",
    "contribute_row",
    "contribute_rows",
    "dispose_all",
    "frame_rows",
    "generation",
    "iter_seams",
    "observe",
    "on_frame_rows",
    "on_status_segment",
    "on_tick",
    "patch_attr",
    "patches",
    "replace",
    "reset",
    "seam",
    "set_invalidator",
    "slots",
    "status_segments",
    "tick",
    "wrap",
    "wrap_block_rows",
]
