"""Trips that cross midnight. SEPTA sends clock times without a date ("12:05AM"),
so a train just after midnight used to look almost a day early (2026-12-22)."""
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from app import commute
from app.time_utils import anchor_to_today, minutes_between, parse_time

ORIGIN, TRANSFER, DESTINATION = "Suburban Station", "30th Street Station", "Wayne"


def train(number, departs, arrives, delay="On time", direct=False):
    return {"orig_train": number, "orig_line": "Line", "orig_departure_time": departs,
            "orig_arrival_time": arrives, "orig_delay": delay, "isdirect": "true" if direct else "false"}


def plan(now, trips, **kwargs):
    """get_commute at a fixed time; trips maps (from, to) to SEPTA's rows."""
    def fake_get(url, params=None, **_):
        rows = trips.get((params.get("req1"), params.get("req2")), [])
        return MagicMock(json=MagicMock(return_value=rows))
    for cache in (commute._TRIP_RECENT, commute._TRIP_CACHE, commute._SEEN_ROWS):
        cache.clear()
    with patch("app.commute.requests.get", side_effect=fake_get), patch("app.commute._now", return_value=now):
        return commute.get_commute(ORIGIN, DESTINATION, preferred_transfer=TRANSFER, walk_time=10, **kwargs)


LATE_EVENING = datetime(2026, 12, 22, 23, 15)


def late_trips(first_delay="On time", second_delay="On time"):
    return {
        (ORIGIN, TRANSFER): [train("101", "11:40PM", "11:50PM", first_delay)],
        (TRANSFER, DESTINATION): [train("202", "12:05AM", "12:35AM", second_delay),
                                  train("204", "1:05AM", "1:35AM")],
    }


def test_connection_after_midnight_is_found():
    trip = plan(LATE_EVENING, late_trips())
    assert trip["connection_train"] == "202"
    assert trip["transfer_buffer_minutes"] == 15
    assert (trip["total_delay_minutes"], trip["missed_connection"], trip["at_risk"]) == (0, False, False)
    assert trip["actual_arrival_time"] == "12:35AM"


def test_delay_that_pushes_the_arrival_past_midnight():
    trip = plan(LATE_EVENING, late_trips(first_delay="30 min"))  # in at 12:20, after the 12:05
    assert trip["connection_train"] == "204"
    assert trip["missed_connection"] is True
    assert trip["total_delay_minutes"] == 60


def test_connection_before_midnight_missed_for_one_after_it():
    trips = {(ORIGIN, TRANSFER): [train("101", "11:20PM", "11:30PM", "25 min")],
             (TRANSFER, DESTINATION): [train("200", "11:45PM", "11:59PM"), train("202", "12:15AM", "12:45AM")]}
    trip = plan(datetime(2026, 12, 22, 23, 0), trips)
    assert (trip["connection_train"], trip["missed_connection"]) == ("202", True)
    assert trip["total_delay_minutes"] == 46


def test_first_train_after_midnight_has_not_left_yet():
    trips = {(ORIGIN, DESTINATION): [train("301", "12:20AM", "12:50AM", direct=True)]}
    trip = plan(datetime(2026, 12, 22, 23, 50), trips)
    assert (trip["minutes_until_leave_by"], trip["already_departed"], trip["leave_now"]) == (20, False, False)


def test_train_from_before_midnight_has_left():
    trips = {(ORIGIN, DESTINATION): [train("299", "11:40PM", "12:10AM", direct=True),
                                     train("301", "12:30AM", "1:00AM", direct=True)]}
    trip = plan(datetime(2026, 12, 23, 0, 5), trips)
    assert (trip["origin_train"], trip["minutes_until_leave_by"]) == ("301", 15)


def test_nearest_to_the_target_across_midnight():
    trips = {(ORIGIN, DESTINATION): [train("290", "10:30PM", "11:00PM", direct=True),
                                     train("301", "12:10AM", "12:40AM", direct=True)]}
    assert plan(LATE_EVENING, trips, target_time="11:55PM")["origin_train"] == "301"


@pytest.mark.parametrize("later, earlier, minutes", [
    ("5:30PM", "5:10PM", 20), ("5:10PM", "5:30PM", -20),
    ("12:05AM", "11:50PM", 15), ("11:50PM", "12:05AM", -15), ("6:00AM", "6:00AM", 0),
])
def test_minutes_between(later, earlier, minutes):
    assert minutes_between(parse_time(later), parse_time(earlier)) == minutes


@pytest.mark.parametrize("now_hour, clock, days", [
    (23, "12:20AM", 1), (0, "11:40PM", -1), (16, "5:12PM", 0), (17, "4:50PM", 0),
    (6, "6:58AM", 0), (5, "6:00PM", 0), (8, "7:30AM", 0),
])
def test_anchor_picks_the_right_day(now_hour, clock, days):
    now = datetime(2026, 12, 22, now_hour, 5)
    assert anchor_to_today(now, parse_time(clock)).date() == (now + timedelta(days=days)).date()
