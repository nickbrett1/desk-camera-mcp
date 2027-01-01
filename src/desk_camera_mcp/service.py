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


# The cameras with a persistent live-view helper, each with its own output
# file and pause/ack handshake files. The first is the default for the
# single-camera live_* methods (kept call-compatible with earlier callers).
LIVE_CAMERAS = ("overhead", "kiyo")


class _LiveChannel:
    """Per-camera live-viewer leases and capture-in-flight counter."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.viewers: dict[int, float] = {}
        self.seq = 0
        self.captures = 0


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
        # State behind each live helper's pause flag: the helper streams only
        # while an MJPEG viewer is connected (and never during a capture), so
        # an unwatched camera session does not burn CPU. See _apply_live_pause.
        # Viewers hold leases (token -> last touch) rather than relying on a
        # stream generator's finally: a client disconnect need not close the
        # generator, so an untouched lease expires instead. Each camera has
        # its own channel (overhead + Kiyo), so a viewer of one never keeps
        # the other camera awake.
        self._live_channels: dict[str, _LiveChannel] = {
            camera: _LiveChannel() for camera in LIVE_CAMERAS
        }
        self._live_reaper: threading.Thread | None = None
        self._status_lock = threading.Lock()
        self._status_cache: tuple[float, dict[str, Any]] | None = None

    # -- live preview ---------------------------------------------------

    @property
    def _live_viewers(self) -> dict[int, float]:
        """Overhead-camera viewer leases (kept for older callers/tests)."""
        return self._live_channels[DEFAULT_CAMERA].viewers

    def _channel(self, camera: str) -> _LiveChannel:
        try:
            return self._live_channels[camera]
        except KeyError:
            raise ValueError(
                f"unknown camera {camera!r} (expected one of {LIVE_CAMERAS})"
            ) from None

    def _live_paths(self, camera: str) -> tuple[Path, Path, Path]:
        """(frame file, pause flag, pause ack) for a camera's live helper."""
        if camera == "kiyo":
            return (
                self.config.kiyo_live_file,
                self.config.kiyo_live_pause,
                self.config.kiyo_live_paused,
            )
        return self.config.live_file, self.config.live_pause, self.config.live_paused

    def live_file(self, camera: str = DEFAULT_CAMERA) -> Path:
        """Path of a camera's live-helper JPEG output."""
        return self._live_paths(camera)[0]

    def live_frame(self, camera: str = DEFAULT_CAMERA) -> tuple[bytes, str] | None:
        """Newest JPEG from the persistent live helper, if it is running/fresh."""
        path = self._live_paths(camera)[0]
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

    def _apply_live_pause(self, camera: str, now: float | None = None) -> None:
        """Bring a live helper's pause flag in line with viewers/captures.

        The helper streams only while there is something to serve: at least
        one live viewer (``live_viewer_joined``/``live_viewer_left``) and no
        capture in flight. Otherwise the pause flag stays set, the helper
        stops its capture session (freeing the camera, ~0 CPU) and still
        captures work because the device is already free.

        Caller must hold the camera channel's lock. A missing helper (e.g.
        Linux tests) simply never reads the flag; writing it is harmless.
        """
        channel = self._channel(camera)
        now = time.time() if now is None else now
        for token, last in list(channel.viewers.items()):
            if now - last > LIVE_VIEWER_LEASE_SECONDS:
                del channel.viewers[token]
        pause = self._live_paths(camera)[1]
        want_pause = not channel.viewers or channel.captures > 0
        try:
            if want_pause:
                pause.parent.mkdir(parents=True, exist_ok=True)
                if not pause.exists():
                    pause.write_text(str(now))
            elif pause.exists():
                pause.unlink(missing_ok=True)
        except OSError:
            pass

    def live_idle(self, camera: str | None = None) -> None:
        """Start in the paused state: nobody is watching yet.

        With no camera argument every camera's live helper is paused.
        """
        targets = LIVE_CAMERAS if camera is None else (camera,)
        for cam in targets:
            channel = self._channel(cam)
            with channel.lock:
                self._apply_live_pause(cam)

    def live_viewer_joined(self, camera: str = DEFAULT_CAMERA) -> int:
        """A live viewer (MJPEG stream) connected: let the helper stream.

        Returns the viewer's lease token; touch it as frames are served and
        release it with ``live_viewer_left`` when the stream ends.
        """
        channel = self._channel(camera)
        with channel.lock:
            channel.seq += 1
            token = channel.seq
            channel.viewers[token] = time.time()
            self._apply_live_pause(camera)
            return token

    def live_viewer_touch(self, token: int, camera: str = DEFAULT_CAMERA) -> None:
        """The viewer is still consuming frames: renew its lease."""
        channel = self._channel(camera)
        with channel.lock:
            if token in channel.viewers:
                channel.viewers[token] = time.time()

    def live_viewer_left(self, token: int, camera: str = DEFAULT_CAMERA) -> None:
        """A live viewer disconnected: pause the helper if it was the last."""
        channel = self._channel(camera)
        with channel.lock:
            channel.viewers.pop(token, None)
            self._apply_live_pause(camera)

    def live_reap(self, camera: str | None = None) -> None:
        """Drop expired viewer leases and re-apply the pause flags.

        Called periodically (``start_live_reaper``) so a viewer whose stream
        vanished without the generator's finally running still stops the
        helper once its lease goes untouched.
        """
        targets = LIVE_CAMERAS if camera is None else (camera,)
        for cam in targets:
            channel = self._channel(cam)
            with channel.lock:
                self._apply_live_pause(cam)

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

    def live_viewer_count(self, camera: str = DEFAULT_CAMERA) -> int:
        channel = self._channel(camera)
        with channel.lock:
            self._apply_live_pause(camera)
            return len(channel.viewers)

    @contextmanager
    def _live_paused(self, camera: str = DEFAULT_CAMERA) -> Iterator[None]:
        """Ask a live helper to release its camera for the duration of a capture.

        The pause flag is held by the viewer/capture state machine
        (``_apply_live_pause``): a capture with a live viewer pauses the
        helper and waits for its ack; an idle-paused helper is already paused
        so there is nothing to wait for, and the flag is not released when the
        capture ends unless a viewer is keeping it open.
        """
        _file, pause, ack = self._live_paths(camera)
        channel = self._channel(camera)
        with _LIVE_PAUSE_LOCK:
            started = time.time()
            with channel.lock:
                was_paused = pause.exists()
                streaming_and_unpaused = (
                    not was_paused and self.live_frame(camera) is not None
                )
                channel.captures += 1
                self._apply_live_pause(camera, started)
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
                with channel.lock:
                    channel.captures -= 1
                    self._apply_live_pause(camera)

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
        device = self.config.kiyo_device
        # Pause the Kiyo live helper before probing: the helper holds the
        # camera open while a viewer is watching, which would otherwise make
        # the status probe report "busy" against ourselves.
        with self._live_paused("kiyo"):
            status = self.camera_status(force=True)["kiyo"]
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
                # The Kiyo live helper is already paused by the surrounding
                # _live_paused("kiyo") context.
                pause_live=False,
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

    def live_status(self, camera: str = DEFAULT_CAMERA) -> dict[str, Any]:
        """Health of a live-capture helper as seen from the server.

        ``stalled`` is the interesting flag: the helper is not paused (so it
        is supposed to be streaming) yet its live JPEG is missing or older
        than ``LIVE_FRESH_SECONDS`` — i.e. the session wedged.
        """
        path, pause, _ack = self._live_paths(camera)
        age: float | None = None
        fresh = False
        try:
            st = path.stat()
            age = round(max(0.0, time.time() - st.st_mtime), 3)
            fresh = st.st_size > 0 and age <= LIVE_FRESH_SECONDS
        except OSError:
            pass
        paused = pause.exists()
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
                "live": self.live_status("overhead"),
                "live_kiyo": self.live_status("kiyo"),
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
