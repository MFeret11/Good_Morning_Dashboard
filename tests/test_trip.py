"""The trip tracker: stages from door to door. Coordinates and trains are made up."""
import logging
from datetime import datetime, timedelta

import pydantic
import pytest

import app.main
import app.trip as trip
from app.trip import Fix, TripTracker, place_of

DAY = datetime(2026, 1, 5)  # a Monday


def at(clock: str) -> datetime:
    hour, minute = clock.split(":")
    return DAY.replace(hour=int(hour), minute=int(minute))


def plan(train="100", leaves="5:10PM", reaches="5:30PM", connects="5:40PM", **more):
    return {"trip_type": "transfer", "origin_train": train, "origin_actual_departure_time": leaves,
            "origin_departure_time": leaves, "origin_arrival_time": reaches, "origin_delay_minutes": 0,
            "connection_station": "Jefferson Station", "connection_train": "200",
            "connection_actual_departure_time": connects, "is_cancelled": False, **more}


class Septa:
    """Stands in for the trip planner: the next train that hasn't left."""
    def __init__(self):
        self.now, self.plans, self.beside, self.walks = None, [], None, []

    def commute(self, origin, destination, preferred_transfer=None, walk_time=None):
        self.walks.append(walk_time)
        for p in self.plans:
            if trip._clock(self.now, p["origin_actual_departure_time"]) + timedelta(minutes=2) >= self.now:
                return p
        return {"error": "none"}


@pytest.fixture
def septa(monkeypatch):
    fake = Septa()
    fake.plans = [plan(), plan("101", "5:40PM", "6:00PM", "6:10PM")]
    monkeypatch.setattr(trip, "get_commute", fake.commute)
    monkeypatch.setattr(trip, "get_connection_update", lambda *a, **k: {"error": "no live position"})
    monkeypatch.setattr(trip, "get_trip_for_boarded_train", lambda *a: None)
    monkeypatch.setattr(trip, "_nearest_train", lambda fix, course=None: fake.beside)
    return fake


class Ride:
    """Feeds a tracker minute by minute."""
    def __init__(self, septa):
        self.t, self.septa = TripTracker(), septa

    def fix(self, clock, place, at_station=False, lat=40.0):
        self.t.post(Fix(lat, -75.0, 10, at(clock), place, at_station))
        return self.tick(clock)

    def tick(self, clock):
        self.septa.now = at(clock)
        self.t.tick(at(clock))
        return self.stage

    @property
    def stage(self):
        return (self.t.trip.stage, self.t.trip.confirmed) if self.t.trip else None


@pytest.fixture
def ride(septa):
    return Ride(septa)


def leave_work(ride):
    ride.fix("16:50", "work")
    ride.fix("16:55", "away")
    assert ride.stage is None, "one minute away could be GPS jitter"
    assert ride.tick("16:58") == ("heading", True)


def test_places():
    assert [place_of(z) for z in ("home", "At work", "not_home", "Gym", "unavailable", None)] \
        == ["home", "work", "away", "away", None, None]


def test_whole_trip_home_with_gps_quiet_underground(ride, caplog):
    caplog.set_level(logging.INFO)
    leave_work(ride)
    assert ride.fix("17:02", "away", at_station=True) == ("waiting", True)
    assert ride.tick("17:11") == ("waiting", True)          # it may only just be leaving
    assert ride.tick("17:13") == ("first_train", False)     # train gone, GPS quiet since before
    assert ride.tick("17:29") == ("first_train", False)
    assert ride.tick("17:30") == ("changing", False)
    assert ride.tick("17:41") == ("changing", False)
    assert ride.tick("17:42") == ("second_train", False)
    ride.fix("18:05", "home")
    assert ride.stage == ("second_train", False), "home for a moment can be the train passing"
    assert ride.tick("18:10") is None
    assert "arrived after 70 min" in caplog.text
    assert "40.0" not in caplog.text and "-75" not in caplog.text


def test_a_moment_of_home_while_passing_is_not_arriving(ride):
    leave_work(ride)
    ride.fix("17:02", "away", at_station=True)
    ride.tick("17:13")
    ride.fix("17:20", "home")
    ride.fix("17:22", "away")
    assert ride.tick("17:28") == ("first_train", False)


def test_missed_train_keeps_waiting(ride):
    leave_work(ride)
    ride.fix("17:02", "away", at_station=True)
    for minute in range(11, 25):
        ride.fix(f"17:{minute}", "away", at_station=True)
        assert ride.stage == ("waiting", True)
    assert ride.t.trip.plan["origin_train"] == "101" and ride.t.trip.departed is None


def test_gps_beside_the_train_confirms_it(ride, septa):
    leave_work(ride)
    septa.beside = "100"
    ride.fix("17:11", "away", lat=40.00)
    assert ride.fix("17:13", "away", lat=40.02) == ("first_train", True)
    septa.beside = "200"
    ride.fix("17:43", "away", lat=40.10)
    assert ride.fix("17:45", "away", lat=40.12) == ("second_train", True)
    septa.beside = "100"
    ride.fix("17:47", "away", lat=40.14)
    assert ride.fix("17:49", "away", lat=40.16) == ("second_train", True), "a finished leg never comes back"


def test_an_assumed_stage_can_be_confirmed_later(ride, septa):
    leave_work(ride)
    ride.fix("17:02", "away", at_station=True)
    assert ride.tick("17:13") == ("first_train", False)
    septa.beside = "100"
    ride.fix("17:18", "away", lat=40.10)
    assert ride.fix("17:20", "away", lat=40.13) == ("first_train", True)


def test_lunch_walk_is_not_a_trip_but_an_early_train_is(ride):
    ride.fix("11:55", "work")
    ride.fix("12:00", "away")
    assert ride.tick("12:30") is None
    ride.fix("12:40", "work")
    ride.fix("13:00", "away")
    assert ride.fix("13:10", "away", at_station=True) == ("heading", True) or ride.stage == ("waiting", True)
    assert ride.t.trip.direction == "to_home"


def test_still_out_from_lunch_after_two_is_not_a_trip(ride):
    ride.fix("13:30", "work")
    ride.fix("13:40", "away")
    assert ride.tick("14:20") is None


def test_going_back_to_the_desk_ends_the_trip(ride):
    leave_work(ride)
    ride.fix("17:00", "work")
    assert ride.stage is not None
    assert ride.tick("17:05") is None


def test_morning_trip_and_evening_errand(ride, septa):
    septa.plans = [plan(leaves="7:10AM", reaches="7:40AM", connects="7:50AM")]
    ride.fix("6:55", "home")
    ride.fix("7:00", "away")
    assert ride.tick("7:03") == ("heading", True)
    assert ride.t.trip.direction == "to_work"
    ride.fix("9:14", "work")
    assert ride.tick("9:19") is None
    ride.fix("19:00", "home")
    ride.fix("19:10", "away")
    assert ride.tick("19:20") is None


def test_the_walk_left_shrinks_as_they_walk(ride, septa):
    leave_work(ride)                       # left 16:55; the walk from Ambler is 15 minutes
    ride.tick("17:05")
    ride.tick("17:12")
    assert septa.walks == [12, 5, 0]


def test_direct_train_has_no_change(ride, septa):
    septa.plans = [plan(trip_type="direct"), plan("101", "5:40PM", trip_type="direct")]
    leave_work(ride)
    ride.fix("17:02", "away", at_station=True)
    ride.tick("17:13")
    assert ride.tick("17:55") == ("first_train", False)


def test_gives_up_after_four_hours(ride):
    leave_work(ride)
    assert ride.tick("20:56") is None


def test_day_off_does_nothing(ride):
    ride.t.post(Fix(40, -75, 10, datetime(2026, 1, 3, 9, 0), "home", False))
    ride.t.tick(datetime(2026, 1, 3, 9, 0))
    assert ride.t.place is None


def test_a_crash_starts_over(monkeypatch):
    monkeypatch.setattr(trip.tracker, "tick", lambda now: 1 / 0)
    trip.tracker.place = "home"
    trip.run_trip_tick()
    assert trip.tracker.place is None


def test_endpoints_never_echo_the_position():
    fix = app.main.TripFix(latitude=40.1, longitude=-75.2, zone="At work", at_station=True,
                           last_seen="2026-01-05T17:00:00+00:00")
    assert app.main.post_trip_location(fix) == {"status": "ok"}
    assert trip.tracker.inbox[-1].place == "work"
    assert app.main.get_trip() == {"trip": None, "last_fix_age_minutes": None}
    with pytest.raises(pydantic.ValidationError):
        app.main.TripFix(latitude=400, longitude=0)
    assert app.main.rider.current() is None, "the current cards and pushes must not see this feed"
