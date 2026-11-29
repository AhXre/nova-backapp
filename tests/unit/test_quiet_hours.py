from dataclasses import FrozenInstanceError
from datetime import UTC, datetime

import pytest

from nova.domain.settings.value_objects import QuietHours, Timezone
from nova.domain.shared.errors import ValidationError


def test_quiet_hours_daytime_range_in_user_timezone() -> None:
    quiet = QuietHours("09:00", "11:00")
    timezone = Timezone("America/Mexico_City")

    # 15:30 UTC is 09:30 local (UTC-6 in November).
    assert quiet.contains(datetime(2026, 11, 29, 15, 30, tzinfo=UTC), timezone) is True
    # The window start is inclusive and the end exclusive.
    assert quiet.contains(datetime(2026, 11, 29, 15, 0, tzinfo=UTC), timezone) is True
    assert quiet.contains(datetime(2026, 11, 29, 17, 0, tzinfo=UTC), timezone) is False
    assert quiet.contains(datetime(2026, 11, 29, 14, 59, tzinfo=UTC), timezone) is False


def test_quiet_hours_overnight_range_crosses_midnight() -> None:
    quiet = QuietHours("22:00", "07:00")
    timezone = Timezone("America/Mexico_City")

    # 05:30 UTC on the 29th is 23:30 local on the 28th.
    assert quiet.contains(datetime(2026, 11, 29, 5, 30, tzinfo=UTC), timezone) is True
    # 12:00 UTC is 06:00 local, still inside the window.
    assert quiet.contains(datetime(2026, 11, 29, 12, 0, tzinfo=UTC), timezone) is True
    # 04:00 UTC is exactly 22:00 local.
    assert quiet.contains(datetime(2026, 11, 29, 4, 0, tzinfo=UTC), timezone) is True
    # 18:00 UTC is 12:00 local, outside the window.
    assert quiet.contains(datetime(2026, 11, 29, 18, 0, tzinfo=UTC), timezone) is False


def test_quiet_hours_follows_dst_instead_of_a_fixed_offset() -> None:
    quiet = QuietHours("09:00", "10:00")
    timezone = Timezone("America/New_York")

    # 13:30 UTC is 08:30 EST in winter (outside) and 09:30 EDT in summer (inside).
    assert quiet.contains(datetime(2026, 1, 15, 13, 30, tzinfo=UTC), timezone) is False
    assert quiet.contains(datetime(2026, 7, 15, 13, 30, tzinfo=UTC), timezone) is True


def test_quiet_hours_with_equal_bounds_is_an_empty_window() -> None:
    timezone = Timezone("America/Mexico_City")

    assert not QuietHours("22:00", "22:00").contains(
        datetime(2026, 11, 29, 4, 30, tzinfo=UTC), timezone
    )


def test_quiet_hours_stays_frozen_and_validated() -> None:
    quiet = QuietHours("22:00", "07:00")

    with pytest.raises(FrozenInstanceError):
        quiet.start = "23:00"
    with pytest.raises(ValidationError, match="HH:MM"):
        QuietHours("07:00", "bogus")
