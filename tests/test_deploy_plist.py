"""Guards for the LaunchAgent plist (the launchd PATH trap bites here)."""

from __future__ import annotations

import plistlib
from pathlib import Path

PLIST = Path(__file__).resolve().parent.parent / "deploy" / "com.nick.desk-camera-mcp.plist"


def _load() -> dict:
    with PLIST.open("rb") as f:
        return plistlib.load(f)


def test_plist_is_valid_and_labelled():
    data = _load()
    assert data["Label"] == "com.nick.desk-camera-mcp"
    assert data["RunAtLoad"] is True
    assert data["KeepAlive"] is True


def test_argv0_is_an_absolute_path():
    # The launcher is the fetch-launch script (absolute path); the venv-python
    # variant is documented in deploy/README.md. Either way: never bare.
    args = _load()["ProgramArguments"]
    assert args[0].startswith("/")
    assert args[0].endswith(("fetch-launch.sh", "/python"))


def test_path_includes_homebrew_and_logs_are_in_data_dir():
    data = _load()
    assert "/opt/homebrew/bin" in data["EnvironmentVariables"]["PATH"]
    assert data["StandardOutPath"].endswith("/.local/share/desk-camera/stdout.log")
    assert data["StandardErrorPath"].endswith("/.local/share/desk-camera/stderr.log")


def test_binds_tailnet_ip_only():
    env = _load()["EnvironmentVariables"]
    assert env["DESK_CAMERA_HOST"] == "100.77.144.14"
    assert env["DESK_CAMERA_DEVICE"] == "UVC Camera"
    assert env["DESK_CAMERA_CAPTURE_TIMEOUT"] == "90"


KIYO_PLIST = (
    Path(__file__).resolve().parent.parent
    / "deploy"
    / "com.nick.desk-camera-capture-kiyo.plist"
)


def test_kiyo_capture_plist_selects_device_by_name_at_1080p():
    with KIYO_PLIST.open("rb") as f:
        data = plistlib.load(f)
    assert data["Label"] == "com.nick.desk-camera-capture-kiyo"
    script = data["ProgramArguments"][2]
    assert "-d" in script and "DESK_CAMERA_KIYO_DEVICE" in script
    assert "-s 1920x1080" in script
    assert data["EnvironmentVariables"]["DESK_CAMERA_KIYO_DEVICE"] == (
        "Razer Kiyo Pro Ultra"
    )
    # never a device index
    assert "-i" not in script
    assert data["RunAtLoad"] is False


KIYO_LIVE_PLIST = (
    Path(__file__).resolve().parent.parent
    / "deploy"
    / "com.nick.desk-camera-live-kiyo.plist"
)


def test_kiyo_live_plist_runs_the_shared_binary_for_the_kiyo_at_1080p():
    with KIYO_LIVE_PLIST.open("rb") as f:
        data = plistlib.load(f)
    assert data["Label"] == "com.nick.desk-camera-live-kiyo"
    args = data["ProgramArguments"]
    # Same TCC-granted binary as the overhead helper, in live mode.
    assert args[0].endswith("/.local/share/desk-camera/bin/deskcam-capture")
    assert args[1] == "live"
    assert args[args.index("-d") + 1] == "Razer Kiyo Pro Ultra"
    assert args[args.index("-o") + 1].endswith("/kiyo-live.jpg")
    assert args[args.index("-p") + 1].endswith("/.kiyo-live-pause")
    assert args[args.index("-a") + 1].endswith("/.kiyo-live-paused")
    assert args[args.index("-s") + 1] == "1920x1080"
    assert data["RunAtLoad"] is True
    assert data["KeepAlive"] is True
    assert data["StandardErrorPath"].endswith("/kiyo-live-stderr.log")
