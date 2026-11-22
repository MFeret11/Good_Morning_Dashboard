"""/api/trip_home: the on-demand trip home from wherever the rider is."""
from unittest.mock import MagicMock, patch

import app.commute
from app.main import get_trip_home


def train(no, dep, arr):
    return {"orig_train": no, "orig_line": "Lansdale/Doylestown", "orig_departure_time": dep,
            "orig_arrival_time": arr, "orig_delay": "On time", "isdirect": "true"}


def fake_get(calls):
    def side_effect(url, params=None, **kwargs):
        calls.append(params)
        resp = MagicMock()
        if "TrainView" in url:
            resp.json.return_value = []
        elif (params["req1"], params["req2"]) == ("Suburban Station", "Glenside"):
            resp.json.return_value = [train("1", "5:05AM", "5:30AM"), train("2", "5:35AM", "6:00AM"),
                                      train("3", "6:05AM", "6:30AM")]
        else:
            resp.json.return_value = []
        return resp
    return side_effect


def test_trip_home_goes_to_the_home_station():
    calls = []
    with patch("app.commute.requests.get", side_effect=fake_get(calls)):
        trip = get_trip_home(origin="Suburban Station", walk=None)
    assert ("Suburban Station", "Glenside") in [(c["req1"], c["req2"]) for c in calls if c and "req1" in c]
    assert trip["origin_train"] == "1"
    assert [o["origin_train"] for o in trip["itineraries"]] == ["1", "2", "3"]


def test_walk_time_skips_trains_the_rider_cannot_reach():
    # Frozen clock is 5:00 (conftest). With a 20-minute walk the 5:05 is gone,
    # so the list starts with the 5:35.
    calls = []
    with patch("app.commute.requests.get", side_effect=fake_get(calls)):
        trip = get_trip_home(origin="Suburban Station", walk=20)
    assert trip["walk_time_minutes"] == 20
    assert trip["origin_train"] == "2"
