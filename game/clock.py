"""All "what day is it" logic lives here.

The game day is the calendar date in GAME_TIME_ZONE (America/New_York by default), so a new day starts at
12:00 am Eastern = 9:00 pm Pacific. Because it uses a real time zone, that stays true when the clocks change.
"""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone


def zone() -> ZoneInfo:
    return ZoneInfo(settings.GAME_TIME_ZONE)


def now() -> datetime:
    return timezone.now()


def today(at: datetime | None = None) -> date:
    return (at or now()).astimezone(zone()).date()


def next_reset(at: datetime | None = None) -> datetime:
    tomorrow = today(at) + timedelta(days=1)
    return datetime.combine(tomorrow, time.min, tzinfo=zone())


def week_bounds(day: date) -> tuple[date, date]:
    """Monday..Sunday containing `day`."""
    start = day - timedelta(days=day.weekday())
    return start, start + timedelta(days=6)
