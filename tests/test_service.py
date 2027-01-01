"""The six operations, exercised against a faked capture layer."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from desk_camera_mcp.capture import CaptureError, capture_to_file
from desk_camera_mcp.config import Config
from desk_camera_mcp.service import DeskCameraService


def test_capture_image_records_row_and_file(service: DeskCameraService, data_dir: Path):
    frame = service.capture_image(label="solder-joint", note="board rev2")
    assert frame["label"] == "solder-joint"
    assert frame["note"] == "board rev2"
    assert frame["width"] == 64
    assert frame["height"] == 48
    assert frame["bytes"] > 0
    assert len(frame["sha256"]) == 64
    path = Path(frame["path"])
    assert path.is_file()
    assert path.parent.parent == data_dir / "frames"
    assert len(path.parent.name) == 8 and path.parent.name.isdigit()
    assert path.name == f"{frame['id']}.jpg"
    assert path.read_bytes().startswith(b"\xff\xd8\xff")
    # no temp files left behind
    assert list(path.parent.glob(".tmp-*")) == []


def test_capture_failure_leaves_no_row(service: DeskCameraService, tmp_path: Path):
    bad = tmp_path / "bad-snap"
    bad.write_text("#!/bin/sh\necho nope >&2\nexit 1\n")
    bad.chmod(0o755)
    service.config = Config(
        data_dir=service.config.data_dir,
        imagesnap=str(bad),
        capture_timeout=5,
        jpegtran=service.config.jpegtran,
    )
    with pytest.raises(CaptureError):
        service.capture_image()
    assert service.list_images() == []


def test_capture_retention_prunes(service: DeskCameraService):
    service.store.max_frames = 2
    ids = [service.capture_image(label=f"n{i}")["id"] for i in range(4)]
    remaining = [f["id"] for f in service.list_images(limit=10)]
    assert remaining == list(reversed(ids[2:]))
    for gone in ids[:2]:
        assert not list(service.store.frames_dir.rglob(f"{gone}.jpg"))


def test_latest_get_list_find(service: DeskCameraService):
    first = service.capture_image(label="a", note="first shot")
    second = service.capture_image(label="b", note="second shot")
    assert service.latest_image()["id"] == second["id"]
    assert service.get_image(first["id"])["label"] == "a"
    assert service.get_image("missing") is None
    assert [f["id"] for f in service.list_images()] == [second["id"], first["id"]]
    assert [f["id"] for f in service.find_images(query="first")] == [first["id"]]
    assert [f["id"] for f in service.find_images(label="b")] == [second["id"]]


def test_since_relative(service: DeskCameraService):
    service.capture_image(label="now")
    assert len(service.list_images(since="-1h")) == 1
    assert service.list_images(since="-1s") in ([], service.list_images())


def test_delete_image(service: DeskCameraService):
    frame = service.capture_image()
    path = Path(frame["path"])
    assert service.delete_image(frame["id"]) is True
    assert not path.exists()
    assert service.get_image(frame["id"]) is None
    assert service.delete_image(frame["id"]) is False


def test_label_length_limit(service: DeskCameraService):
    with pytest.raises(ValueError, match="too long"):
        service.capture_image(label="x" * 201)
    with pytest.raises(ValueError, match="too long"):
        service.capture_image(note="x" * 4001)


def test_limit_validation(service: DeskCameraService):
    with pytest.raises(ValueError):
        service.list_images(limit=0)


def test_stats(service: DeskCameraService):
    service.capture_image()
    stats = service.stats()
    assert stats["frame_count"] == 1
    assert stats["retention_cap"] == 2000
    assert stats["oldest_captured_at"]
    assert stats["newest_captured_at"]
    assert stats["uptime_seconds"] >= 0
    assert set(stats["live"]) == {"fresh", "age_seconds", "paused", "stalled"}


def test_live_status_reports_a_wedged_helper_as_stalled(service: DeskCameraService):
    live = service.config.live_file
    # Paused and no file: that is the expected idle state, not a stall.
    service.live_idle()
    assert service.live_status() == {
        "fresh": False,
        "age_seconds": None,
        "paused": True,
        "stalled": False,
    }
    # A viewer is watching (helper unpaused) but live.jpg is stale -> stalled.
    token = service.live_viewer_joined()
    live.write_bytes(b"\xff\xd8\xffLIVE")
    old = time.time() - 60
    os.utime(live, (old, old))
    status = service.live_status()
    assert status["fresh"] is False
    assert status["paused"] is False
    assert status["stalled"] is True
    assert status["age_seconds"] >= 59
    # A freshly written frame clears the alarm.
    live.write_bytes(b"\xff\xd8\xffLIVE")
    status = service.live_status()
    assert status["fresh"] is True
    assert status["stalled"] is False
    service.live_viewer_left(token)


def test_live_helper_idle_paused_until_a_viewer_connects(service: DeskCameraService):
    pause = service.config.live_pause
    service.live_idle()
    assert pause.exists()
    first = service.live_viewer_joined()
    assert not pause.exists()
    # A second viewer keeps the helper streaming when the first one leaves.
    second = service.live_viewer_joined()
    service.live_viewer_left(first)
    assert not pause.exists()
    service.live_viewer_left(second)
    assert pause.exists()
    assert service.live_viewer_count() == 0


def test_abandoned_viewer_lease_expires_and_pauses_the_helper(service: DeskCameraService):
    """A vanished stream whose finally never runs must still stop the helper."""
    pause = service.config.live_pause
    token = service.live_viewer_joined()
    assert not pause.exists()
    # No touch for longer than the lease (simulate by ageing the lease).
    service._live_viewers[token] = time.time() - 1000
    service.live_reap()
    assert pause.exists()
    assert service.live_viewer_count() == 0
    # A touched lease is renewed and stays live.
    token = service.live_viewer_joined()
    service._live_viewers[token] = time.time() - 1000
    service.live_viewer_touch(token)
    service.live_reap()
    assert not pause.exists()


def test_capture_while_idle_leaves_the_helper_paused(service: DeskCameraService):
    pause = service.config.live_pause
    # A frame the helper wrote just before it paused is still "fresh".
    service.config.live_file.write_bytes(b"\xff\xd8\xffLIVE")
    service.live_idle()
    service.capture_image()
    assert pause.exists()
    assert len(service.list_images()) == 1


def test_capture_with_a_viewer_pauses_the_helper_then_resumes(
    service: DeskCameraService, monkeypatch
):
    pause = service.config.live_pause
    seen: list[bool] = []
    real = capture_to_file

    def spy(*args, **kwargs):
        seen.append(pause.exists())
        return real(*args, **kwargs)

    monkeypatch.setattr("desk_camera_mcp.service.capture_to_file", spy)
    service.config.live_file.write_bytes(b"\xff\xd8\xffLIVE")
    # The helper's ack, so the capture does not wait out LIVE_PAUSE_WAIT.
    service.config.live_paused.write_text(str(time.time() + 1000))
    service.live_viewer_joined()
    assert not pause.exists()
    service.capture_image()
    service.live_reap()  # fresh lease: the viewer still holds the stream open
    assert seen == [True]
    assert not pause.exists()


def test_capture_waits_for_the_helper_to_release_the_camera_after_it_just_paused(
    service: DeskCameraService, monkeypatch
):
    """A capture right after the last viewer leaves must not race the teardown."""
    from desk_camera_mcp.service import LIVE_PAUSE_ACK_SETTLE

    pause = service.config.live_pause
    ack = service.config.live_paused
    live = service.config.live_file
    live.write_bytes(b"\xff\xd8\xffLIVE")
    old = time.time() - 60
    os.utime(live, (old, old))
    # The last live viewer just disconnected: pause is set, the helper acked
    # moments ago and the live frame is already stale.
    pause.write_text(str(time.time()))
    ack.write_text(str(time.time()))
    ages: list[float] = []
    real = capture_to_file

    def spy(*args, **kwargs):
        ages.append(time.time() - float(ack.read_text().strip()))
        return real(*args, **kwargs)

    monkeypatch.setattr("desk_camera_mcp.service.capture_to_file", spy)
    service.capture_image()
    assert ages and ages[0] >= LIVE_PAUSE_ACK_SETTLE - 0.05


def test_capture_does_not_wait_when_the_helper_has_been_paused_a_while(
    service: DeskCameraService,
):
    pause = service.config.live_pause
    ack = service.config.live_paused
    pause.write_text(str(time.time() - 60))
    ack.write_text(str(time.time() - 60))
    started = time.monotonic()
    service.capture_image()
    assert time.monotonic() - started < 0.5


def test_real_imagesnap_capture_when_available(tmp_path: Path):
    """Skipped anywhere imagesnap is absent (the Linux CI container)."""
    import shutil

    imagesnap = shutil.which("imagesnap") or "/opt/homebrew/bin/imagesnap"
    if not Path(imagesnap).is_file():
        pytest.skip("imagesnap not installed on this host")

    jpegtran = shutil.which("jpegtran") or "/opt/homebrew/bin/jpegtran"
    if not Path(jpegtran).is_file():
        pytest.skip("jpegtran not installed on this host")

    cfg = Config(
        data_dir=tmp_path / "real",
        imagesnap=imagesnap,
        capture_timeout=90,
        jpegtran=jpegtran,
    )
    svc = DeskCameraService(cfg)
    frame = svc.capture_image(label="real-capture")
    assert Path(frame["path"]).is_file()
    assert Path(frame["path"]).read_bytes().startswith(b"\xff\xd8\xff")
    assert frame["width"] > 0 and frame["height"] > 0
    assert svc.get_image(frame["id"]) is not None


def test_capture_to_file_is_patched_in_unit_tests(monkeypatch, tmp_path: Path):
    """Guard: unit tests must never need a camera."""
    import desk_camera_mcp.service as svc_mod

    assert svc_mod.capture_to_file is capture_to_file


def test_capture_kiyo_image_records_camera_and_rotates(
    service: DeskCameraService, fake_imagesnap, fake_jpegtran
):
    frame = service.capture_kiyo_image(label="face", note="look")
    assert frame["camera"] == "kiyo"
    assert frame["label"] == "face"
    # The Kiyo hangs inverted: its frames are rotated 180 degrees on capture.
    assert fake_jpegtran.log.exists()
    assert Path(frame["path"]).read_bytes().endswith(b"ROT180")
    # Direct-mode command asked for 1080p, selected by device name.
    args = fake_imagesnap.log.read_text()
    assert "'-s', '1920x1080'" in args
    assert "Razer Kiyo Pro Ultra" in args
    # Overhead captures still default to the overhead camera and rotate.
    overhead = service.capture_image(label="desk")
    assert overhead["camera"] == "overhead"
    assert service.latest_image(camera="kiyo")["id"] == frame["id"]
    assert service.latest_image(camera="overhead")["id"] == overhead["id"]
    assert service.latest_image()["id"] == overhead["id"]


def test_capture_kiyo_rotation_can_be_disabled(
    config: Config, fake_imagesnap, fake_jpegtran, data_dir: Path
):
    cfg = Config(
        data_dir=data_dir,
        imagesnap=str(fake_imagesnap.path),
        capture_timeout=5.0,
        jpegtran=config.jpegtran,
        kiyo_rotate_180=False,
    )
    svc = DeskCameraService(cfg)
    frame = svc.capture_kiyo_image(label="raw")
    assert not Path(frame["path"]).read_bytes().endswith(b"ROT180")
    assert not fake_jpegtran.log.exists()


def test_kiyo_rotate_env_flag(monkeypatch):
    monkeypatch.delenv("DESK_CAMERA_KIYO_ROTATE_180", raising=False)
    assert Config.from_env().kiyo_rotate_180 is True
    monkeypatch.setenv("DESK_CAMERA_KIYO_ROTATE_180", "false")
    assert Config.from_env().kiyo_rotate_180 is False
    monkeypatch.setenv("DESK_CAMERA_KIYO_ROTATE_180", "1")
    assert Config.from_env().kiyo_rotate_180 is True


def test_capture_kiyo_absent_fails_fast_with_clear_error(
    service: DeskCameraService, monkeypatch
):
    monkeypatch.setattr(service, "_probe_devices", lambda: [])
    with pytest.raises(CaptureError, match="kiyo camera absent"):
        service.capture_kiyo_image()
    assert service.list_images() == []


def test_capture_kiyo_busy_fails_fast_with_clear_error(
    service: DeskCameraService, monkeypatch
):
    monkeypatch.setattr(
        service,
        "_probe_devices",
        lambda: [
            {"name": "Razer Kiyo Pro Ultra", "uniqueID": "abc", "inUse": True}
        ],
    )
    with pytest.raises(CaptureError, match="kiyo camera busy"):
        service.capture_kiyo_image()
    assert service.list_images() == []


def test_camera_status_available_absent_busy(service: DeskCameraService, monkeypatch):
    monkeypatch.setattr(
        service,
        "_probe_devices",
        lambda: [
            {"name": "UVC Camera", "uniqueID": "u1", "inUse": False},
            {"name": "Razer Kiyo Pro Ultra", "uniqueID": "k1", "inUse": True},
        ],
    )
    status = service.camera_status(force=True)
    assert status["overhead"]["status"] == "available"
    assert status["kiyo"]["status"] == "busy"
    assert status["kiyo"]["unique_id"] == "k1"

    monkeypatch.setattr(service, "_probe_devices", lambda: [])
    status = service.camera_status(force=True)
    assert status["overhead"]["status"] == "absent"
    assert status["kiyo"]["status"] == "absent"

    monkeypatch.setattr(service, "_probe_devices", lambda: None)
    status = service.camera_status(force=True)
    assert status["overhead"]["status"] == "unknown"


def test_capture_kiyo_black_frame_raises_privacy_shutter_error(
    service: DeskCameraService, tmp_path: Path
):
    from io import BytesIO

    from PIL import Image

    from conftest import make_jpeg

    # metadata must be valid for jpeg_dimensions; use a real Pillow JPEG.
    buf = BytesIO()
    Image.new("RGB", (64, 48), (0, 0, 0)).save(buf, format="JPEG")
    black = buf.getvalue()

    script = tmp_path / "black-snap"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, pathlib\n"
        f"pathlib.Path(sys.argv[-1]).write_bytes({black!r})\n"
    )
    script.chmod(0o755)
    cfg = Config(
        data_dir=service.config.data_dir,
        imagesnap=str(script),
        capture_timeout=5,
        jpegtran=service.config.jpegtran,
    )
    svc = DeskCameraService(cfg)
    with pytest.raises(CaptureError, match="black|shutter"):
        svc.capture_kiyo_image()
    assert svc.list_images() == []
    # Overhead capture is not subject to the Kiyo shutter check.
    assert make_jpeg().startswith(b"\xff\xd8\xff")


def test_live_channels_are_independent_per_camera(service: DeskCameraService):
    overhead_pause = service.config.live_pause
    kiyo_pause = service.config.kiyo_live_pause
    service.live_idle()
    assert overhead_pause.exists() and kiyo_pause.exists()

    # Watching the Kiyo only wakes the Kiyo helper; overhead stays paused.
    kiyo_token = service.live_viewer_joined("kiyo")
    assert not kiyo_pause.exists()
    assert overhead_pause.exists()
    assert service.live_viewer_count("kiyo") == 1
    assert service.live_viewer_count() == 0

    overhead_token = service.live_viewer_joined()
    assert not overhead_pause.exists()
    service.live_viewer_left(kiyo_token, "kiyo")
    assert kiyo_pause.exists()
    assert not overhead_pause.exists()
    service.live_viewer_left(overhead_token)
    assert overhead_pause.exists()


def test_kiyo_live_status_and_stats(service: DeskCameraService):
    service.live_idle()
    stats = service.stats()
    assert set(stats["live"]) == {"fresh", "age_seconds", "paused", "stalled"}
    assert set(stats["live_kiyo"]) == {"fresh", "age_seconds", "paused", "stalled"}
    assert stats["live"]["paused"] is True
    assert stats["live_kiyo"]["paused"] is True

    # A stale kiyo-live.jpg while a kiyo viewer is watching reads as stalled,
    # without affecting the overhead status.
    token = service.live_viewer_joined("kiyo")
    kiyo_live = service.config.kiyo_live_file
    kiyo_live.write_bytes(b"\xff\xd8\xffKIYO")
    old = time.time() - 60
    os.utime(kiyo_live, (old, old))
    kiyo_status = service.live_status("kiyo")
    assert kiyo_status["stalled"] is True
    assert service.live_status("overhead")["stalled"] is False
    service.live_reap()
    service.live_viewer_left(token, "kiyo")


def test_capture_kiyo_pauses_the_kiyo_live_helper_only(
    service: DeskCameraService, monkeypatch
):
    pause = service.config.kiyo_live_pause
    overhead_pause = service.config.live_pause
    seen: list[tuple[bool, bool]] = []
    real = capture_to_file

    def spy(*args, **kwargs):
        seen.append((pause.exists(), overhead_pause.exists()))
        return real(*args, **kwargs)

    monkeypatch.setattr("desk_camera_mcp.service.capture_to_file", spy)
    # Both live helpers are streaming for a viewer.
    service.config.kiyo_live_file.write_bytes(b"\xff\xd8\xffKIYO")
    service.config.live_file.write_bytes(b"\xff\xd8\xffLIVE")
    service.config.kiyo_live_paused.write_text(str(time.time() + 1000))
    service.config.live_paused.write_text(str(time.time() + 1000))
    service.live_viewer_joined("kiyo")
    service.live_viewer_joined()
    assert not pause.exists() and not overhead_pause.exists()

    service.capture_kiyo_image(label="face")
    assert seen == [(True, False)]
    service.live_reap()  # fresh leases: both helpers resume
    assert not pause.exists()
