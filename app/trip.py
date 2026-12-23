"""One live trip, followed from door to door by stage.

    left -> heading -> waiting -> first_train -> changing -> second_train -> arrived

While a trip is under way it decides what the cards show (main.get_dashboard)
and what the pushes say (afternoon_check). Without one, because it's the usual
hours and nobody has left yet or because GPS is quiet, those fall back to the
clock windows. It has its own feed (POST /api/trip/location) and keeps its own
state, apart from rider.py, which only serves that fallback.

Home Assistant's posts are queued, and `tick` (once a minute, scheduler.py)
works through them and then moves the trip along by the clock. Each stage is
"confirmed" (GPS said so) or "assumed" (the timetable did): the Center City
stations are underground, so a change of trains can rarely be confirmed.

Logs hold stages, times and the age of the GPS fix, never a position."""
import logging
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from app.commute import (
    _fetch_live_train_metadata, _seen_row, distance_m, get_commute, get_connection_update,
    get_trip_for_boarded_train,
)
from app.config import (
    DEFAULT_HOME_STATION, DEFAULT_TRANSFER_STATION, DEFAULT_WALK_TIME_MINUTES, DEFAULT_WORK_STATION,
    DEPARTURE_PUSH_FROM, SIGNIFICANT_DELAY_MINUTES, TRANSFER_FALLBACK_STATIONS, WALK_TIMES, WORK_PLACE, is_commute_day,
)
from app.rider import MIN_MOVE_M, RIDING_SPEED_MPS, _bearing, _nearest_train
from app.time_utils import anchor_to_today, minutes_between, parse_time

log = logging.getLogger(__name__)

AWAY_BEFORE_HEADING = timedelta(minutes=3)   # GPS jitter at the desk isn't leaving
STAY_BEFORE_ARRIVED = timedelta(minutes=5)   # a train passing the house reads as "home" for a moment
BOARD_GRACE = timedelta(minutes=2)           # a train this long gone has really left
BOARD_UNDECIDED = timedelta(minutes=10)      # stop wondering whether they caught it
FIX_USABLE = timedelta(minutes=10)           # two fixes further apart say nothing about speed
TRIP_MAX = timedelta(hours=4)
TO_WORK_UNTIL_HOUR = 12                      # leaving home later than this isn't the commute
MIN_COURSE_M = 150                           # a shorter step has no reliable direction

STAGES = ("heading", "waiting", "first_train", "changing", "second_train", "arrived")


@dataclass
class Fix:
    lat: float
    lon: float
    accuracy: float | None
    seen_at: datetime
    place: str | None      # "home", "work", "away", or None when unknown
    at_station: bool       # beside the station near work (Home Assistant's own check)


@dataclass
class Trip:
    direction: str         # "to_work" or "to_home"
    started: datetime      # when they left
    stage: str = "heading"
    confirmed: bool = True
    plan: dict | None = None          # a get_commute result
    departed: dict | None = None      # a plan whose train just left, boarding not settled
    fixes: int = 0
    longest_gap: timedelta = timedelta(0)
    stages: list = field(default_factory=list)   # (stage, confirmed) as they happened

    @property
    def riding(self) -> bool:
        return self.stage in ("first_train", "second_train")

    @property
    def train(self) -> str | None:
        """The train this stage is about."""
        plan = self.plan or {}
        # On the second train the plan becomes that train's own ride.
        second = self.stage in ("changing", "second_train") and plan.get("trip_type") == "transfer"
        return plan.get("connection_train" if second else "origin_train")

    @property
    def ends(self) -> tuple[str, str]:
        stations = (DEFAULT_HOME_STATION, DEFAULT_WORK_STATION)
        return stations if self.direction == "to_work" else stations[::-1]


def place_of(zone: str | None) -> str | None:
    """Home Assistant's name for where the rider is, as home / work / away."""
    name = (zone or "").strip().lower()
    if name in ("", "unknown", "unavailable"):
        return None
    if name == "home":
        return "home"
    return "work" if name == WORK_PLACE.lower() else "away"


def _clock(now: datetime, text: str | None, late: int = 0) -> datetime | None:
    """SEPTA's '5:09PM' as a time today, plus any delay."""
    try:
        return anchor_to_today(now, parse_time(text)) + timedelta(minutes=late)
    except (TypeError, ValueError):
        return None


def stage_text(trip: Trip) -> str:
    """The stage in plain words, for the cards."""
    plan = trip.plan or {}
    text = {
        "heading": "On the way to the station",
        "waiting": f"Waiting for the {plan.get('origin_actual_departure_time') or 'train'}",
        "first_train": f"On train {trip.train}",
        "changing": f"Changing trains at {plan.get('connection_station')}",
        "second_train": f"On train {trip.train}",
    }[trip.stage]
    return text if trip.confirmed else f"{text} (estimated)"


class TripTracker:
    def __init__(self):
        self.inbox: deque[Fix] = deque(maxlen=200)
        self.reset()

    def reset(self) -> None:
        self.inbox.clear()
        self.trip: Trip | None = None
        # What the web and push threads read: replaced whole, never changed in place.
        self.view: dict | None = None
        self.arrived: tuple | None = None   # (direction, date) of the last finished trip
        self.place: str | None = None       # last known, "away" included
        self.place_since: datetime | None = None
        self.left_from: str | None = None   # "home" or "work", until a trip starts or they return
        self.left_at: datetime | None = None
        self.last_fix: Fix | None = None
        self.train: str | None = None       # the train the last two fixes agree on
        self._beside: str | None = None
        self.speed = 0.0

    # --- input ----------------------------------------------------------------

    def post(self, fix: Fix) -> None:
        """Called from the web threads; everything else runs in `tick`."""
        self.inbox.append(fix)

    def tick(self, now: datetime) -> str | None:
        """Returns the direction of a trip that started in this tick."""
        if not is_commute_day(now):
            self.reset()
            return None
        started = None
        while self.inbox:
            self._take(self.inbox.popleft())
        if self.trip is None:
            self._maybe_start(now)
            started = self.trip.direction if self.trip else None
        if self.trip is not None:
            self._advance(now)
        self.view = self._make_view()
        return started

    def _make_view(self) -> dict | None:
        trip = self.trip
        if trip is None:
            return None
        return {
            "direction": trip.direction, "stage": trip.stage, "confirmed": trip.confirmed,
            "riding": trip.riding, "train": trip.train, "text": stage_text(trip),
            "plan": dict(trip.plan) if trip.plan else None,
        }

    def _take(self, fix: Fix) -> None:
        previous = self.last_fix
        if previous and fix.seen_at < previous.seen_at:
            return
        if fix.place and fix.place != self.place:
            if fix.place == "away" and self.place in ("home", "work"):
                self.left_from, self.left_at = self.place, fix.seen_at
            elif fix.place == self.left_from and self.trip is None:
                self.left_from = self.left_at = None
            self.place, self.place_since = fix.place, fix.seen_at
        self.last_fix = fix
        if previous and fix.seen_at == previous.seen_at:
            return  # the same position sent again

        if self.trip:
            self.trip.fixes += 1
            if previous:
                self.trip.longest_gap = max(self.trip.longest_gap, fix.seen_at - previous.seen_at)
        self._match_train(previous, fix)

    def _match_train(self, previous: Fix | None, fix: Fix) -> None:
        """Two fixes in a row beside the same train, having moved, is riding it."""
        self.train, self.speed, step, course = None, 0.0, 0.0, None
        if previous and fix.seen_at - previous.seen_at <= FIX_USABLE:
            step = distance_m(previous.lat, previous.lon, fix.lat, fix.lon)
            self.speed = step / (fix.seen_at - previous.seen_at).total_seconds()
            if step >= MIN_COURSE_M:
                course = _bearing(previous.lat, previous.lon, fix.lat, fix.lon)
        if self.trip is None or fix.place != "away":
            self._beside = None
            return
        beside = _nearest_train({"lat": fix.lat, "lon": fix.lon, "accuracy": fix.accuracy}, course)
        if beside and beside == self._beside and step >= MIN_MOVE_M:
            self.train = beside
        self._beside = beside

    # --- starting -------------------------------------------------------------

    def _maybe_start(self, now: datetime) -> None:
        if self.place != "away" or not self.left_from or now - self.left_at < AWAY_BEFORE_HEADING:
            return
        if self.left_from == "home":
            if self.left_at.hour >= TO_WORK_UNTIL_HOUR:
                return
            direction = "to_work"
        else:
            # A walk at lunch isn't the trip home, unless it ends at the station.
            if self.left_at.time() < DEPARTURE_PUSH_FROM and not self.last_fix.at_station:
                return
            direction = "to_home"
        self.trip = Trip(direction, self.left_at)
        self._log_stage(now)

    # --- moving along ---------------------------------------------------------

    def _advance(self, now: datetime) -> None:
        trip = self.trip
        origin_place, destination_place = ("home", "work") if trip.direction == "to_work" else ("work", "home")
        if self.place in (origin_place, destination_place):
            # Hold the stage until they have stayed a while: the line runs past
            # the house, so "home" can be a passing train.
            if now - self.place_since >= STAY_BEFORE_ARRIVED:
                if self.place == destination_place:
                    self._enter("arrived", True, now)
                    self.arrived = (trip.direction, now.date())
                    self._finish("arrived", self.place_since)
                else:
                    self._finish("went back", self.place_since)
            return
        if now - trip.started > TRIP_MAX:
            self._finish("gave up", now)
            return

        self._follow_matched_train(now)
        if trip.stage in ("heading", "waiting"):
            self._before_boarding(now)
        elif trip.stage == "first_train":
            self._on_first_train(now)
        elif trip.stage == "changing":
            self._changing(now)
        elif trip.stage == "second_train":
            self._refresh_ride()

    def _follow_matched_train(self, now: datetime) -> None:
        trip, train = self.trip, self.train
        if not train:
            return
        stage = self._leg_of(train)
        if stage is None or STAGES.index(stage) < STAGES.index(trip.stage):
            return  # not one of theirs, or a leg they have finished
        planned = trip.plan.get("origin_train" if stage == "first_train" else "connection_train") if trip.plan else None
        if train != planned:
            boarded = get_trip_for_boarded_train(train, *trip.ends, DEFAULT_TRANSFER_STATION)
            if boarded:
                trip.plan = boarded
        trip.departed = None
        self._enter(stage, True, now)

    def _leg_of(self, train: str) -> str | None:
        plan = self.trip.plan or {}
        if train == plan.get("origin_train"):
            # After a change, the plan can be the second train's own ride.
            return "second_train" if self.trip.stage == "second_train" else "first_train"
        if train == plan.get("connection_train"):
            return "second_train"
        origin, destination = self.trip.ends
        changes = [DEFAULT_TRANSFER_STATION, *TRANSFER_FALLBACK_STATIONS]
        if any(_seen_row(origin, station, train) for station in [destination, *changes]):
            return "first_train"
        if any(_seen_row(station, destination, train) for station in changes):
            return "second_train"
        return None

    def _before_boarding(self, now: datetime) -> None:
        trip = self.trip
        if trip.direction == "to_home" and self.last_fix.at_station:
            self._enter("waiting", True, now)
        self._refresh_plan(now)
        if trip.departed:
            left = _clock(now, trip.departed["origin_actual_departure_time"])
            quiet = self.last_fix.seen_at <= left
            still_there = self.last_fix.at_station and self.last_fix.seen_at > left + BOARD_GRACE
            if still_there or now - left > BOARD_UNDECIDED:
                trip.departed = None
            elif quiet or self.speed >= RIDING_SPEED_MPS:
                trip.plan, trip.departed = trip.departed, None
                self._enter("first_train", False, now)

    def _refresh_plan(self, now: datetime) -> None:
        """The next train they can make. When that changes because the train
        left, the old plan is kept: they may well be on it."""
        trip = self.trip
        origin, destination = trip.ends
        if trip.stage == "waiting":
            walk = 0
        else:
            walked = math.floor((now - trip.started).total_seconds() / 60)
            walk = max(0, WALK_TIMES.get(origin, DEFAULT_WALK_TIME_MINUTES) - walked)
        fresh = get_commute(origin, destination, preferred_transfer=DEFAULT_TRANSFER_STATION, walk_time=walk)
        old = trip.plan
        if old and not old.get("is_cancelled") and fresh.get("origin_train") != old.get("origin_train"):
            left = _clock(now, old["origin_actual_departure_time"])
            if left and left <= now:
                trip.departed = old
        if "error" not in fresh:
            trip.plan = fresh

    def _on_first_train(self, now: datetime) -> None:
        plan = self.trip.plan
        if not plan or plan.get("trip_type") != "transfer":
            self._refresh_ride()  # a direct train: the next thing to happen is arriving
            return
        self._refresh_connection()
        plan = self.trip.plan
        reached = _clock(now, plan.get("origin_arrival_time"), plan.get("origin_delay_minutes") or 0)
        if reached and now >= reached:
            self._enter("changing", False, now)

    def _changing(self, now: datetime) -> None:
        # Checked before refreshing: once the train leaves, SEPTA lists the next.
        leaves = _clock(now, self.trip.plan.get("connection_actual_departure_time"))
        if leaves and now >= leaves + BOARD_GRACE:
            self._enter("second_train", False, now)
        elif leaves and now < leaves:
            self._refresh_connection()

    def _refresh_ride(self) -> None:
        """On the last train: when it gets in, from its live delay. The planned
        arrival stays the one from when they set out, so a missed connection
        still counts as late."""
        trip, train = self.trip, self.trip.train
        if not train or not self._has_live_delay(train):
            return
        ride = get_trip_for_boarded_train(train, *trip.ends, DEFAULT_TRANSFER_STATION)
        if not ride or ride.get("trip_type") == "transfer":
            return
        planned = (trip.plan or {}).get("planned_arrival_time")
        if planned:
            late = max(0, round(minutes_between(parse_time(ride["actual_arrival_time"]), parse_time(planned))))
            ride = {**ride, "planned_arrival_time": planned, "total_delay_minutes": late,
                    "delayed": late >= SIGNIFICANT_DELAY_MINUTES}
        trip.plan = ride

    @staticmethod
    def _has_live_delay(train: str) -> bool:
        """TrainView lists a train it can't see as parked at its first stop, with
        a delay that climbs by the minute. Its last believable delay is kept."""
        return not _fetch_live_train_metadata(train).get("position_unknown")

    def _refresh_connection(self) -> None:
        plan = self.trip.plan
        if not self._has_live_delay(plan.get("origin_train")):
            return
        update = get_connection_update(plan, self.trip.ends[1], fallback_late=plan.get("origin_delay_minutes"))
        if "error" not in update:
            self.trip.plan = update

    # --- log ------------------------------------------------------------------

    def _enter(self, stage: str, confirmed: bool, now: datetime) -> None:
        trip = self.trip
        if stage == trip.stage:
            if confirmed and not trip.confirmed:
                trip.confirmed = True
                self._log_stage(now)
            return
        if STAGES.index(stage) < STAGES.index(trip.stage):
            return
        trip.stage, trip.confirmed = stage, confirmed
        self._log_stage(now)

    def _log_stage(self, now: datetime) -> None:
        trip = self.trip
        trip.stages.append((trip.stage, trip.confirmed))
        age = max(0, round((now - self.last_fix.seen_at).total_seconds() / 60))
        log.info("%s %s: %s (%s), last fix %d min old", now.strftime("%b %d %H:%M"), trip.direction,
                 trip.stage, "confirmed" if trip.confirmed else "assumed", age)

    def _finish(self, how: str, when: datetime) -> None:
        trip = self.trip
        log.info("%s %s: %s after %d min, %d fixes, longest gap %d min",
                 when.strftime("%b %d %H:%M"), trip.direction, how,
                 round((when - trip.started).total_seconds() / 60), trip.fixes,
                 round(trip.longest_gap.total_seconds() / 60))
        self.trip = self.left_from = self.left_at = self._beside = self.train = None


tracker = TripTracker()


def current() -> dict | None:
    """The trip under way (see _make_view), or None."""
    return tracker.view


def heading_home() -> dict | None:
    """The trip under way when it's the one home, or None."""
    view = tracker.view
    return view if view and view["direction"] == "to_home" else None


def arrived_today(direction: str, now: datetime) -> bool:
    return tracker.arrived == (direction, now.date())


def run_trip_tick() -> str | None:
    """Returns the direction of a trip that just started."""
    try:
        return tracker.tick(datetime.now())
    except Exception:  # top of a scheduled job: drop this trip rather than fail every minute
        log.exception("Trip tracking crashed; starting over")
        tracker.reset()
        return None


def status() -> dict:
    """The current stage and how old the last fix is, for checking by hand. No position."""
    trip, fix = tracker.trip, tracker.last_fix
    return {
        "trip": {"direction": trip.direction, "stage": trip.stage, "confirmed": trip.confirmed} if trip else None,
        "last_fix_age_minutes": round((datetime.now() - fix.seen_at).total_seconds() / 60) if fix else None,
    }
