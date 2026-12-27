"""Market holiday calendars for IN (NSE), US (NYSE) and UK (LSE).

Holidays are computed, not scraped, so they are deterministic and testable
offline. Fixed-date holidays use an "observed" rule (when the real date falls
on a weekend, the closure moves to the nearest weekday, matching exchange
practice). Movable holidays are derived from Easter (computus) and from
nth-weekday rules (e.g. Thanksgiving = 4th Thursday of November).

Crypto trades every day and has no holidays.
"""

from __future__ import annotations

from datetime import date, timedelta

from .models import Market


# --------------------------------------------------------------------- helpers

def easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm — the Sunday of Easter for a given year."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The nth (1-based) <weekday> of a month. weekday: Mon=0 .. Sun=6."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """The last <weekday> of a month."""
    if month == 12:
        last = date(year, 12, 31)
    else:
        last = date(year, month + 1, 1) - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed(d: date) -> date:
    """Exchange observed-day rule: Sat -> preceding Friday, Sun -> following Monday."""
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def _add(year: int, holidays: set[date], *days: date) -> None:
    for d in days:
        holidays.add(d)


# --------------------------------------------------------------------- calendars

def _us_holidays(year: int) -> set[date]:
    h: set[date] = set()
    # Fixed holidays, with observed-day handling
    _add(year, h, _observed(date(year, 1, 1)))                       # New Year's Day
    _add(year, h, _observed(date(year, 6, 19)))                      # Juneteenth
    _add(year, h, _observed(date(year, 7, 4)))                       # Independence Day
    _add(year, h, _observed(date(year, 12, 25)))                     # Christmas
    # Movable / weekday-based
    _add(year, h, _nth_weekday(year, 1, 0, 3))                       # MLK Day (3rd Mon Jan)
    _add(year, h, _nth_weekday(year, 2, 0, 3))                       # Presidents Day (3rd Mon Feb)
    _add(year, h, easter_sunday(year) - timedelta(days=2))            # Good Friday
    _add(year, h, _last_weekday(year, 5, 0))                         # Memorial Day (last Mon May)
    _add(year, h, _nth_weekday(year, 9, 0, 1))                       # Labor Day (1st Mon Sep)
    _add(year, h, _nth_weekday(year, 11, 3, 4))                      # Thanksgiving (4th Thu Nov)
    return h


def _uk_christmas(year: int) -> list[date]:
    """Christmas Day + Boxing Day with the UK substitute-day rule.

    When a fixed bank holiday falls on a weekend, the closure moves to the
    following Monday (or Tuesday if Monday is already taken by the other).
    """
    d25 = date(year, 12, 25)
    d26 = date(year, 12, 26)
    out: list[date] = []
    # Christmas Day (Dec 25)
    if d25.weekday() == 5:        # Saturday -> Mon 27
        out.append(date(year, 12, 27))
    elif d25.weekday() == 6:      # Sunday -> Tue 27 (Mon is Boxing Day)
        out.append(date(year, 12, 27))
    else:
        out.append(d25)
    # Boxing Day (Dec 26)
    if d26.weekday() == 5:        # Saturday -> Mon 28
        out.append(date(year, 12, 28))
    elif d26.weekday() == 6:      # Sunday -> Mon 28
        out.append(date(year, 12, 28))
    else:
        out.append(d26)
    return out


def _uk_holidays(year: int) -> set[date]:
    h: set[date] = set()
    _add(year, h, _observed(date(year, 1, 1)))                       # New Year's Day
    _add(year, h, *_uk_christmas(year))                              # Christmas + Boxing Day
    _add(year, h, easter_sunday(year) - timedelta(days=2))            # Good Friday
    _add(year, h, easter_sunday(year) + timedelta(days=1))            # Easter Monday
    _add(year, h, _nth_weekday(year, 5, 0, 1))                       # Early May bank holiday
    _add(year, h, _last_weekday(year, 5, 0))                         # Spring bank holiday
    _add(year, h, _last_weekday(year, 8, 0))                         # Summer bank holiday
    return h


# India's fixed national holidays. Diwali and Holi are lunar and vary year to
# year; the dates below are the actual NSE closures for the recent/future years
# we support (kept explicit so they stay accurate).
_IN_LUNAR = {
    2024: [date(2024, 11, 1), date(2024, 3, 25)],   # Diwali, Holi
    2025: [date(2025, 10, 31), date(2025, 3, 14)],  # Diwali, Holi
    2026: [date(2026, 10, 20), date(2026, 3, 3)],   # Diwali, Holi
    2027: [date(2027, 10, 9), date(2027, 3, 26)],   # Diwali, Holi
}


def _in_holidays(year: int) -> set[date]:
    h: set[date] = set()
    _add(year, h, date(year, 1, 26))                                # Republic Day
    _add(year, h, date(year, 8, 15))                                # Independence Day
    _add(year, h, date(year, 10, 2))                                # Gandhi Jayanti
    _add(year, h, date(year, 12, 25))                                # Christmas
    _add(year, h, *_IN_LUNAR.get(year, []))                          # Diwali, Holi
    return h


_CALENDARS = {
    Market.IN: _in_holidays,
    Market.US: _us_holidays,
    Market.UK: _uk_holidays,
}


# --------------------------------------------------------------------- public API

def holidays_for(market: Market, year: int) -> set[date]:
    """All closure dates for a market in a given year (weekends excluded)."""
    fn = _CALENDARS.get(market)
    if fn is None:  # crypto — no holidays
        return set()
    return fn(year)


def is_holiday(market: Market, day: date) -> bool:
    """True if the market is closed for a holiday on this date (weekends aside)."""
    fn = _CALENDARS.get(market)
    if fn is None:
        return False
    return day in fn(day.year)


def is_trading_day(market: Market, day: date) -> bool:
    """True if the market is open for trading on this date.

    Crypto trades every day. Stock markets trade on weekdays that are not
    holidays.
    """
    if market == Market.CRYPTO:
        return True
    if day.weekday() >= 5:
        return False
    return not is_holiday(market, day)


def next_closures(market: Market, after: date, count: int = 5) -> list[date]:
    """The next `count` closure dates (holidays + weekends) after `after`.

    Crypto never closes, so it returns an empty list.
    """
    if market == Market.CRYPTO:
        return []
    out: list[date] = []
    d = after + timedelta(days=1)
    # Bound the search so a misconfigured calendar can never loop forever.
    limit = after + timedelta(days=400)
    while len(out) < count and d <= limit:
        if not is_trading_day(market, d):
            out.append(d)
        d += timedelta(days=1)
    return out


def describe(market: Market, day: date) -> str:
    """Human-readable status for a market on a date."""
    if market == Market.CRYPTO:
        return "open (crypto trades 24/7)"
    if day.weekday() >= 5:
        return "closed (weekend)"
    if is_holiday(market, day):
        h = holidays_for(market, day.year)
        return f"closed (holiday: {day.strftime('%a %d %b %Y')})"
    return "open"
