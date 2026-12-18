import pytest

from conftest import make_jpeg
from desk_camera_mcp.jpeg import InvalidJpegError, is_jpeg_bytes, jpeg_dimensions


def test_valid_jpeg_dimensions():
    data = make_jpeg(1920, 1080)
    assert is_jpeg_bytes(data)
    assert jpeg_dimensions(data) == (1920, 1080)


@pytest.mark.parametrize(
    "garbage",
    [b"", b"not a jpeg", b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n" + b"\x00" * 32],
)
def test_garbage_rejected(garbage):
    with pytest.raises(InvalidJpegError):
        jpeg_dimensions(garbage)


def test_truncated_sof_rejected():
    data = make_jpeg()[:8]
    with pytest.raises(InvalidJpegError):
        jpeg_dimensions(data)


def test_non_positive_dimensions_rejected():
    with pytest.raises(InvalidJpegError):
        jpeg_dimensions(make_jpeg(0, 0))
