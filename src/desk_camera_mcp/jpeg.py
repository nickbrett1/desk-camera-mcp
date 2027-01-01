"""Minimal JPEG inspection: magic-byte validation and dimensions.

No image library: a captured frame is checked for the JPEG SOI/EOI markers and
its SOF segment gives the width and height. That is all the store needs.
"""

from __future__ import annotations

import struct
from pathlib import Path

# SOF markers carry the frame dimensions. C4 (DHT), C8 (JPG) and CC (DAC) are
# not SOF markers; everything in the C0-CF range except those is one.
_SOF_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


class InvalidJpegError(ValueError):
    """The file is not a usable JPEG."""


def is_jpeg_bytes(data: bytes) -> bool:
    return len(data) >= 3 and data[:3] == b"\xff\xd8\xff"


def jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Return ``(width, height)`` from a JPEG's SOF segment.

    Raises :class:`InvalidJpegError` for anything that is not a parseable JPEG.
    """
    if not is_jpeg_bytes(data):
        raise InvalidJpegError("not a JPEG (missing FFD8FF magic bytes)")

    i = 2
    n = len(data)
    while i < n:
        # Skip byte stuffing (FF FF ...) before a marker.
        if data[i] != 0xFF:
            i += 1
            continue
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            # Standalone markers: no length field.
            continue
        if i + 2 > n:
            break
        (length,) = struct.unpack(">H", data[i : i + 2])
        if length < 2 or i + length > n:
            raise InvalidJpegError("truncated JPEG segment")
        if marker in _SOF_MARKERS:
            if length < 7:
                raise InvalidJpegError("malformed SOF segment")
            height, width = struct.unpack(">HH", data[i + 3 : i + 7])
            if width <= 0 or height <= 0:
                raise InvalidJpegError(f"non-positive dimensions {width}x{height}")
            return width, height
        # Skip the segment payload (the length includes the 2 length bytes).
        i += length
    raise InvalidJpegError("no SOF segment found (not a valid JPEG)")


def inspect_jpeg_file(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    return jpeg_dimensions(data)


def jpeg_luma_extrema(data: bytes) -> tuple[int, int, float]:
    """Return ``(min, max, mean)`` luminance of a JPEG (0-255 scale).

    Used for the Kiyo privacy-shutter check: a shutter-closed frame is all
    black (max luminance near zero), while any real scene has brighter pixels.
    Requires Pillow; raises ``InvalidJpegError`` if the image cannot be decoded.
    """
    from io import BytesIO

    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise InvalidJpegError("Pillow is not installed") from exc
    try:
        with Image.open(BytesIO(data)) as img:
            gray = img.convert("L")
            gray.thumbnail((64, 64))
            lo, hi = gray.getextrema()
            hist = gray.histogram()
            total = sum(hist)
            mean = sum(i * n for i, n in enumerate(hist)) / total if total else 0.0
            return int(lo), int(hi), float(mean)
    except Exception as exc:  # Pillow raises a variety of decode errors
        raise InvalidJpegError(f"could not decode JPEG: {exc}") from exc
