"""Calendar periods with explicit time zones and exclusive upper bounds."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def bounds(day: date, view: str, timezone: str) -> tuple[datetime, datetime]:
    zone = ZoneInfo(timezone)
    if view == "day":
        start, end = day, day + timedelta(days=1)
    elif view == "week":
        start = day - timedelta(days=day.weekday())
        end = start + timedelta(days=7)
    elif view == "month":
        start = day.replace(day=1)
        end = (
            date(day.year + 1, 1, 1)
            if day.month == 12
            else date(day.year, day.month + 1, 1)
        )
    else:
        raise ValueError("unsupported view")
    return datetime.combine(start, time.min, zone), datetime.combine(
        end, time.min, zone
    )
