"""Capture layer tests — the camera is faked with a script on PATH."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from conftest import make_jpeg
from desk_camera_mcp.capture import (
    CaptureError,
    build_command,
    capture_to_file,
    imagesnap_available,
)


def test_build_command_uses_device_name_not_index(tmp_path: Path):
    cmd = build_command("/opt/homebrew/bin/imagesnap", "UVC Camera", tmp_path / "x.jpg")
    assert cmd == [
        "/opt/homebrew/bin/imagesnap",
        "-d",
        "UVC Camera",
        "-w",
        "1",
        str(tmp_path / "x.jpg"),
    ]
    assert "0" not in cmd


def test_fake_imagesnap_capture(tmp_path: Path, fake_imagesnap):
    dest = tmp_path / "out.jpg"
    capture_to_file(
        dest, imagesnap=str(fake_imagesnap.path), device="UVC Camera", timeout=5
    )
    assert dest.read_bytes().startswith(b"\xff\xd8\xff")
    args = fake_imagesnap.log.read_text()
    assert "'-d', 'UVC Camera', '-w', '1'" in args


def test_garbage_output_rejected(tmp_path: Path):
    script = tmp_path / "garbage-snap"
    script.write_text("#!/bin/sh\nprintf 'not a jpeg' > \"$5\"\n")
    script.chmod(0o755)
    with pytest.raises(CaptureError, match="not a valid JPEG"):
        capture_to_file(
            tmp_path / "out.jpg", imagesnap=str(script), device="UVC Camera", timeout=5
        )
    assert not (tmp_path / "out.jpg").exists()


def test_zero_byte_output_rejected(tmp_path: Path):
    script = tmp_path / "empty-snap"
    script.write_text("#!/bin/sh\n: > \"$5\"\n")
    script.chmod(0o755)
    with pytest.raises(CaptureError):
        capture_to_file(
            tmp_path / "out.jpg", imagesnap=str(script), device="UVC Camera", timeout=5
        )


def test_nonzero_exit_rejected(tmp_path: Path):
    script = tmp_path / "fail-snap"
    script.write_text("#!/bin/sh\necho boom >&2\nexit 3\n")
    script.chmod(0o755)
    with pytest.raises(CaptureError, match="exited 3"):
        capture_to_file(
            tmp_path / "out.jpg", imagesnap=str(script), device="UVC Camera", timeout=5
        )


def test_timeout_enforced(tmp_path: Path):
    script = tmp_path / "slow-snap"
    script.write_text("#!/bin/sh\nsleep 10\n")
    script.chmod(0o755)
    with pytest.raises(CaptureError, match="timed out"):
        capture_to_file(
            tmp_path / "out.jpg", imagesnap=str(script), device="UVC Camera", timeout=0.5
        )


def test_missing_binary(tmp_path: Path):
    with pytest.raises(CaptureError, match="not found"):
        capture_to_file(
            tmp_path / "out.jpg",
            imagesnap=str(tmp_path / "no-such-binary"),
            device="UVC Camera",
            timeout=5,
        )


def test_imagesnap_available(tmp_path: Path):
    assert imagesnap_available("/opt/homebrew/bin/imagesnap") in (True, False)
    fake = tmp_path / "img"
    fake.write_text("#!/bin/sh\n")
    assert imagesnap_available(str(fake)) is True
    assert imagesnap_available(str(tmp_path / "nope")) is False


def test_parallel_captures_are_serialised(tmp_path: Path):
    """Two concurrent captures must not overlap inside imagesnap."""
    marker = tmp_path / "overlap"
    log = tmp_path / "runs.log"
    script = tmp_path / "lock-snap"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys, time, pathlib\n"
        f"marker = pathlib.Path({str(marker)!r}); log = pathlib.Path({str(log)!r})\n"
        "if marker.exists():\n"
        "    print('OVERLAP', file=sys.stderr); sys.exit(9)\n"
        "marker.write_text('x')\n"
        "time.sleep(0.3)\n"
        "marker.unlink()\n"
        "pathlib.Path(sys.argv[-1]).write_bytes(\n"
        f"    {make_jpeg()!r}\n"
        ")\n"
        "with log.open('a') as f: f.write('run\\n')\n"
    )
    script.chmod(0o755)
    import threading

    errors: list[Exception] = []

    def run(i: int) -> None:
        try:
            capture_to_file(
                tmp_path / f"out{i}.jpg",
                imagesnap=str(script),
                device="UVC Camera",
                timeout=10,
            )
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert log.read_text().count("run") == 3


def test_resolve_launcher():
    from desk_camera_mcp.capture import resolve_launcher

    assert resolve_launcher("auto", platform="darwin") == "launchctl"
    assert resolve_launcher("auto", platform="linux") == "direct"
    assert resolve_launcher("launchctl", platform="linux") == "launchctl"
    assert resolve_launcher("direct", platform="darwin") == "direct"
    with pytest.raises(ValueError):
        resolve_launcher("bogus", platform="linux")


def test_launchctl_launcher_submits_job(monkeypatch, tmp_path: Path):
    """launchctl mode submits imagesnap to launchd as the job process."""
    import desk_camera_mcp.capture as cap

    calls: list[list[str]] = []
    state = {"submitted": False, "dest": tmp_path / "out.jpg"}

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[0] == "/bin/launchctl" and cmd[1] == "submit":
            state["submitted"] = True
            state["dest"].write_bytes(make_jpeg())
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == "/bin/launchctl" and cmd[1] == "list":
            return subprocess.CompletedProcess(
                cmd, 0, '{\n\t"LastExitStatus" = 0;\n\t"Label" = "x";\n}', ""
            )
        raise AssertionError(f"unexpected command {cmd}")

    monkeypatch.setattr(cap.subprocess, "run", fake_run)
    dest = tmp_path / "out.jpg"
    cap.capture_to_file(
        dest,
        imagesnap="/opt/homebrew/bin/imagesnap",
        device="UVC Camera",
        timeout=5,
        launcher="launchctl",
    )
    assert dest.read_bytes().startswith(b"\xff\xd8\xff")
    submit = next(c for c in calls if c[:2] == ["/bin/launchctl", "submit"])
    assert submit[submit.index("--") + 1 :] == [
        "/opt/homebrew/bin/imagesnap",
        "-d",
        "UVC Camera",
        "-w",
        "1",
        str(dest),
    ]
