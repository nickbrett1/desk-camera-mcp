"""Configuration read from the environment.

Every knob has a default that matches the design note, so the server can be
started with no environment at all on the Mac Studio.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_optional_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


@dataclass(frozen=True)
class Config:
    device: str = "UVC Camera"
    max_frames: int = 2000
    max_age_days: float | None = None
    host: str = "100.77.144.14"
    port: int = 8012
    data_dir: Path = Path.home() / ".local/share/desk-camera"
    imagesnap: str = "/opt/homebrew/bin/imagesnap"
    capture_timeout: float = 90.0
    # auto -> launchctl on macOS (TCC requires launchd to be the job parent),
    # direct elsewhere.
    capture_launcher: str = "auto"
    # Lossless JPEG 180-degree rotation applied to every capture (the desk
    # camera is mounted upside down). Empty string disables rotation.
    jpegtran: str = "/opt/homebrew/bin/jpegtran"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "desk-camera.db"

    @property
    def frames_dir(self) -> Path:
        return self.data_dir / "frames"

    @property
    def live_file(self) -> Path:
        """Latest JPEG frame from the persistent live-capture helper."""
        return Path(os.environ.get("DESK_CAMERA_LIVE_FILE") or self.data_dir / "live.jpg")

    @property
    def live_pause(self) -> Path:
        """Pause flag read by the live helper (stops its session, frees the camera)."""
        return self.data_dir / ".live-pause"

    @property
    def live_paused(self) -> Path:
        """Ack file the live helper writes (epoch seconds) once paused."""
        return self.data_dir / ".live-paused"

    @property
    def capture_request(self) -> Path:
        """File the launchctl capture helper reads its destination path from."""
        raw = os.environ.get("DESK_CAMERA_CAPTURE_REQUEST")
        if raw:
            return Path(raw).expanduser()
        return self.data_dir / ".capture-request"

    @classmethod
    def from_env(cls) -> Config:
        return cls(
            device=_env_str("DESK_CAMERA_DEVICE", "UVC Camera"),
            max_frames=_env_int("DESK_CAMERA_MAX_FRAMES", 2000),
            max_age_days=_env_optional_float("DESK_CAMERA_MAX_AGE_DAYS"),
            host=_env_str("DESK_CAMERA_HOST", "100.77.144.14"),
            port=_env_int("DESK_CAMERA_PORT", 8012),
            data_dir=Path(
                _env_str(
                    "DESK_CAMERA_DATA_DIR",
                    str(Path.home() / ".local/share/desk-camera"),
                )
            ).expanduser(),
            imagesnap=_env_str("DESK_CAMERA_IMAGESNAP", "/opt/homebrew/bin/imagesnap"),
            capture_timeout=float(_env_int("DESK_CAMERA_CAPTURE_TIMEOUT", 90)),
            capture_launcher=_env_str("DESK_CAMERA_CAPTURE_LAUNCHER", "auto"),
            jpegtran=os.environ.get(
                "DESK_CAMERA_JPEGTRAN", "/opt/homebrew/bin/jpegtran"
            ),
        )
