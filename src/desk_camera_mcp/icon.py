"""Pure-python PNG app icon for the gallery (no Pillow dependency).

The gallery serves a full-bleed 180x180 ``apple-touch-icon`` (iOS rounds the
corners itself) plus a small favicon. Both are rendered once per process from
simple vector-ish shapes with 3x supersampling for antialiasing and cached.
"""

from __future__ import annotations

import struct
import zlib
from functools import lru_cache

_SUPERSAMPLE = 3


def _rounded_rect(x: float, y: float, cx: float, cy: float, hw: float, hh: float, r: float) -> bool:
    dx = abs(x - cx) - (hw - r)
    dy = abs(y - cy) - (hh - r)
    return max(dx, 0.0) ** 2 + max(dy, 0.0) ** 2 <= r * r


def _circle(x: float, y: float, cx: float, cy: float, r: float) -> bool:
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def _lerp(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        round(a[0] + (b[0] - a[0]) * t),
        round(a[1] + (b[1] - a[1]) * t),
        round(a[2] + (b[2] - a[2]) * t),
    )


def _sample(x: float, y: float) -> tuple[int, int, int]:
    """Colour at a point in 180x180 icon space."""
    # Diagonal gradient background: indigo top-left -> teal bottom-right.
    t = (x + y) / 360.0
    bg = _lerp((43, 47, 107), (15, 155, 142), t)

    # Camera body + viewfinder hump.
    if _rounded_rect(x, y, 90, 98, 58, 42, 16) or _rounded_rect(x, y, 90, 54, 26, 14, 8):
        # Lens assembly, drawn on top of the white body.
        if _circle(x, y, 90, 98, 29):
            if _circle(x, y, 90, 98, 22):
                if _circle(x, y, 90, 98, 11):
                    if _circle(x, y, 83, 91, 5):
                        return (255, 255, 255)
                    return (127, 216, 216)
                return (42, 127, 143)
            return (11, 18, 32)
        # Recording dot and flash, top-right and top-left of the body.
        if _circle(x, y, 131, 72, 6):
            return (255, 90, 95)
        if _circle(x, y, 49, 72, 5):
            return (203, 213, 225)
        return (244, 246, 251)

    return bg


def _encode_png(width: int, height: int, rows: list[bytes]) -> bytes:
    def chunk(tag: bytes, payload: bytes) -> bytes:
        return (
            struct.pack(">I", len(payload))
            + tag
            + payload
            + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


@lru_cache(maxsize=8)
def render_png(size: int = 180) -> bytes:
    """Render the icon at ``size``x``size`` pixels as RGB PNG bytes."""
    scale = 180.0 / size
    ss = _SUPERSAMPLE
    inv = 1.0 / (ss * ss)
    rows: list[bytes] = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            r = g = b = 0
            for sy in range(ss):
                y = (py + (sy + 0.5) / ss) * scale
                for sx in range(ss):
                    x = (px + (sx + 0.5) / ss) * scale
                    cr, cg, cb = _sample(x, y)
                    r += cr
                    g += cg
                    b += cb
            row += bytes((round(r * inv), round(g * inv), round(b * inv)))
        rows.append(bytes(row))
    return _encode_png(size, size, rows)


__all__ = ["render_png"]
