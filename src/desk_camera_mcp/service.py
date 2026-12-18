"""The six desk-camera operations, independent of any MCP transport."""

from __future__ import annotations

import hashlib
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .capture import CaptureError, capture_to_file, resolve_launcher
from .config import Config
from .jpeg import jpeg_dimensions
from .store import Store, new_id
from .timeparse import format_utc, parse_since, parse_until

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

    # -- capture --------------------------------------------------------

    def capture_image(
        self, label: str | None = None, note: str | None = None
    ) -> dict[str, Any]:
        label = _check_text("label", label, MAX_LABEL_LEN)
        note = _check_text("note", note, MAX_NOTE_LEN)

        now = datetime.now(UTC)
        frame_id = new_id(now)
        captured_at = format_utc(now)
        final_path = self.store.frame_path(frame_id, captured_at)
        tmp_path = final_path.with_name(f".tmp-{frame_id}.jpg")

        try:
            capture_to_file(
                tmp_path,
                imagesnap=self.config.imagesnap,
                device=self.config.device,
                timeout=self.config.capture_timeout,
                launcher=self.launcher,
                request_path=self.config.capture_request,
                jpegtran=self.config.jpegtran,
            )
            data = tmp_path.read_bytes()
            width, height = jpeg_dimensions(data)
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
        )
        try:
            self.store.prune(now)
        except Exception:
            # Pruning must never fail a capture that already landed.
            pass
        return frame

    def preview_image(self) -> tuple[bytes, str]:
        """Capture a preview frame without storing it (the gallery live view).

        Returns ``(jpeg_bytes, captured_at)``. Uses the same capture lock and
        validation as a real capture, but writes to a scratch file outside the
        frames directory and never touches the database.
        """
        dest = self.config.data_dir / "preview.jpg"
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

    # -- reads ----------------------------------------------------------

    def latest_image(self) -> dict[str, Any] | None:
        return self.store.latest()

    def list_images(
        self,
        limit: int | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        return self.store.list_images(
            limit=_clamp_limit(limit),
            since=parse_since(since),
            until=parse_until(until),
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
    ) -> list[dict[str, Any]]:
        return self.store.find_images(
            label=label,
            query=query,
            since=parse_since(since),
            until=parse_until(until),
            limit=_clamp_limit(limit),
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

    def stats(self) -> dict[str, Any]:
        data = self.store.stats()
        data.update(
            {
                "retention_cap": self.store.max_frames,
                "max_age_days": self.store.max_age_days,
                "uptime_seconds": round(time.time() - self.started_at, 3),
                "version": __version__,
            }
        )
        return data


__all__ = ["CaptureError", "DeskCameraService"]
