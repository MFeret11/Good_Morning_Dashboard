"""Headless REST API microservice for SEPTA Regional Rail and Open-Meteo commute telemetry."""
import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, HTTPException, Query, Response
from pydantic import BaseModel, Field

from app.config import (
    DEFAULT_HOME_STATION, DEFAULT_WORK_STATION, DEFAULT_TRANSFER_STATION,
    DASHBOARD_MORNING_START, DASHBOARD_MORNING_END, DASHBOARD_AFTERNOON_START, DASHBOARD_AFTERNOON_END,
    ACTIVE_POLL_INTERVAL_MS, IDLE_POLL_INTERVAL_MS,
    AFTERNOON_TARGET_DEPARTURE_TIME, HEADING_HOME_START, HEADING_HOME_END, is_commute_day,
)
from app import rider
from app.commute import get_commute, get_trip_for_boarded_train, untracked_listed_trains
from app.alerts import get_alerts, alert_summary, no_alerts
from app.weather import get_weather
from app.scheduler import start_scheduler, run_soon, health as scheduler_health
from app.time_utils import parse_time
from app.afternoon_check import run_afternoon_check
from app import trip

# One log format for the app's own modules (uvicorn keeps its own handlers).
# APScheduler logs every job run at INFO; on an SSD-booted Pi that is just
# writes, so only its warnings come through.
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
logging.getLogger("apscheduler").setLevel(logging.WARNING)


# --- LIFESPAN CONTEXT MANAGER (FastAPI Startup / Shutdown) ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initializes background schedules on startup."""
    start_scheduler()
    yield
    # Shutdown logic (if needed in the future) goes here


app = FastAPI(
    title="Commute Telemetry Microservice",
    version="2.0.0",
    lifespan=lifespan,
)


def get_active_window(heading_home: bool = False) -> str | None:
    """Determines active commute window based on day and 24h clock. Once the
    rider has left work (`heading_home`, from Home Assistant) the trip home is
    looked up whatever the hour, from the end of the morning window to late evening."""
    now = datetime.now()
    if not is_commute_day(now):  # COMMUTE_DAYS; weekdays unless set otherwise
        return None
    hour = now.hour
    if DASHBOARD_MORNING_START <= hour < DASHBOARD_MORNING_END:
        return "morning"
    elif DASHBOARD_AFTERNOON_START <= hour < DASHBOARD_AFTERNOON_END:
        return "afternoon"
    elif heading_home and HEADING_HOME_START <= hour < HEADING_HOME_END:
        return "afternoon"
    return None


# ------------------------------------------------------------------------------
# ENDPOINTS
# ------------------------------------------------------------------------------

def _check_target_time(target_time: str | None) -> None:
    """A caller's typo is a 400, not a crash deep in trip planning."""
    if target_time is None:
        return
    try:
        parse_time(target_time)
    except ValueError:
        raise HTTPException(status_code=400, detail="target_time must look like '5:15PM'")


@app.get("/")
def read_root(response: Response):
    """Healthcheck (the Dockerfile's HEALTHCHECK calls it). Answers 503 when
    the afternoon push is no longer scheduled, since the web side alone
    being up says nothing about whether pushes will arrive."""
    health = scheduler_health()
    if not health["healthy"]:
        response.status_code = 503
    return {
        "status": "ok" if health["healthy"] else "scheduler_down",
        "service": "Commute Telemetry Microservice",
        "active_window": get_active_window(),
        **health,
    }


@app.get("/api/commute")
def api_get_commute(
    origin: str = Query(DEFAULT_HOME_STATION, description="Origin station name"),
    destination: str = Query(DEFAULT_WORK_STATION, description="Destination station name"),
    target_time: Optional[str] = Query(None, description="Target departure time (e.g. '5:15PM')"),
    transfer: Optional[str] = Query(DEFAULT_TRANSFER_STATION, description="Preferred transfer station"),
):
    """Dynamic universal commute endpoint for any origin/destination pair."""
    _check_target_time(target_time)
    return get_commute(origin, destination, target_time=target_time, preferred_transfer=transfer)


@app.get("/api/commute_morning")
def get_commute_morning():
    """Preset morning commute (Home -> Work)."""
    return get_commute(DEFAULT_HOME_STATION, DEFAULT_WORK_STATION)


@app.get("/api/commute_return")
def get_commute_return():
    """Preset afternoon return commute (Work -> Home with target departure)."""
    return get_commute(
        DEFAULT_WORK_STATION,
        DEFAULT_HOME_STATION,
        target_time=AFTERNOON_TARGET_DEPARTURE_TIME,
        preferred_transfer=DEFAULT_TRANSFER_STATION,
    )


@app.get("/api/trip_home")
def get_trip_home(
    origin: str = Query(..., description="Station the rider is starting from"),
    walk: Optional[int] = Query(None, ge=0, le=120, description="Minutes the rider needs to reach it"),
):
    """On-demand trip home from any station, for a rider who is out (Home
    Assistant shows a button while someone is in Center City). The home
    station stays in this service's settings, so the caller never needs it.
    Not limited to the commute windows: it runs only when someone asks."""
    return get_commute(origin, DEFAULT_HOME_STATION, preferred_transfer=DEFAULT_TRANSFER_STATION, walk_time=walk)


@app.get("/api/alerts")
def api_get_alerts():
    """Returns active SEPTA advisories and system alerts."""
    return get_alerts()


@app.get("/api/weather")
def api_get_weather():
    """Returns Open-Meteo forecast and severe weather flags."""
    return get_weather()


@app.post("/api/test_notification")
def test_notification(response: Response):
    """Sends the afternoon push now. It is queued on the scheduler's worker
    like the real one, so it never runs alongside a follow-up check, and it
    counts as that day's afternoon push for the follow-ups."""
    if not run_soon(run_afternoon_check):
        response.status_code = 503
        return {"status": "scheduler_down"}
    return {"status": "queued"}


class RiderFix(BaseModel):
    # Range checks also turn away NaN and infinity: a bad post gets a 422
    # instead of quietly spoiling the train matching.
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy: Optional[float] = Field(default=None, ge=0)
    last_seen: Optional[datetime] = None   # when the phone reported this position
    zone: Optional[str] = None             # Home Assistant state: 'home', 'not_home' or a zone name
    heading_home: Optional[bool] = None    # Home Assistant: left work, not home yet


@app.post("/api/location")
def post_location(fix: RiderFix):
    """Home Assistant posts the rider's GPS fix here. It is kept in memory
    only, to work out which train the rider is on; nothing echoes it back.
    Used when no trip is being tracked (app/trip.py has its own feed)."""
    rider.update_fix(
        fix.latitude, fix.longitude, fix.accuracy,
        # A phone clock ahead of ours would keep the fix "fresh" for too long.
        seen_at=min(fix.last_seen.timestamp(), time.time()) if fix.last_seen else None,
        zone=fix.zone,
        heading_home=fix.heading_home,
    )
    return {"status": "ok"}


class TripFix(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy: Optional[float] = Field(default=None, ge=0)
    last_seen: Optional[datetime] = None
    zone: Optional[str] = None
    at_station: bool = False               # beside the station near work


@app.post("/api/trip/location")
def post_trip_location(fix: TripFix):
    """The rider's position for the trip tracker (app/trip.py). Kept in memory; nothing echoes it back."""
    now = datetime.now()
    seen = datetime.fromtimestamp(fix.last_seen.timestamp()) if fix.last_seen else now
    trip.tracker.post(trip.Fix(fix.latitude, fix.longitude, fix.accuracy, min(seen, now),
                               trip.place_of(fix.zone), fix.at_station))
    return {"status": "ok"}


@app.get("/api/trip")
def get_trip():
    """The stage of the trip under way, if any."""
    return trip.status()


@app.get("/api/dashboard")
def get_dashboard(
    origin: Optional[str] = None,
    destination: Optional[str] = None,
    target_time: Optional[str] = None,
):
    """Master telemetry aggregator for Home Assistant polling."""
    _check_target_time(target_time)
    who = rider.current() if not (origin and destination) else None
    heading_home = bool(who and who["heading_home"])
    window = get_active_window(heading_home)
    # Home Assistant says the rider is away: most likely on the train that
    # just left, so the morning trip stays with it rather than the next one.
    away = bool(who and who["away"])

    # A trip under way decides what to show, whatever the hour.
    live = trip.current() if not (origin and destination) else None
    if live:
        window = "morning" if live["direction"] == "to_work" else "afternoon"
        heading_home = live["direction"] == "to_home"
    following = bool(live and live["plan"])

    if origin and destination:
        commute = get_commute(origin, destination, target_time=target_time)
    elif following:
        commute = live["plan"]
    elif window == "morning":
        commute = get_commute(DEFAULT_HOME_STATION, DEFAULT_WORK_STATION, keep_departed=away)
    elif window == "afternoon":
        # Once the rider has left work, the train to show is the first one they
        # can still make on foot, not the one nearest the usual time.
        commute = get_commute(
            DEFAULT_WORK_STATION,
            DEFAULT_HOME_STATION,
            target_time=None if heading_home else AFTERNOON_TARGET_DEPARTURE_TIME,
            preferred_transfer=DEFAULT_TRANSFER_STATION,
        )
    else:
        commute = {"error": "Outside active commute windows"}

    # With a GPS fix, the afternoon card follows the train the rider is really
    # on, which is often not the one nearest the target time.
    on_train = who["on_train"] if who else None
    # Moving at train speed with no located train alongside: if exactly one of
    # today's listed trains has no GPS position in TrainView, that is the one.
    untracked = False
    if following:
        on_train = live["train"] if live["riding"] else None
    elif who and not on_train and who["riding_untracked"] and window:
        candidates = untracked_listed_trains()
        if len(candidates) == 1:
            on_train, untracked = candidates[0], True
    if not following and on_train and "error" not in commute and on_train != commute.get("origin_train") \
            and (window == "afternoon" or (window == "morning" and untracked)):
        ends = (DEFAULT_WORK_STATION, DEFAULT_HOME_STATION) if window == "afternoon" \
            else (DEFAULT_HOME_STATION, DEFAULT_WORK_STATION)
        boarded = get_trip_for_boarded_train(on_train, *ends, DEFAULT_TRANSFER_STATION)
        if boarded:
            commute = boarded
    if untracked and commute.get("origin_train") == on_train:
        # TrainView shows a train it can't see as parked at its first stop with
        # a delay that grows by the minute. The rider's own movement says it is
        # running, so neither the stall nor that delay is to be believed.
        commute = {**commute, "is_stalled": False, "stall_minutes": 0,
                   "origin_delay_unknown": True, "origin_delay_text": "no live position"}
        if commute.get("trip_type") == "direct":
            commute["at_risk"] = False

    # Outside commute hours nothing shows the alerts, so don't ask SEPTA for
    # them every time Home Assistant polls.
    alerts = get_alerts() if "error" not in commute or window else no_alerts()
    weather = get_weather()

    # Determine unified priority status for dashboard headers & chips
    if "error" in commute:
        overall_status = "error" if window else "idle"
    elif alerts.get("has_critical_alerts"):
        overall_status = "alert"
    elif (commute.get("is_cancelled") or commute.get("connection_cancelled")
          or commute.get("planned_connection_cancelled")):
        overall_status = "cancelled"
    elif commute.get("is_stalled") or commute.get("connection_is_stalled"):
        overall_status = "stalled"
    elif commute.get("missed_connection"):
        overall_status = "missed_connection"
    elif commute.get("at_risk"):
        overall_status = "at_risk"
    elif commute.get("delayed"):
        overall_status = "delayed"
    else:
        overall_status = "ok"

    # Strip heavy nested arrays from top-level summary payload
    commute_display = {k: v for k, v in commute.items() if k != "alternatives"}
    # Home Assistant imports only the commute section, so the line alerts the
    # cards must show ride along here, already reduced to plain text.
    commute_display["service_alerts"] = [alert_summary(a) for a in alerts.get("critical_alerts", [])]
    commute_display["alerts_unavailable"] = bool(alerts.get("alerts_unavailable"))
    commute_display["rider_on_train"] = on_train
    # A trip under way isn't over at the first "home": the train may be passing the house.
    commute_display["rider_home"] = bool(who and who["home"]) and not live
    commute_display["trip_direction"] = live["direction"] if live else None
    commute_display["trip_stage"] = live["stage"] if live else None
    commute_display["trip_stage_text"] = live["text"] if live else None
    # They made it in this morning, so the morning card can go.
    commute_display["trip_reached_work"] = trip.arrived_today("to_work", datetime.now())
    # Off on weekends and HOLIDAYS, so Home Assistant can hide the commute cards.
    commute_display["commute_day"] = is_commute_day(datetime.now())
    commute_display["rider_heading_home"] = heading_home
    commute_display["rider_location_age_minutes"] = who["age_minutes"] if who and who["fresh"] else None
    weather_display = {k: v for k, v in weather.items() if k != "hourly_detail"}

    return {
        "active_window": window,
        "poll_interval_ms": ACTIVE_POLL_INTERVAL_MS if window else IDLE_POLL_INTERVAL_MS,
        "overall_status": overall_status,
        "commute": commute_display,
        "alerts": alerts,
        "weather": weather_display,
    }