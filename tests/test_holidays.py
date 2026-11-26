from datetime import date, datetime

import pytest

import app.config
from app.holidays import HOLIDAY_RULES, is_holiday

ALL = list(HOLIDAY_RULES)


@pytest.mark.parametrize("name, day", [
    ("thanksgiving", date(2026, 11, 26)),
    ("day_after_thanksgiving", date(2026, 11, 27)),
    ("memorial_day", date(2026, 5, 25)),
    ("labor_day", date(2026, 9, 7)),
    ("mlk_day", date(2027, 1, 18)),
    ("christmas", date(2026, 12, 25)),
    ("independence_day", date(2026, 7, 3)),  # July 4 2026 is a Saturday
    ("christmas", date(2022, 12, 26)),       # Christmas 2022 was a Sunday
    ("new_years_day", date(2021, 12, 31)),   # New Year's 2022 was a Saturday
])
def test_holiday_dates(name, day):
    assert is_holiday(day, [name])


def test_ordinary_days_and_unlisted_holidays_are_not_off():
    assert not is_holiday(date(2026, 11, 25), ALL)
    assert not is_holiday(date(2026, 11, 27), ["thanksgiving"])
    assert not is_holiday(date(2026, 7, 4), ["independence_day"])  # taken Friday instead


def test_holidays_are_not_commute_days():
    assert not app.config.is_commute_day(datetime(2026, 11, 26, 8, 0))  # Thanksgiving
    assert app.config.is_commute_day(datetime(2026, 11, 25, 8, 0))


def test_holidays_setting(monkeypatch):
    monkeypatch.setenv("HOLIDAYS", "Thanksgiving, christmas")
    assert app.config._env_holidays("HOLIDAYS", "") == ["thanksgiving", "christmas"]
    monkeypatch.setenv("HOLIDAYS", "none")
    assert app.config._env_holidays("HOLIDAYS", "christmas") == []
    monkeypatch.setenv("HOLIDAYS", "festivus")
    with pytest.raises(ValueError):
        app.config._env_holidays("HOLIDAYS", "christmas")
