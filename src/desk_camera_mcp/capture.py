"""The capture layer: run ``imagesnap`` and validate the result.

Capture is serialised by a single in-process lock — two ``imagesnap`` runs
against the same device at once is not something that was tested, and a busy
camera should produce an error rather than a corrupt file.

Two ways to launch ``imagesnap``:

* ``direct`` — a plain subprocess (Linux / unit tests / manual runs).
* ``launchctl`` — writes the destination path to a request file and
  ``launchctl kickstart -k gui/<uid>/com.nick.desk-camera-capture``, a small
  helper LaunchAgent whose job is ``/bin/sh -c 'exec imagesnap …'``.
  **This is required on the Mac Studio under launchd**: macOS TCC attributes
  camera access to the process launchd started. The server's main process is
  python, so an imagesnap *child* of python is denied and hangs (no prompt can
  be shown); an imagesnap that launchd starts itself (as the helper job's
  process, via the shell's ``exec``) inherits the grant and works. Measured
  2026-12-18. (``launchctl submit`` would also be launchd-started, but submit
  jobs are keepalive and respawn forever — don't use it.)
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .jpeg import InvalidJpegError, jpeg_dimensions
from .rotate import RotateError, rotate_180_in_place

# One lock for the whole process. The camera is a single device.
_CAPTURE_LOCK = threading.Lock()

HELPER_LABEL = "com.nick.desk-camera-capture"
DEFAULT_REQUEST_PATH = Path.home() / ".local/share/desk-camera/.capture-request"


class CaptureError(RuntimeError):
    """The camera could not produce a valid JPEG."""


def imagesnap_available(imagesnap: str) -> bool:
    return Path(imagesnap).is_file() or shutil.which(imagesnap) is not None


def build_command(
    imagesnap: str,
    device: str,
    dest: Path,
    *,
    max_size: str | None = None,
) -> list[str]:
    # Always select the camera by AVFoundation name; never by index.
    cmd = [imagesnap, "-d", device, "-w", "1"]
    if max_size:
        cmd += ["-s", max_size]
    cmd.append(str(dest))
    return cmd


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
    dest: Path,
    *,
    imagesnap: str,
    device: str,
    timeout: float,
    max_size: str | None = None,
) -> tuple[int, str]:
    cmd = build_command(imagesnap, device, dest, max_size=max_size)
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
        raise CaptureError(
            f"imagesnap timed out after {timeout:g}s — the camera may be busy "
            "(in use by another application)"
        ) from exc
    return proc.returncode, (proc.stderr or proc.stdout or "").strip()


def _helper_state(label: str) -> tuple[bool, int | None]:
    """Return ``(running, last_exit_status)`` for the capture helper job."""
    proc = subprocess.run(
        ["/bin/launchctl", "list", label],
        capture_output=True,
        text=True,
        check=False,
    )
    out = proc.stdout or ""
    if proc.returncode != 0:
        return False, None
    running = '"PID"' in out
    status: int | None = None
    for line in out.splitlines():
        if '"LastExitStatus"' in line:
            raw = line.split("=")[-1].strip().rstrip(";")
            try:
                status = int(raw)
            except ValueError:
                status = None
            break
    return running, status


def _stop_helper(target: str) -> None:
    """Best-effort SIGTERM to a timed-out capture helper so it lets go of the camera."""
    try:
        subprocess.run(
            ["/bin/launchctl", "kill", "SIGTERM", target],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


def _run_launchctl(
    dest: Path,
    *,
    imagesnap: str,
    device: str,
    timeout: float,
    request_path: Path | None = None,
    helper_label: str = HELPER_LABEL,
    stderr_log: Path | None = None,
) -> tuple[int, str]:
    """Trigger the capture helper LaunchAgent and wait for its exit status."""
    req = request_path or DEFAULT_REQUEST_PATH
    req.parent.mkdir(parents=True, exist_ok=True)
    tmp = req.with_name(req.name + ".tmp")
    tmp.write_text(str(dest))
    os.replace(tmp, req)

    target = f"gui/{os.getuid()}/{helper_label}"
    try:
        proc = subprocess.run(
            ["/bin/launchctl", "kickstart", "-k", target],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        raise CaptureError(f"could not start capture helper: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CaptureError(
            f"capture helper {helper_label} is not loaded or did not start: {detail}"
        )

    start = time.monotonic()
    deadline = start + timeout
    saw_running = False
    status: int | None = None
    while time.monotonic() < deadline:
        running, status = _helper_state(helper_label)
        if running:
            saw_running = True
        elif saw_running:
            break
        elif dest.exists() and dest.stat().st_size > 0:
            # Job finished so fast we never observed its PID.
            status = 0
            break
        elif time.monotonic() - start > 3 and status is not None:
            # A previous run's status; the helper did not start this capture.
            break
        time.sleep(0.15)
    else:
        _stop_helper(target)
        raise CaptureError(
            f"capture of {device!r} timed out after {timeout:g}s — the camera may "
            "be absent, in use by another application (e.g. Teams/Meet), or "
            "blocked by macOS camera permission"
        )

    detail = ""
    if status != 0:
        log = stderr_log or (req.parent / "capture-stderr.log")
        if log.exists():
            detail = log.read_text(errors="replace")[-2000:].strip()
    return status or 0, detail


def capture_to_file(
    dest: Path,
    *,
    imagesnap: str,
    device: str,
    timeout: float,
    launcher: str = "direct",
    request_path: Path | None = None,
    jpegtran: str | None = None,
    max_size: str | None = None,
    helper_label: str = HELPER_LABEL,
    stderr_log: Path | None = None,
) -> None:
    """Run imagesnap into ``dest`` and verify the result is a real JPEG.

    If ``jpegtran`` is set, the JPEG is rotated 180 degrees in place (lossless)
    before the capture lock is released.
    """
    with _CAPTURE_LOCK:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _cleanup(dest)
        run: Callable[..., tuple[int, str]] = (
            _run_launchctl if launcher == "launchctl" else _run_direct
        )
        kwargs: dict[str, object] = {}
        if launcher == "launchctl":
            kwargs["request_path"] = request_path
            kwargs["helper_label"] = helper_label
            kwargs["stderr_log"] = stderr_log
        else:
            kwargs["max_size"] = max_size
        returncode, detail = run(
            dest, imagesnap=imagesnap, device=device, timeout=timeout, **kwargs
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

        if jpegtran:
            try:
                rotate_180_in_place(dest, jpegtran=jpegtran)
            except RotateError as exc:
                _cleanup(dest)
                raise CaptureError(f"could not rotate capture: {exc}") from exc
