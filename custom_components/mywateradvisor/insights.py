"""Historical usage derived solely from completed portal hours."""

from calendar import monthrange
from datetime import datetime, timedelta

from homeassistant.util import dt as dt_util

HOUR = timedelta(hours=1)


def insights(
    hours: dict[datetime, float], now: datetime, latest: datetime | None
) -> dict:
    stale = latest is None or now - (latest + HOUR) >= 24 * HOUR
    count = None
    if not stale:
        count = 0
        while hours.get(latest - count * HOUR, 0) > 0:
            count += 1
    midnight = dt_util.as_local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    night = (
        midnight if dt_util.as_local(now).hour >= 6 else midnight - timedelta(days=1)
    )

    def total(start, stop):
        cursor = dt_util.as_utc(start)
        end = dt_util.as_utc(stop)
        gallons = 0.0
        while cursor < end:
            if cursor not in hours:
                return None
            gallons += hours[cursor]
            cursor += HOUR
        return gallons if cursor == end else None

    def average(days):
        gallons = total(midnight - timedelta(days=days), midnight)
        return gallons / days if gallons is not None else None

    today = total(midnight, latest + HOUR) if latest and latest >= midnight else None
    yesterday = midnight - timedelta(days=1)
    last_day = total(yesterday, midnight)
    baseline = total(yesterday - timedelta(days=7), yesterday)
    abnormal = (
        last_day >= 2 * baseline / 7 if last_day is not None and baseline else None
    )
    daily = average(7)
    return {
        "daily_total": round(today, 2) if today is not None else None,
        "source_stale": stale,
        "projected_monthly_gallons": daily
        * monthrange(midnight.year, midnight.month)[1]
        if daily is not None
        else None,
        "abnormal_usage": abnormal,
        "average_30d": average(30),
        "average_7d": daily,
        "overnight": total(night, night + 6 * HOUR),
        "consecutive_hours": count,
        "potential_leak": count >= 6
        if not stale and (count >= 6 or latest - count * HOUR in hours)
        else None,
    }
