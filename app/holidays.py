"""Holidays the rider doesn't commute on. On these days the service acts as
on a weekend: no SEPTA calls and no pushes.

Which holidays count is set by HOLIDAYS in .env (see config.py). Each name
below maps to a rule that gives its date in a given year."""
from datetime import date, timedelta

MONDAY, THURSDAY = 0, 3


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The nth weekday of a month, e.g. the 4th Thursday of November."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """The last weekday of a month, e.g. the last Monday of May."""
    next_month = date(year + month // 12, month % 12 + 1, 1)
    last = next_month - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    """A fixed-date holiday on a Saturday is taken the Friday before, and one
    on a Sunday the Monday after, as most employers do."""
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


# Name (as written in HOLIDAYS) -> the day off in a given year.
HOLIDAY_RULES = {
    "new_years_day":         lambda y: _observed(date(y, 1, 1)),
    "mlk_day":               lambda y: _nth_weekday(y, 1, MONDAY, 3),
    "presidents_day":        lambda y: _nth_weekday(y, 2, MONDAY, 3),
    "memorial_day":          lambda y: _last_weekday(y, 5, MONDAY),
    "juneteenth":            lambda y: _observed(date(y, 6, 19)),
    "independence_day":      lambda y: _observed(date(y, 7, 4)),
    "labor_day":             lambda y: _nth_weekday(y, 9, MONDAY, 1),
    "columbus_day":          lambda y: _nth_weekday(y, 10, MONDAY, 2),
    "veterans_day":          lambda y: _observed(date(y, 11, 11)),
    "thanksgiving":          lambda y: _nth_weekday(y, 11, THURSDAY, 4),
    "day_after_thanksgiving": lambda y: _nth_weekday(y, 11, THURSDAY, 4) + timedelta(days=1),
    "christmas_eve":         lambda y: date(y, 12, 24),
    "christmas":             lambda y: _observed(date(y, 12, 25)),
    "new_years_eve":         lambda y: date(y, 12, 31),
}


def is_holiday(day: date, names) -> bool:
    """True if `day` is the day off for any of the named holidays. Next
    year's dates are checked too, because New Year's Day on a Saturday is
    taken on December 31."""
    return any(HOLIDAY_RULES[name](year) == day
               for name in names
               for year in (day.year, day.year + 1))
