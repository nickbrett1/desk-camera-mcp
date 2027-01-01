"""The six desk-camera operations, independent of any MCP transport."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .capture import CaptureError, capture_to_file, resolve_launcher
from .config import Config
from .jpeg import InvalidJpegError, jpeg_dimensions, jpeg_luma_extrema
from .store import DEFAULT_CAMERA, Store, new_id
from .timeparse import format_utc, parse_since, parse_until

# Serialises pause-around-capture across captures; the capture lock itself is
# inside capture_to_file, so this cannot simply reuse it.
_LIVE_PAUSE_LOCK = threading.Lock()
LIVE_FRESH_SECONDS = 3.0
LIVE_PAUSE_WAIT = 3.0
# A capture can arrive right after the last live viewer left: the helper has
# just acked its pause and stopRunning() may still be tearing down the UVC
# session. Opening the still-capture photo session in that window wedges the
# capture until its timeout (observed: 90 s hang), so wait until the ack is at
# least this old before grabbing the device.
LIVE_PAUSE_ACK_SETTLE = 0.5
# A live viewer must touch its lease at least this often (a frame a second at
# ~15 fps normally; the reaper checks every LIVE_REAP_INTERVAL seconds).
LIVE_VIEWER_LEASE_SECONDS = 10.0
LIVE_REAP_INTERVAL = 2.0

MAX_LABEL_LEN = 200
MAX_NOTE_LEN = 4000
DEFAULT_LIMIT = 20
MAX_LIMIT = 500


def _check_text(name: str, value: str | None, max_len: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if len(value) > max_len:
        raise ValueError(f"{name} is too long (max {max_len} characters)")
    return value


def _clamp_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return min(int(limit), MAX_LIMIT)


class DeskCameraService:
    def __init__(self, config: Config | None = None, store: Store | None = None) -> None:
        self.config = config or Config.from_env()
        self.store = store or Store(
            self.config.data_dir,
            max_frames=self.config.max_frames,
            max_age_days=self.config.max_age_days,
        )
        self.started_at = time.time()
        self.launcher = resolve_launcher(self.config.capture_launcher)
        # State behind the live helper's pause flag: the helper streams only
        # while an MJPEG viewer is connected (and never during a capture), so
        # an unwatched camera session does not burn CPU. See _apply_live_pause.
        # Viewers hold leases (token -> last touch) rather than relying on a
        # stream generator's finally: a client disconnect need not close the
        # generator, so an untouched lease expires instead.
        self._live_lock = threading.Lock()
        self._live_viewers: dict[int, float] = {}
        self._live_viewer_seq = 0
        self._live_captures = 0
        self._live_reaper: threading.Thread | None = None
        self._status_lock = threading.Lock()
        self._status_cache: tuple[float, dict[str, Any]] | None = None

    # -- live preview ---------------------------------------------------

    def live_frame(self) -> tuple[bytes, str] | None:
        """Newest JPEG from the persistent live helper, if it is running/fresh."""
        path = self.config.live_file
        try:
            st = path.stat()
        except OSError:
            return None
        if st.st_size == 0 or time.time() - st.st_mtime > LIVE_FRESH_SECONDS:
            return None
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if not data.startswith(b"\xff\xd8\xff"):
            return None
        captured = format_utc(datetime.fromtimestamp(st.st_mtime, UTC))
        return data, captured

    def _apply_live_pause(self, now: float | None = None) -> None:
        """Bring the live helper's pause flag in line with viewers/captures.

        The helper streams only while there is something to serve: at least
        one live viewer (``live_viewer_joined``/``live_viewer_left``) and no
        capture in flight. Otherwise the pause flag stays set, the helper
        stops its capture session (freeing the camera, ~0 CPU) and still
        captures work because the device is already free.

        Caller must hold ``self._live_lock``. A missing helper (e.g. Linux
        tests) simply never reads the flag; writing it is harmless.
        """
        now = time.time() if now is None else now
        for token, last in list(self._live_viewers.items()):
            if now - last > LIVE_VIEWER_LEASE_SECONDS:
                del self._live_viewers[token]
        pause = self.config.live_pause
        want_pause = not self._live_viewers or self._live_captures > 0
        try:
            if want_pause:
                pause.parent.mkdir(parents=True, exist_ok=True)
                if not pause.exists():
                    pause.write_text(str(now if now is not None else time.time()))
            elif pause.exists():
                pause.unlink(missing_ok=True)
        except OSError:
            pass

    def live_idle(self) -> None:
        """Start in the paused state: nobody is watching yet."""
        with self._live_lock:
            self._apply_live_pause()

    def live_viewer_joined(self) -> int:
        """A live viewer (MJPEG stream) connected: let the helper stream.

        Returns the viewer's lease token; touch it as frames are served and
        release it with ``live_viewer_left`` when the stream ends.
        """
        with self._live_lock:
            self._live_viewer_seq += 1
            token = self._live_viewer_seq
            self._live_viewers[token] = time.time()
            self._apply_live_pause()
            return token

    def live_viewer_touch(self, token: int) -> None:
        """The viewer is still consuming frames: renew its lease."""
        with self._live_lock:
            if token in self._live_viewers:
                self._live_viewers[token] = time.time()

    def live_viewer_left(self, token: int) -> None:
        """A live viewer disconnected: pause the helper if it was the last."""
        with self._live_lock:
            self._live_viewers.pop(token, None)
            self._apply_live_pause()

    def live_reap(self) -> None:
        """Drop expired viewer leases and re-apply the pause flag.

        Called periodically (``start_live_reaper``) so a viewer whose stream
        vanished without the generator's finally running still stops the
        helper once its lease goes untouched.
        """
        with self._live_lock:
            self._apply_live_pause()

    def start_live_reaper(self, interval: float = LIVE_REAP_INTERVAL) -> None:
        """Start the daemon that expires viewer leases (idempotent)."""
        if self._live_reaper is not None:
            return

        def loop() -> None:
            while True:
                time.sleep(interval)
                try:
                    self.live_reap()
                except Exception:
                    pass

        self._live_reaper = threading.Thread(
            target=loop, name="live-viewer-reaper", daemon=True
        )
        self._live_reaper.start()

    def live_viewer_count(self) -> int:
        with self._live_lock:
            self._apply_live_pause()
            return len(self._live_viewers)

    @contextmanager
    def _live_paused(self) -> Iterator[None]:
        """Ask the live helper to release the camera for the duration of a capture.

        The pause flag is held by the viewer/capture state machine
        (``_apply_live_pause``): a capture with a live viewer pauses the
        helper and waits for its ack; an idle-paused helper is already paused
        so there is nothing to wait for, and the flag is not released when the
        capture ends unless a viewer is keeping it open.
        """
        pause = self.config.live_pause
        ack = self.config.live_paused
        with _LIVE_PAUSE_LOCK:
            started = time.time()
            with self._live_lock:
                was_paused = pause.exists()
                streaming_and_unpaused = not was_paused and self.live_frame() is not None
                self._live_captures += 1
                self._apply_live_pause(started)
            try:
                if streaming_and_unpaused:
                    deadline = time.monotonic() + LIVE_PAUSE_WAIT
                    while time.monotonic() < deadline:
                        try:
                            if float(ack.read_text().strip()) >= started - 0.05:
                                break
                        except (OSError, ValueError):
                            pass
                        time.sleep(0.05)
                    # let the helper's stopRunning release the device
                    time.sleep(0.2)
                # The helper may also have paused on its own a moment ago
                # (its last viewer just disconnected, so the pause flag was
                # already set and nothing above waited).
                try:
                    ack_age = time.time() - float(ack.read_text().strip())
                except (OSError, ValueError):
                    ack_age = None
                if ack_age is not None and 0 <= ack_age < LIVE_PAUSE_ACK_SETTLE:
                    time.sleep(LIVE_PAUSE_ACK_SETTLE - ack_age)
                yield
            finally:
                with self._live_lock:
                    self._live_captures -= 1
                    self._apply_live_pause()

    # -- capture --------------------------------------------------------

    def _capture_frame(
        self,
        camera: str,
        *,
        label: str | None,
        note: str | None,
        device: str,
        timeout: float,
        launcher: str,
        request_path: Path,
        jpegtran: str | None,
        max_size: str | None = None,
        helper_label: str | None = None,
        black_max_luma: int = 0,
        pause_live: bool = True,
    ) -> dict[str, Any]:
        label = _check_text("label", label, MAX_LABEL_LEN)
        note = _check_text("note", note, MAX_NOTE_LEN)

        now = datetime.now(UTC)
        frame_id = new_id(now)
        captured_at = format_utc(now)
        final_path = self.store.frame_path(frame_id, captured_at)
        tmp_path = final_path.with_name(f".tmp-{frame_id}.jpg")

        kwargs: dict[str, Any] = {
            "imagesnap": self.config.imagesnap,
            "device": device,
            "timeout": timeout,
            "launcher": launcher,
            "request_path": request_path,
            "jpegtran": jpegtran,
            "max_size": max_size,
        }
        if helper_label:
            kwargs["helper_label"] = helper_label

        try:
            ctx = self._live_paused() if pause_live else nullcontext()
            with ctx:
                capture_to_file(tmp_path, **kwargs)
            data = tmp_path.read_bytes()
            width, height = jpeg_dimensions(data)
            if black_max_luma > 0:
                try:
                    _lo, hi, mean = jpeg_luma_extrema(data)
                except InvalidJpegError:
                    hi, mean = None, None
                if hi is not None and hi <= black_max_luma:
                    raise CaptureError(
                        f"captured frame is black (max luminance {hi}, mean {mean:.1f}) — "
                        "the privacy shutter may be closed or the lens is covered"
                    )
            sha256 = hashlib.sha256(data).hexdigest()
            os.replace(tmp_path, final_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
                final_path.parent.rmdir()  # only removes it when empty
            except OSError:
                pass
            raise

        frame = self.store.insert_frame(
            frame_id=frame_id,
            captured_at=captured_at,
            label=label,
            note=note,
            width=width,
            height=height,
            size_bytes=len(data),
            sha256=sha256,
            path=final_path,
            camera=camera,
        )
        try:
            self.store.prune(now)
        except Exception:
            # Pruning must never fail a capture that already landed.
            pass
        return frame

    def capture_image(
        self, label: str | None = None, note: str | None = None
    ) -> dict[str, Any]:
        """Capture from the overhead desk camera (UVC Camera)."""
        return self._capture_frame(
            DEFAULT_CAMERA,
            label=label,
            note=note,
            device=self.config.device,
            timeout=self.config.capture_timeout,
            launcher=self.launcher,
            request_path=self.config.capture_request,
            jpegtran=self.config.jpegtran,
            pause_live=True,
        )

    def capture_kiyo_image(
        self, label: str | None = None, note: str | None = None
    ) -> dict[str, Any]:
        """Capture from the Razer Kiyo Pro Ultra (face/eye-level camera).

        Pre-checks the device status so a busy or absent camera fails fast with
        a clear error instead of waiting out the capture timeout; the capture
        itself runs through its own launchd helper (same TCC-granted binary,
        separate job) at <=1080p, then rotated 180 degrees (the Kiyo hangs
        inverted from its magic arm; disable with DESK_CAMERA_KIYO_ROTATE_180).
        """
        label = _check_text("label", label, MAX_LABEL_LEN)
        note = _check_text("note", note, MAX_NOTE_LEN)
        status = self.camera_status(force=True)["kiyo"]
        device = self.config.kiyo_device
        if status["status"] == "absent":
            raise CaptureError(
                f"kiyo camera absent: {device!r} was not found — it may be "
                "unplugged, or the monitor KVM is switched to the laptop"
            )
        if status["status"] == "busy":
            raise CaptureError(
                f"kiyo camera busy: {device!r} is in use by another application "
                "(e.g. Teams/Meet) — close it and retry"
            )
        return self._capture_frame(
            "kiyo",
            label=label,
            note=note,
            device=device,
            timeout=self.config.kiyo_capture_timeout,
            launcher=self.launcher,
            request_path=self.config.kiyo_capture_request,
            jpegtran=self.config.jpegtran if self.config.kiyo_rotate_180 else None,
            max_size=self.config.kiyo_max_size,
            helper_label=self.config.kiyo_helper_label,
            black_max_luma=self.config.kiyo_black_max_luma,
            pause_live=False,  # live view is the overhead camera only
        )

    def preview_image(self) -> tuple[bytes, str]:
        """Capture a preview frame without storing it (the gallery live view).

        Returns ``(jpeg_bytes, captured_at)``. Uses the same capture lock and
        validation as a real capture, but writes to a scratch file outside the
        frames directory and never touches the database.
        """
        dest = self.config.data_dir / "preview.jpg"
        with self._live_paused():
            capture_to_file(
                dest,
                imagesnap=self.config.imagesnap,
                device=self.config.device,
                timeout=self.config.capture_timeout,
                launcher=self.launcher,
                request_path=self.config.capture_request,
                jpegtran=self.config.jpegtran,
            )
        data = dest.read_bytes()
        return data, format_utc(datetime.now(UTC))

    # -- camera status --------------------------------------------------

    def _probe_devices(self) -> list[dict[str, Any]] | None:
        """Enumerate AVFoundation video devices via the status helper.

        Returns ``None`` when the helper is unavailable or fails (Linux/tests,
        helper missing) as distinct from an empty list (helper ran, no cameras).
        Device discovery opens no capture session, so it needs no TCC grant.
        """
        helper = self.config.devices_helper
        if not Path(helper).is_file():
            return None
        try:
            proc = subprocess.run(
                [helper, "--json"],
                capture_output=True,
                text=True,
                timeout=self.config.status_timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        try:
            data = json.loads(proc.stdout or "[]")
        except ValueError:
            return None
        if not isinstance(data, list):
            return None
        return data

    @staticmethod
    def _device_status(
        devices: list[dict[str, Any]] | None, selector: str
    ) -> tuple[str, dict[str, Any] | None]:
        if devices is None:
            return "unknown", None
        match = next(
            (
                d
                for d in devices
                if d.get("name") == selector or d.get("uniqueID") == selector
            ),
            None,
        )
        if match is None:
            return "absent", None
        if match.get("inUse"):
            return "busy", match
        return "available", match

    def camera_status(self, *, force: bool = False) -> dict[str, Any]:
        """Presence/busy status for both cameras (cached briefly)."""
        now = time.monotonic()
        with self._status_lock:
            if (
                not force
                and self._status_cache is not None
                and now - self._status_cache[0] < self.config.status_cache_seconds
            ):
                return self._status_cache[1]
            devices = self._probe_devices()
            result: dict[str, Any] = {}
            for key, label, selector in (
                ("overhead", "Overhead", self.config.device),
                ("kiyo", "Kiyo", self.config.kiyo_device),
            ):
                status, match = self._device_status(devices, selector)
                entry: dict[str, Any] = {
                    "label": label,
                    "device": selector,
                    "status": status,
                }
                if match is not None:
                    entry["unique_id"] = match.get("uniqueID")
                if devices is None:
                    entry["detail"] = "status helper unavailable"
                result[key] = entry
            self._status_cache = (now, result)
            return result

    def cameras(self, *, force_status: bool = False) -> dict[str, Any]:
        """Status plus latest snapshot metadata for each camera (the UI card)."""
        status = self.camera_status(force=force_status)
        for key in status:
            status[key]["latest"] = self.store.latest(camera=key)
        return status

    # -- reads ----------------------------------------------------------

    def latest_image(self, camera: str | None = None) -> dict[str, Any] | None:
        return self.store.latest(camera=camera)

    def list_images(
        self,
        limit: int | None = None,
        since: str | None = None,
        until: str | None = None,
        camera: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.store.list_images(
            limit=_clamp_limit(limit),
            since=parse_since(since),
            until=parse_until(until),
            camera=camera,
        )

    def get_image(self, frame_id: str) -> dict[str, Any] | None:
        return self.store.get(frame_id)

    def find_images(
        self,
        label: str | None = None,
        query: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
        camera: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.store.find_images(
            label=label,
            query=query,
            since=parse_since(since),
            until=parse_until(until),
            limit=_clamp_limit(limit),
            camera=camera,
        )

    # -- delete ---------------------------------------------------------

    def delete_image(self, frame_id: str) -> bool:
        return self.store.delete(frame_id)

    # -- helpers --------------------------------------------------------

    def read_image_bytes(self, frame: dict[str, Any]) -> bytes:
        path = Path(frame["path"])
        if not path.is_file():
            raise FileNotFoundError(f"frame file missing: {path}")
        return path.read_bytes()

    def live_status(self) -> dict[str, Any]:
        """Health of the live-capture helper as seen from the server.

        ``stalled`` is the interesting flag: the helper is not paused (so it
        is supposed to be streaming) yet ``live.jpg`` is missing or older than
        ``LIVE_FRESH_SECONDS`` — i.e. the session wedged.
        """
        path = self.config.live_file
        age: float | None = None
        fresh = False
        try:
            st = path.stat()
            age = round(max(0.0, time.time() - st.st_mtime), 3)
            fresh = st.st_size > 0 and age <= LIVE_FRESH_SECONDS
        except OSError:
            pass
        paused = self.config.live_pause.exists()
        return {
            "fresh": fresh,
            "age_seconds": age,
            "paused": paused,
            "stalled": (not paused) and not fresh,
        }

    def stats(self) -> dict[str, Any]:
        data = self.store.stats()
        data.update(
            {
                "retention_cap": self.store.max_frames,
                "max_age_days": self.store.max_age_days,
                "uptime_seconds": round(time.time() - self.started_at, 3),
                "version": __version__,
                "live": self.live_status(),
                "cameras": {
                    key: {
                        "label": spec["label"],
                        "device": spec["device"],
                        "status": spec["status"],
                    }
                    for key, spec in self.camera_status().items()
                },
            }
        )
        return data


__all__ = ["CaptureError", "DeskCameraService"]
