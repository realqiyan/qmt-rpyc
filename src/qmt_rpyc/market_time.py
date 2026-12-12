"""Market day boundaries shared by native data conversion and cache policies."""
from datetime import date, datetime, timedelta, timezone

SHANGHAI = timezone(timedelta(hours=8))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def market_day(instant: datetime) -> date:
    return instant.astimezone(SHANGHAI).date()


def market_today() -> date:
    return market_day(utc_now())
