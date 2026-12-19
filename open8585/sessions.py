"""NYSE session calendar: which trading day should the data reach?"""

from __future__ import annotations

from functools import lru_cache

import pandas as pd
from pandas.tseries.holiday import (
    AbstractHolidayCalendar,
    GoodFriday,
    Holiday,
    USLaborDay,
    USMartinLutherKingJr,
    USMemorialDay,
    USPresidentsDay,
    USThanksgivingDay,
    nearest_workday,
    sunday_to_monday,
)

# Daily bars are final a little after the 4:00 PM ET close.
FINAL_AFTER = pd.Timedelta(hours=16, minutes=15)


class NYSECalendar(AbstractHolidayCalendar):
    """Scheduled full-day closures (not one-off days of mourning)."""

    rules = [
        # a Saturday New Year's Day is not observed on the Friday before
        Holiday("New Year", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr,
        USPresidentsDay,
        GoodFriday,
        USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01", observance=nearest_workday),
        Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
        USLaborDay,
        USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ]


@lru_cache(maxsize=8)
def _holidays(year: int) -> frozenset:
    return frozenset(NYSECalendar().holidays(f"{year}-01-01", f"{year}-12-31"))


def is_session(day: pd.Timestamp) -> bool:
    return day.weekday() < 5 and day not in _holidays(day.year)


def last_completed_session(now: pd.Timestamp | None = None) -> pd.Timestamp:
    """Latest trading day whose closing bar is final at `now` (default: now)."""
    now = pd.Timestamp.now(tz="America/New_York") if now is None else now.tz_convert("America/New_York")
    day = now.tz_localize(None).normalize()
    if now.tz_localize(None) - day < FINAL_AFTER:
        day -= pd.Timedelta(days=1)
    while not is_session(day):
        day -= pd.Timedelta(days=1)
    return day
