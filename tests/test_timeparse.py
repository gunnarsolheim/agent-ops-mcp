from datetime import datetime, timezone

import pytest

from agent_ops.timeparse import parse_deadline


def test_none_is_open_ended():
    assert parse_deadline(None) is None
    assert parse_deadline("") is None


def test_relative_minutes_and_hours():
    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    epoch, iso = parse_deadline("+45m", now=now)
    assert epoch == (now.timestamp() + 45 * 60)
    epoch, iso = parse_deadline("+2h", now=now)
    assert epoch == (now.timestamp() + 2 * 3600)


def test_a_bare_duration_means_plus(now=datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)):
    """DOGFOOD snag 9: `--until 15m` was refused and two sessions typed it first (09-30, 10-08)."""
    assert parse_deadline("15m", now=now) == parse_deadline("+15m", now=now)
    assert parse_deadline("2h", now=now) == parse_deadline("+2h", now=now)
    with pytest.raises(ValueError):
        parse_deadline("15", now=now)          # a unit is still required


def test_clock_rolls_to_tomorrow_if_passed():
    now = datetime(2026, 9, 24, 23, 50, tzinfo=timezone.utc)
    epoch, iso = parse_deadline("00:20", now=now)
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    assert dt.day == 25 and dt.hour == 0 and dt.minute == 20


def test_clock_today_if_still_ahead():
    now = datetime(2026, 9, 24, 6, 0, tzinfo=timezone.utc)
    epoch, iso = parse_deadline("07:30", now=now)
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    assert dt.day == 24 and dt.hour == 7 and dt.minute == 30


def test_malformed_refuses():
    with pytest.raises(ValueError):
        parse_deadline("not-a-time")
    with pytest.raises(ValueError):
        parse_deadline("25:99")


# --- parse_since: journal --since, the backwards twin (2026-10-08 review) ---
from datetime import datetime, timezone, timedelta  # noqa: E402

from agent_ops.timeparse import parse_since  # noqa: E402

_NOW = datetime(2026, 10, 8, 8, 0, tzinfo=timezone.utc)


def test_since_relative_points_backwards():
    assert parse_since("2h", now=_NOW) == (_NOW - timedelta(hours=2)).isoformat()
    assert parse_since("+45m", now=_NOW) == (_NOW - timedelta(minutes=45)).isoformat()


def test_since_clock_is_today_or_yesterday():
    assert parse_since("06:30", now=_NOW) == "2026-10-08T06:30:00+00:00"
    assert parse_since("09:00", now=_NOW) == "2026-10-07T09:00:00+00:00"


def test_since_iso_and_empty():
    assert parse_since("2026-10-08T06:00", now=_NOW) == "2026-10-08T06:00:00+00:00"
    assert parse_since("", now=_NOW) is None
    assert parse_since(None, now=_NOW) is None


def test_since_refuses_junk_instead_of_string_comparing():
    import pytest
    for bad in ("3 hours", "yesterday", "1hour", "10mm"):
        with pytest.raises(ValueError):
            parse_since(bad, now=_NOW)
