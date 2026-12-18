"""Lossless 180-degree JPEG rotation with ``jpegtran``.

The desk camera is clamped upside down, so every capture is rotated 180
degrees before it is stored. ``jpegtran -rotate 180 -copy all`` is a lossless
DCT-domain transform (no recompression, pixels identical modulo block
reordering, metadata preserved). It ships with libjpeg-turbo via Homebrew on
the Mac Studio (``/opt/homebrew/bin/jpegtran``).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


class RotateError(RuntimeError):
    """The captured JPEG could not be rotated."""


def resolve_jpegtran(configured: str) -> str:
    """Return an executable path for jpegtran or raise ``RotateError``."""
    if configured and Path(configured).is_file() and os.access(configured, os.X_OK):
        return configured
    name = Path(configured).name if configured else "jpegtran"
    found = shutil.which(name)
    if found:
        return found
    raise RotateError(f"jpegtran not found (configured {configured!r})")


def rotate_180_in_place(
    path: Path, *, jpegtran: str, timeout: float = 30.0
) -> None:
    """Rotate the JPEG at ``path`` by 180 degrees, replacing the file."""
    exe = resolve_jpegtran(jpegtran)
    tmp = path.with_name(path.name + ".rot")
    try:
        proc = subprocess.run(
            [
                exe,
                "-rotate",
                "180",
                "-copy",
                "all",
                "-outfile",
                str(tmp),
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        tmp.unlink(missing_ok=True)
        raise RotateError(f"jpegtran failed: {exc}") from exc
    if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        detail = (proc.stderr or proc.stdout or "").strip()[-500:]
        raise RotateError(
            f"jpegtran exited {proc.returncode} while rotating {path.name}: {detail}"
        )
    os.replace(tmp, path)


__all__ = ["RotateError", "resolve_jpegtran", "rotate_180_in_place"]
