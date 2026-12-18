from datetime import UTC, datetime, timedelta

import pytest

from desk_camera_mcp.timeparse import parse_since, parse_timestamp, parse_until


def test_date_only_since_is_midnight_utc():
    assert parse_since("2026-12-17") == "2026-12-17T00:00:00.000000+00:00"


def test_date_only_until_is_end_of_day():
    assert parse_until("2026-12-17") == "2026-12-17T23:59:59.999999+00:00"


def test_iso_datetime():
    assert parse_since("2026-12-17T14:03:00Z") == "2026-12-17T14:03:00.000000+00:00"
    assert parse_since("2026-12-17T14:03:00+02:00") == "2026-12-17T12:03:00.000000+00:00"


def test_naive_datetime_is_utc():
    assert parse_since("2026-12-17T14:03:00") == "2026-12-17T14:03:00.000000+00:00"


def test_relative_since():
    before = datetime.now(UTC) - timedelta(hours=2)
    got = datetime.fromisoformat(parse_since("-2h"))
    after = datetime.now(UTC) - timedelta(hours=2)
    assert before - timedelta(seconds=2) <= got <= after + timedelta(seconds=2)


@pytest.mark.parametrize(
    "expr,seconds",
    [("-30m", 1800), ("-7d", 7 * 86400), ("-90s", 90), ("-1w", 7 * 86400)],
)
def test_relative_units(expr, seconds):
    got = datetime.fromisoformat(parse_since(expr))
    expected = datetime.now(UTC) - timedelta(seconds=seconds)
    assert abs((got - expected).total_seconds()) < 5


@pytest.mark.parametrize("bad", ["", "yesterday", "last week", "2026-13-40", "-2q"])
def test_invalid_raises(bad):
    with pytest.raises(ValueError):
        parse_timestamp(bad)


def test_none_passthrough():
    assert parse_since(None) is None
    assert parse_until(None) is None
