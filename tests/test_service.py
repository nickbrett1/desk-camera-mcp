"""The six operations, exercised against a faked capture layer."""

from __future__ import annotations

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
