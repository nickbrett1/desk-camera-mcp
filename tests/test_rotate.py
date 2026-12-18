"""Lossless 180-degree rotation via jpegtran (faked in unit tests)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from desk_camera_mcp.rotate import RotateError, resolve_jpegtran, rotate_180_in_place


def test_resolve_jpegtran_existing_path(fake_jpegtran):
    assert resolve_jpegtran(str(fake_jpegtran.path)) == str(fake_jpegtran.path)


def test_resolve_jpegtran_missing_raises(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RotateError):
        resolve_jpegtran(str(tmp_path / "no-such-jpegtran"))


def test_rotate_180_in_place_uses_jpegtran_and_replaces_file(fake_jpegtran, tmp_path):
    path = tmp_path / "frame.jpg"
    path.write_bytes(b"\xff\xd8\xffORIGINAL\xff\xd9")
    rotate_180_in_place(path, jpegtran=str(fake_jpegtran.path))
    assert path.read_bytes() == b"\xff\xd8\xffORIGINAL\xff\xd9ROT180"
    assert not list(tmp_path.glob("*.rot"))
    args = ast.literal_eval(fake_jpegtran.log.read_text())
    assert args[:5] == ["-rotate", "180", "-copy", "all", "-outfile"]


def test_rotate_failure_raises_and_cleans_up(tmp_path):
    bad = tmp_path / "bad-jpegtran"
    bad.write_text("#!/bin/sh\necho boom >&2\nexit 2\n")
    bad.chmod(0o755)
    path = tmp_path / "frame.jpg"
    path.write_bytes(b"\xff\xd8\xffDATA\xff\xd9")
    with pytest.raises(RotateError):
        rotate_180_in_place(path, jpegtran=str(bad))
    assert not list(tmp_path.glob("*.rot"))
    # original is untouched when rotation fails
    assert path.read_bytes() == b"\xff\xd8\xffDATA\xff\xd9"


def test_service_capture_applies_rotation(service, fake_jpegtran):
    frame = service.capture_image(label="rotated")
    data = Path(frame["path"]).read_bytes()
    assert data.endswith(b"ROT180")
    assert data.startswith(b"\xff\xd8\xff")
    # preview is rotated too, and neither stores a frame row for previews
    before = len(service.list_images())
    preview, _ = service.preview_image()
    assert preview.endswith(b"ROT180")
    assert len(service.list_images()) == before
