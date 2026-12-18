"""Shared fixtures: a tiny valid JPEG and a temp store/service."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from desk_camera_mcp.config import Config
from desk_camera_mcp.service import DeskCameraService


def make_jpeg(width: int = 64, height: int = 48, payload: bytes = b"") -> bytes:
    """Build the smallest byte string our validator accepts as a JPEG."""
    sof = (
        b"\xff\xc0"
        + struct.pack(">H", 17)
        + bytes([8])
        + struct.pack(">HH", height, width)
        + bytes([3, 1, 0x22, 0, 2, 0x11, 1, 3, 0x11, 1])
    )
    return b"\xff\xd8\xff" + sof + payload + b"\xff\xd9"


class FakeImagesnap:
    """Writes a valid JPEG when the fake imagesnap binary is called."""

    def __init__(self, script_dir: Path, jpeg: bytes) -> None:
        self.path = script_dir / "fake-imagesnap"
        self.log = script_dir / "fake-imagesnap.args"
        self.jpeg = jpeg
        self.path.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, pathlib\n"
            "args = sys.argv[1:]\n"
            f"pathlib.Path({str(self.log)!r}).write_text(repr(args))\n"
            "dest = pathlib.Path(args[-1])\n"
            f"dest.write_bytes({self.jpeg!r})\n"
        )
        self.path.chmod(0o755)


class FakeJpegtran:
    """Stands in for jpegtran: records its args and appends a marker."""

    def __init__(self, script_dir: Path) -> None:
        self.path = script_dir / "fake-jpegtran"
        self.log = script_dir / "fake-jpegtran.args"
        self.path.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, pathlib\n"
            "args = sys.argv[1:]\n"
            f"pathlib.Path({str(self.log)!r}).write_text(repr(args))\n"
            "out = pathlib.Path(args[args.index('-outfile') + 1])\n"
            "src = pathlib.Path(args[-1])\n"
            "out.write_bytes(src.read_bytes() + b'ROT180')\n"
        )
        self.path.chmod(0o755)


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"


@pytest.fixture
def fake_jpegtran(tmp_path: Path) -> FakeJpegtran:
    return FakeJpegtran(tmp_path)


@pytest.fixture
def config(data_dir: Path, tmp_path: Path, fake_jpegtran: FakeJpegtran) -> Config:
    return Config(
        data_dir=data_dir,
        imagesnap=str(tmp_path / "fake-imagesnap"),
        capture_timeout=5.0,
        jpegtran=str(fake_jpegtran.path),
    )


@pytest.fixture
def fake_imagesnap(config: Config, tmp_path: Path) -> FakeImagesnap:
    return FakeImagesnap(tmp_path, make_jpeg())


@pytest.fixture
def service(config: Config, fake_imagesnap: FakeImagesnap) -> DeskCameraService:
    config = Config(
        data_dir=config.data_dir,
        imagesnap=str(fake_imagesnap.path),
        capture_timeout=config.capture_timeout,
        max_frames=2000,
        jpegtran=config.jpegtran,
    )
    return DeskCameraService(config)
