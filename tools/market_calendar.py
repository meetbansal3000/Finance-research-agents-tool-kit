"""
tools/market_calendar.py
Algorithmic US NYSE equity market calendar (holidays & 13:00 ET early closes)
supporting any historical or future year without static lookup table expiry.
"""

from __future__ import annotations

import datetime
from functools import lru_cache
from typing import Dict, Optional


def _easter_sunday(year: int) -> datetime.date:
    """Compute Western Christian Easter Sunday date via Anonymous Gregorian algorithm."""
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
    w_off = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * w_off) // 451
    month = (h + w_off - 7 * m + 114) // 31
    day = ((h + w_off - 7 * m + 114) % 31) + 1
    return datetime.date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> datetime.date:
    """Return the nth occurrence (1-indexed) of `weekday` (0=Mon..6=Sun) in month/year."""
    first = datetime.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + datetime.timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> datetime.date:
    """Return the last occurrence of `weekday` in month/year."""
    if month == 12:
        nxt = datetime.date(year + 1, 1, 1)
    else:
        nxt = datetime.date(year, month + 1, 1)
    last_day = nxt - datetime.timedelta(days=1)
    back = (last_day.weekday() - weekday) % 7
    return last_day - datetime.timedelta(days=back)


def _observed_holiday(dt: datetime.date) -> datetime.date:
    """NYSE observed-holiday rule: Sat -> preceding Fri, Sun -> following Mon."""
    if dt.weekday() == 5:
        return dt - datetime.timedelta(days=1)
    if dt.weekday() == 6:
        return dt + datetime.timedelta(days=1)
    return dt


@lru_cache(maxsize=64)
def nyse_holidays_for_year(year: int) -> Dict[datetime.date, str]:
    """Return `{date: holiday_name}` of NYSE full-day closures for `year`."""
    holidays: Dict[datetime.date, str] = {}

    nyd = _observed_holiday(datetime.date(year, 1, 1))
    if nyd.year == year:
        holidays[nyd] = "New Year's Day"

    # Next year's Jan 1 observed on Dec 31 of `year` when Jan 1 is Saturday
    next_nyd = _observed_holiday(datetime.date(year + 1, 1, 1))
    if next_nyd.year == year:
        holidays[next_nyd] = "New Year's Day (Observed)"

    holidays[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    holidays[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    holidays[_easter_sunday(year) - datetime.timedelta(days=2)] = "Good Friday"
    holidays[_last_weekday(year, 5, 0)] = "Memorial Day"
    if year >= 2022:
        holidays[_observed_holiday(datetime.date(year, 6, 19))] = "Juneteenth National Independence Day"
    holidays[_observed_holiday(datetime.date(year, 7, 4))] = "Independence Day"
    holidays[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    holidays[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    holidays[_observed_holiday(datetime.date(year, 12, 25))] = "Christmas Day"
    return holidays


@lru_cache(maxsize=64)
def nyse_early_closes_for_year(year: int) -> Dict[datetime.date, str]:
    """Return `{date: reason}` for 13:00 ET NYSE half-day sessions in `year`."""
    holidays = nyse_holidays_for_year(year)
    early: Dict[datetime.date, str] = {}

    jul3 = datetime.date(year, 7, 3)
    if jul3.weekday() < 5 and jul3 not in holidays:
        early[jul3] = "Independence Day Eve Early Close"

    black_fri = _nth_weekday(year, 11, 3, 4) + datetime.timedelta(days=1)
    if black_fri.weekday() < 5 and black_fri not in holidays:
        early[black_fri] = "Day After Thanksgiving Early Close"

    xmas_eve = datetime.date(year, 12, 24)
    if xmas_eve.weekday() < 5 and xmas_eve not in holidays:
        early[xmas_eve] = "Christmas Eve Early Close"

    return early


def is_nyse_holiday(d: datetime.date) -> bool:
    return d in nyse_holidays_for_year(d.year)


def nyse_holiday_name(d: datetime.date) -> Optional[str]:
    return nyse_holidays_for_year(d.year).get(d)


def is_nyse_early_close(d: datetime.date) -> bool:
    return d in nyse_early_closes_for_year(d.year)


def is_nyse_trading_day(d: datetime.date) -> bool:
    return d.weekday() < 5 and not is_nyse_holiday(d)


def nyse_session_close_time(d: datetime.date) -> datetime.time:
    if is_nyse_early_close(d):
        return datetime.time(13, 0)
    return datetime.time(16, 0)


def previous_nyse_trading_day(d: datetime.date) -> datetime.date:
    cur = d - datetime.timedelta(days=1)
    while not is_nyse_trading_day(cur):
        cur -= datetime.timedelta(days=1)
    return cur


def next_nyse_trading_day(d: datetime.date) -> datetime.date:
    cur = d + datetime.timedelta(days=1)
    while not is_nyse_trading_day(cur):
        cur += datetime.timedelta(days=1)
    return cur


# =============================================================================
# INDIAN NSE / BSE MARKET CALENDAR (IST, Asia/Kolkata)
# =============================================================================

_NSE_KNOWN_HOLIDAYS: Dict[int, Dict[tuple[int, int], str]] = {
    2025: {
        (2, 26): "Mahashivratri",
        (3, 14): "Holi",
        (3, 31): "Id-Ul-Fitr (Ramadan Eid)",
        (4, 10): "Shri Mahavir Jayanti",
        (4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
        (5, 1): "Maharashtra Day",
        (8, 27): "Ganesh Chaturthi",
        (10, 2): "Mahatma Gandhi Jayanti / Dussehra",
        (10, 21): "Diwali Laxmi Pujan",
        (10, 22): "Diwali-Balipratipada",
        (11, 5): "Prakash Gurpurb Sri Guru Nanak Dev",
    },
    2026: {
        (3, 3): "Holi",
        (3, 26): "Shri Ram Navami",
        (3, 31): "Shri Mahavir Jayanti",
        (4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
        (5, 1): "Maharashtra Day",
        (5, 28): "Bakri Id",
        (6, 26): "Muharram",
        (9, 14): "Ganesh Chaturthi",
        (10, 2): "Mahatma Gandhi Jayanti",
        (10, 20): "Dussehra",
        (11, 10): "Diwali-Balipratipada",
        (11, 24): "Prakash Gurpurb Sri Guru Nanak Dev",
    },
    2027: {
        (3, 10): "Id-Ul-Fitr (Ramadan Eid)",
        (3, 22): "Holi",
        (4, 14): "Dr. Baba Saheb Ambedkar Jayanti",
        (4, 15): "Shri Ram Navami",
        (4, 19): "Shri Mahavir Jayanti",
        (5, 17): "Bakri Id",
        (6, 16): "Muharram",
        (10, 29): "Diwali Laxmi Pujan",
    },
}


@lru_cache(maxsize=64)
def nse_holidays_for_year(year: int) -> Dict[datetime.date, str]:
    """Return `{date: holiday_name}` of NSE full-day closures for `year`."""
    holidays: Dict[datetime.date, str] = {}
    # Fixed national holidays (when falling on weekdays)
    for m, d, label in (
        (1, 26, "Republic Day"),
        (8, 15, "Independence Day"),
        (10, 2, "Mahatma Gandhi Jayanti"),
        (12, 25, "Christmas"),
    ):
        dt_val = datetime.date(year, m, d)
        if dt_val.weekday() < 5:
            holidays[dt_val] = label

    holidays[_easter_sunday(year) - datetime.timedelta(days=2)] = "Good Friday"

    for (m, d), label in _NSE_KNOWN_HOLIDAYS.get(year, {}).items():
        dt_val = datetime.date(year, m, d)
        if dt_val.weekday() < 5:
            holidays[dt_val] = label

    return holidays


def is_nse_holiday(d: datetime.date) -> bool:
    return d in nse_holidays_for_year(d.year)


def nse_holiday_name(d: datetime.date) -> Optional[str]:
    return nse_holidays_for_year(d.year).get(d)


def is_nse_trading_day(d: datetime.date) -> bool:
    return d.weekday() < 5 and not is_nse_holiday(d)


def nse_session_close_time(d: datetime.date) -> datetime.time:
    del d
    return datetime.time(15, 30)


def previous_nse_trading_day(d: datetime.date) -> datetime.date:
    cur = d - datetime.timedelta(days=1)
    while not is_nse_trading_day(cur):
        cur -= datetime.timedelta(days=1)
    return cur


def next_nse_trading_day(d: datetime.date) -> datetime.date:
    cur = d + datetime.timedelta(days=1)
    while not is_nse_trading_day(cur):
        cur += datetime.timedelta(days=1)
    return cur


def is_indian_market_symbol(symbol: Optional[str]) -> bool:
    """Return True if ticker uses NSE/BSE/MCX Indian suffix or exchange prefix."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        return False
    return (
        sym.endswith((".NS", ".BO"))
        or sym.startswith(("NSE:", "BSE:", "NFO:", "BFO:", "MCX:"))
        or sym in {"^NSEI", "^NSEBANK", "^CNXIT", "^INDIAVIX", "^BSESN"}
    )
