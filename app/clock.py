"""US stock market hours, including holidays and early closes."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
OPEN = time(9, 30)


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    d += timedelta((weekday - d.weekday()) % 7)
    return d + timedelta(7 * (n - 1))


def _last_monday(year: int, month: int) -> date:
    d = date(year, month + 1, 1) - timedelta(1)
    return d - timedelta(d.weekday())


def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    j = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * j) // 451
    month, day = divmod(h + j - 7 * m + 114, 31)
    return date(y, month, day + 1)


def _observed(d: date) -> date:
    return d - timedelta(1) if d.weekday() == 5 else d + timedelta(1) if d.weekday() == 6 else d


def holidays(y: int) -> set[date]:
    out = {
        _nth(y, 1, 0, 3), _nth(y, 2, 0, 3), _easter(y) - timedelta(2), _last_monday(y, 5),
        _observed(date(y, 6, 19)), _observed(date(y, 7, 4)), _nth(y, 9, 0, 1), _nth(y, 11, 3, 4),
        _observed(date(y, 12, 25)),
    }
    new_year = date(y, 1, 1)
    if new_year.weekday() != 5:  # a Saturday New Year's Day isn't observed on the Friday
        out.add(_observed(new_year))
    return out


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in holidays(d.year)


def close_time(d: date) -> time:
    early = {_nth(d.year, 11, 3, 4) + timedelta(1), date(d.year, 12, 24), date(d.year, 7, 3)}
    return time(13, 0) if d in early else time(16, 0)


def session(now: datetime) -> tuple[datetime, datetime] | None:
    """Today's (open, close) in New York time, or None when the market is shut all day."""
    now = now.astimezone(ET)
    if not is_trading_day(now.date()):
        return None
    return (datetime.combine(now.date(), OPEN, ET), datetime.combine(now.date(), close_time(now.date()), ET))


def is_open(now: datetime) -> bool:
    s = session(now)
    return bool(s and s[0] <= now < s[1])


def next_trading_day(d: date) -> date:
    d += timedelta(1)
    while not is_trading_day(d):
        d += timedelta(1)
    return d
