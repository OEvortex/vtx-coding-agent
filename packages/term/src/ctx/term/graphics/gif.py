"""Animated GIF decoding via Pillow.

Pillow expands the LZW streams and composites each frame onto the previous
canvas (honouring transparency and disposal methods), so this module turns a
whole file into full-canvas RGBA frames with their delays in milliseconds,
letting the pet player use the same frame clock as a sheet.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

from ctx.term.graphics.png import RGBA, _require_pillow

#: (RGBA buffer, delay in milliseconds).
type Frame = tuple[RGBA, int]


class GIFError(ValueError):
    pass


@dataclass(frozen=True)
class Gif:
    width: int
    height: int
    frames: tuple[Frame, ...]
    loop: int

    @property
    def delays(self) -> tuple[int, ...]:
        return tuple(delay for _pixels, delay in self.frames)


def decode(data: bytes) -> Gif:
    """GIF bytes -> a :class:`Gif` with one RGBA buffer and delay per frame."""
    pil = _require_pillow()
    try:
        im = pil.open(io.BytesIO(data))
    except (OSError, SyntaxError, ValueError) as exc:
        raise GIFError(str(exc)) from exc
    if im.format != "GIF":
        im.close()
        raise GIFError("not a GIF")
    width, height = im.size
    loop = int(im.info.get("loop", 0))
    frames: list[Frame] = []
    try:
        for index in range(getattr(im, "n_frames", 1)):
            im.seek(index)
            delay = int(im.info.get("duration") or 100)
            frame = im.convert("RGBA")
            if frame.size != (width, height):
                # A first frame smaller than the logical canvas: pad it out
                # to full-canvas size at its own offset. Later frames come
                # back from Pillow already composited at canvas size.
                offset = (0, 0)
                tile = im.tile
                extents = tile[0][1] if tile else None
                if extents is not None:
                    offset = (extents[0], extents[1])
                canvas = pil.new("RGBA", (width, height), (0, 0, 0, 0))
                canvas.paste(frame, offset)
                frame = canvas
            frames.append(((width, height, frame.tobytes()), delay))
    except GIFError:
        raise
    except (OSError, SyntaxError, ValueError) as exc:
        raise GIFError(str(exc)) from exc
    finally:
        im.close()
    if not frames:
        raise GIFError("no frames")
    return Gif(width, height, tuple(frames), loop)


def load(path: str | Path) -> Gif:
    with open(path, "rb") as handle:
        return decode(handle.read())
