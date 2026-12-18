"""The capture layer: shell out to ``imagesnap`` and validate the result.

Capture is serialised by a single in-process lock — two ``imagesnap`` runs
against the same device at once is not something that was tested, and a busy
camera should produce an error rather than a corrupt file.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path

from .jpeg import InvalidJpegError, jpeg_dimensions

# One lock for the whole process. The camera is a single device.
_CAPTURE_LOCK = threading.Lock()


class CaptureError(RuntimeError):
    """The camera could not produce a valid JPEG."""


def imagesnap_available(imagesnap: str) -> bool:
    return Path(imagesnap).is_file() or shutil.which(imagesnap) is not None


def build_command(imagesnap: str, device: str, dest: Path) -> list[str]:
    # Always select the camera by AVFoundation name; never by index.
    return [imagesnap, "-d", device, "-w", "1", str(dest)]


def capture_to_file(
    dest: Path,
    *,
    imagesnap: str,
    device: str,
    timeout: float,
) -> None:
    """Run imagesnap into ``dest`` and verify the result is a real JPEG."""
    with _CAPTURE_LOCK:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        cmd = build_command(imagesnap, device, dest)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise CaptureError(f"imagesnap not found at {imagesnap}") from exc
        except subprocess.TimeoutExpired as exc:
            raise CaptureError(f"imagesnap timed out after {timeout:g}s") from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise CaptureError(f"imagesnap exited {proc.returncode}: {detail}")
        if not dest.exists() or dest.stat().st_size == 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise CaptureError(
                f"imagesnap produced no output (exit {proc.returncode}): {detail}"
            )

        data = dest.read_bytes()
        try:
            jpeg_dimensions(data)
        except InvalidJpegError as exc:
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            raise CaptureError(f"captured file is not a valid JPEG: {exc}") from exc
