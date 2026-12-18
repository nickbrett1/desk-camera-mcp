"""The capture layer: run ``imagesnap`` and validate the result.

Capture is serialised by a single in-process lock — two ``imagesnap`` runs
against the same device at once is not something that was tested, and a busy
camera should produce an error rather than a corrupt file.

Two ways to launch ``imagesnap``:

* ``direct`` — a plain subprocess (Linux / unit tests / manual runs).
* ``launchctl`` — ``launchctl submit -l <label> -- imagesnap …``, so launchd
  is the job's parent. **This is required on the Mac Studio under launchd**:
  macOS TCC attributes camera access to the process launchd started. The
  LaunchAgent's main process is python, so an imagesnap *child* of python is
  denied and hangs (no prompt can be shown); an imagesnap started directly by
  launchd (or via ``launchctl submit``) inherits the grant and works. Measured
  2026-12-18.
"""

from __future__ import annotations

import re
import secrets
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .jpeg import InvalidJpegError, jpeg_dimensions

# One lock for the whole process. The camera is a single device.
_CAPTURE_LOCK = threading.Lock()

_PID_RE = re.compile(r'"PID"\s*=\s*(\d+);')
_EXIT_RE = re.compile(r'"LastExitStatus"\s*=\s*(-?\d+);')


class CaptureError(RuntimeError):
    """The camera could not produce a valid JPEG."""


def imagesnap_available(imagesnap: str) -> bool:
    return Path(imagesnap).is_file() or shutil.which(imagesnap) is not None


def build_command(imagesnap: str, device: str, dest: Path) -> list[str]:
    # Always select the camera by AVFoundation name; never by index.
    return [imagesnap, "-d", device, "-w", "1", str(dest)]


def resolve_launcher(configured: str, *, platform: str | None = None) -> str:
    """Resolve ``auto`` to ``launchctl`` on macOS and ``direct`` elsewhere."""
    import sys

    value = (configured or "auto").strip().lower()
    if value != "auto":
        if value not in ("direct", "launchctl"):
            raise ValueError(f"unknown capture launcher: {configured!r}")
        return value
    plat = platform if platform is not None else sys.platform
    return "launchctl" if plat == "darwin" else "direct"


def _cleanup(*paths: Path) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _run_direct(
    dest: Path, *, imagesnap: str, device: str, timeout: float
) -> tuple[int, str]:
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
    return proc.returncode, (proc.stderr or proc.stdout or "").strip()


def _launchctl_job_state(label: str) -> tuple[bool, int | None]:
    """Return ``(exists, exit_status)`` for a submitted launchd job."""
    proc = subprocess.run(
        ["/bin/launchctl", "list", label],
        capture_output=True,
        text=True,
        check=False,
    )
    out = proc.stdout or ""
    if proc.returncode != 0:
        return False, None
    if _PID_RE.search(out):
        return True, None
    m = _EXIT_RE.search(out)
    return True, int(m.group(1)) if m else None


def _run_launchctl(
    dest: Path, *, imagesnap: str, device: str, timeout: float
) -> tuple[int, str]:
    """Run imagesnap as a launchd-submitted job so TCC sees it as the job."""
    label = f"com.nick.desk-camera-capture-{secrets.token_hex(4)}"
    out_path = dest.with_name(dest.name + ".out")
    err_path = dest.with_name(dest.name + ".err")
    cmd = [
        "/bin/launchctl",
        "submit",
        "-l",
        label,
        "-o",
        str(out_path),
        "-e",
        str(err_path),
        "--",
        *build_command(imagesnap, device, dest),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise CaptureError(f"could not submit launchd capture job: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CaptureError(f"launchctl submit failed: {detail}")

    deadline = time.monotonic() + timeout
    status: int | None = None
    while time.monotonic() < deadline:
        exists, status = _launchctl_job_state(label)
        if exists and status is not None:
            break
        if not exists and dest.exists() and dest.stat().st_size > 0:
            # The job finished and was reaped; the file is what matters.
            status = 0
            break
        time.sleep(0.25)
    else:
        subprocess.run(
            ["/bin/launchctl", "remove", label],
            capture_output=True,
            check=False,
        )
        _cleanup(out_path, err_path)
        raise CaptureError(f"imagesnap timed out after {timeout:g}s")

    detail = err_path.read_text(errors="replace").strip() if err_path.exists() else ""
    if status != 0:
        out_text = out_path.read_text(errors="replace").strip() if out_path.exists() else ""
        detail = detail or out_text
    _cleanup(out_path, err_path)
    return status or 0, detail


def capture_to_file(
    dest: Path,
    *,
    imagesnap: str,
    device: str,
    timeout: float,
    launcher: str = "direct",
) -> None:
    """Run imagesnap into ``dest`` and verify the result is a real JPEG."""
    with _CAPTURE_LOCK:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _cleanup(dest)
        run: Callable[..., tuple[int, str]] = (
            _run_launchctl if launcher == "launchctl" else _run_direct
        )
        returncode, detail = run(
            dest, imagesnap=imagesnap, device=device, timeout=timeout
        )

        if returncode != 0:
            _cleanup(dest)
            raise CaptureError(f"imagesnap exited {returncode}: {detail}")
        if not dest.exists() or dest.stat().st_size == 0:
            _cleanup(dest)
            raise CaptureError(
                f"imagesnap produced no output (exit {returncode}): {detail}"
            )

        data = dest.read_bytes()
        try:
            jpeg_dimensions(data)
        except InvalidJpegError as exc:
            _cleanup(dest)
            raise CaptureError(f"captured file is not a valid JPEG: {exc}") from exc
