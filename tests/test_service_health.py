"""The service's own failure paths: a stopped scheduler, a caller's typo,
an unreadable SEPTA row, and a push ntfy turns away."""
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException, Response

import app.commute
import app.main
import app.notifications
import app.scheduler
from app.commute import get_commute


class FakeJob:
    def __init__(self, next_run_time):
        self.next_run_time = next_run_time


class FakeScheduler:
    def __init__(self, running, job=None):
        self.running = running
        self._job = job

    def get_job(self, job_id):
        return self._job if job_id == app.scheduler.AFTERNOON_JOB_ID else None


# --- Healthcheck --------------------------------------------------------------

def test_healthcheck_fails_when_the_scheduler_is_stopped(monkeypatch):
    # The web side answering says nothing about whether the push will arrive.
    monkeypatch.setattr(app.scheduler, "scheduler", FakeScheduler(running=False))
    response = Response()
    body = app.main.read_root(response)
    assert response.status_code == 503
    assert body["status"] == "scheduler_down"


def test_healthcheck_fails_when_the_afternoon_job_is_gone(monkeypatch):
    monkeypatch.setattr(app.scheduler, "scheduler", FakeScheduler(running=True, job=None))
    response = Response()
    app.main.read_root(response)
    assert response.status_code == 503


def test_healthcheck_passes_with_the_afternoon_push_scheduled(monkeypatch):
    from datetime import datetime
    when = datetime(2026, 1, 5, 16, 0)
    monkeypatch.setattr(app.scheduler, "scheduler", FakeScheduler(running=True, job=FakeJob(when)))
    response = Response()
    body = app.main.read_root(response)
    assert response.status_code == 200
    assert body["status"] == "ok"
    assert body["next_afternoon_check"] == when.isoformat()


# --- Test push ----------------------------------------------------------------

def test_test_push_is_queued_on_the_scheduler_not_run_inline(monkeypatch):
    # Run inline it would race a follow-up check on the shared follow-up state.
    queued = []
    monkeypatch.setattr(app.main, "run_soon", lambda func: queued.append(func) or True)
    monkeypatch.setattr(app.main, "run_afternoon_check", lambda: pytest.fail("ran on the request thread"))
    response = Response()
    assert app.main.test_notification(response) == {"status": "queued"}
    assert queued == [app.main.run_afternoon_check]


def test_test_push_reports_a_stopped_scheduler(monkeypatch):
    monkeypatch.setattr(app.scheduler, "scheduler", FakeScheduler(running=False))
    response = Response()
    assert app.main.test_notification(response) == {"status": "scheduler_down"}
    assert response.status_code == 503


# --- Caller errors ------------------------------------------------------------

@pytest.mark.parametrize("endpoint", [
    lambda: app.main.api_get_commute("Ambler", "Glenside", target_time="17:15", transfer=None),
    lambda: app.main.get_dashboard("Ambler", "Glenside", target_time="five-ish"),
])
def test_a_bad_target_time_is_a_400(endpoint):
    with patch("app.commute.requests.get") as septa:
        with pytest.raises(HTTPException) as err:
            endpoint()
    assert err.value.status_code == 400
    assert septa.call_count == 0


# --- Unreadable SEPTA rows ----------------------------------------------------

def direct(train, dep, arr, **extra):
    return {"orig_train": train, "orig_line": "Lansdale/Doylestown", "orig_departure_time": dep,
            "orig_arrival_time": arr, "orig_delay": "On time", "isdirect": "true", **extra}


def septa_answer(rows):
    resp = MagicMock()
    resp.json.return_value = rows
    return resp


def test_one_unreadable_row_is_skipped_not_fatal():
    rows = [
        direct("1001", "6:10AM", "6:50AM"),
        direct("1003", "6:40", "7:20AM"),            # no AM/PM: strptime can't read it
        {"orig_train": "1005", "isdirect": "true"},  # no times at all
    ]
    with patch("app.commute.requests.get", return_value=septa_answer(rows)):
        trip = get_commute("Glenside", "Ambler")
    assert "error" not in trip
    assert trip["origin_train"] == "1001"


def test_a_connection_row_needs_its_connecting_times():
    good = direct("1001", "6:10AM", "6:50AM")
    broken_change = {**direct("1003", "6:40AM", "7:20AM"), "isdirect": "false",
                     "term_train": "4240", "term_depart_time": "7:30AM"}  # no term_arrival_time
    assert app.commute._usable_row(good)
    assert not app.commute._usable_row(broken_change)


def test_all_rows_unreadable_serves_the_last_good_answer(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(app.commute.time, "time", lambda: clock["t"])
    with patch("app.commute.requests.get", return_value=septa_answer([direct("1001", "6:10AM", "6:50AM")])):
        get_commute("Glenside", "Ambler")
    clock["t"] += 90
    with patch("app.commute.requests.get", return_value=septa_answer([{"orig_train": "1003"}])):
        trip = get_commute("Glenside", "Ambler")
    assert trip["origin_train"] == "1001"
    assert trip["data_stale"] is True


# --- Pushes ntfy turns away ---------------------------------------------------

def test_a_refused_push_counts_as_not_sent_and_says_why(monkeypatch, caplog):
    monkeypatch.setattr(app.notifications, "NTFY_TOPIC", "test-topic")
    refused = MagicMock(status_code=429, text="limit reached")
    with patch("app.notifications.requests.post", return_value=refused):
        assert app.notifications.send_notification("Title", "Body") is False
    assert "429" in caplog.text and "limit reached" in caplog.text
