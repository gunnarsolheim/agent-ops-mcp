"""Deadline parsing: the same grammar as lock.sh's deadline_epoch().

Accepts:
  None / ""      -> open-ended (no deadline)
  "+45m" / "+2h" -> that far from now (a bare "45m" / "2h" means the same;
                    DOGFOOD snag 9, hit by two sessions)
  "HH:MM"        -> today at that UTC time, rolled to tomorrow if already past
  full ISO 8601  -> parsed directly (e.g. "2026-09-25T07:30:00+00:00")

Returns (epoch_seconds, iso_string) or raises ValueError with a message
meant to be shown verbatim to the caller — malformed input REFUSES, it
never silently degrades to "no deadline" (the 2026-09-16 lesson).
A deadline that is not in the future also refuses: the claim would be born
EXPIRED. So does one too far away to represent (it used to escape as an
OverflowError, not a ValueError; review 2026-09-30).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

_RELATIVE = re.compile(r"^\+?(\d+)([mMhH])$")
_CLOCK = re.compile(r"^([0-9]{2}):([0-9]{2})$")
_RELATIVE_SINCE = re.compile(r"^\+?(\d+)([mMhHdD])$")   # --since also takes days (report: 30d)


def parse_deadline(value: str | None, *, now: datetime | None = None) -> tuple[float, str] | None:
    if value is None or value == "":
        return None
    now = now or datetime.now(timezone.utc)

    m = _RELATIVE.match(value)
    if m:
        amount, unit = int(m.group(1)), m.group(2).lower()
        try:
            delta = timedelta(minutes=amount) if unit == "m" else timedelta(hours=amount)
            dt = now + delta
        except OverflowError:
            raise ValueError(f"'{value}' is too far in the future.") from None
        return _future(value, dt, now)

    m = _CLOCK.match(value)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"'{value}' is not a valid HH:MM.")
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt.timestamp(), dt.isoformat()

    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    else:
        return _future(value, dt, now)

    raise ValueError(
        f"'{value}' not understood. Use HH:MM (UTC), 45m / 2h (a leading + is optional), or full ISO 8601."
    )


def parse_since(value: str | None, *, now: datetime | None = None) -> str | None:
    """A lower bound for `journal --since`: the same grammar, pointing BACKWARDS.

    "45m" / "2h" / "+2h" -> that long ago; "HH:MM" -> today at that UTC time
    (yesterday if still ahead); full ISO 8601 -> as given. Returns an ISO
    string comparable to the journal's `at` column, or None for no bound.
    Anything else REFUSES. Before 2026-10-08 the value went straight into
    `at >= ?` as a string: "1h" returned every row, "3h" returned none.
    """
    if value is None or value == "":
        return None
    now = now or datetime.now(timezone.utc)
    m = _RELATIVE_SINCE.match(value)
    if m:
        amount, unit = int(m.group(1)), m.group(2).lower()
        try:
            dt = now - {"m": timedelta(minutes=amount), "h": timedelta(hours=amount), "d": timedelta(days=amount)}[unit]
        except OverflowError:
            raise ValueError(f"'{value}' is too far in the past.") from None
        return dt.isoformat()
    m = _CLOCK.match(value)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError(f"'{value}' is not a valid HH:MM.")
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt > now:
            dt -= timedelta(days=1)
        return dt.isoformat()
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"--since '{value}' not understood. Use 45m / 2h / 30d (that long ago), HH:MM (UTC), or full ISO 8601."
        ) from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _future(value: str, dt: datetime, now: datetime) -> tuple[float, str]:
    if dt <= now:
        raise ValueError(f"'{value}' is not in the future ({dt.isoformat()}); the claim would start EXPIRED.")
    return dt.timestamp(), dt.isoformat()
