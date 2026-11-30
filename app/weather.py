"""Commute-window-aware weather with in-memory resilient fallback cache."""
import logging
import time
from collections import Counter
from datetime import datetime
import requests

from app.config import (
    WEATHER_LAT, WEATHER_LON, WEATHER_WINDOW_START, WEATHER_WINDOW_END,
    WMO_CODES, SEVERE_CODES, FREEZING_CODES, SNOW_CODES, MORNING_START, MORNING_END, AFTERNOON_START, AFTERNOON_END,
)

log = logging.getLogger(__name__)

_WEATHER_CACHE = {}
WEATHER_FRESH_SECONDS = 600       # reuse a fetch this recent without calling Open-Meteo
WEATHER_CACHE_TTL_SECONDS = 3600  # on failure, serve a fetch up to this old, marked stale


# Open-Meteo now and then labels an hour of plain rain as snow or freezing
# rain. Above this temperature neither can reach the ground, so such an hour
# is read as the matching kind of rain.
FROZEN_MAX_TEMP_F = 40
RAIN_INSTEAD = {71: 61, 73: 63, 75: 65, 77: 61, 85: 80, 86: 82, 56: 51, 57: 55, 66: 61, 67: 65}


def _now() -> datetime:
    """Wall-clock time; a separate function so tests can freeze it."""
    return datetime.now()


def _believable_code(code, temp_f):
    if temp_f is not None and temp_f > FROZEN_MAX_TEMP_F:
        return RAIN_INSTEAD.get(code, code)
    return code


def _find_severe(hours):
    hits = [h for h in hours if h["code"] in SEVERE_CODES]
    return hits[0] if hits else None


def _hour_label(hour: int) -> str:
    return f"{hour % 12 or 12}{'AM' if hour < 12 else 'PM'}"


RAIN_LIKELY_PERCENT = 50


def _commute_warning(hours) -> str | None:
    """Short phrase for a push or dashboard line, e.g. 'Heavy rain around 5PM'
    or 'Rain likely (60%)'. None when the commute window looks dry."""
    severe = _find_severe(hours)
    if severe:
        return f"{SEVERE_CODES[severe['code']]} around {_hour_label(severe['hour'])}"
    chance = max((h["precip_chance"] or 0 for h in hours), default=0)
    if chance >= RAIN_LIKELY_PERCENT:
        return f"Rain likely ({chance}%)"
    return None


def get_weather() -> dict:
    now = time.time()
    params = {
        "latitude": WEATHER_LAT,
        "longitude": WEATHER_LON,
        "hourly": "temperature_2m,precipitation,precipitation_probability,weather_code",
        "temperature_unit": "fahrenheit",
        "forecast_days": 1,
        "timezone": "America/New_York",
        "current_weather": "true",
    }
    
    data = None
    stale = False

    # Home Assistant polls the dashboard every 30 s, and the day's forecast
    # barely moves, so reuse a recent fetch instead of calling Open-Meteo.
    cached = _WEATHER_CACHE.get("latest")
    if cached and (now - cached[1]) < WEATHER_FRESH_SECONDS:
        return _summarize(cached[0], stale=False)

    try:
        response = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=8)
        response.raise_for_status()
        payload = response.json()
        # Open-Meteo errors come back as {"error": true, "reason": ...};
        # treat anything without hourly data as a failure.
        if not isinstance(payload, dict) or "hourly" not in payload:
            raise ValueError(f"unexpected weather payload: {str(payload)[:200]}")
        data = payload
        _WEATHER_CACHE["latest"] = (data, now)
    except (requests.RequestException, ValueError) as e:
        log.warning("Open-Meteo failed: %s", e)

    if not data and "latest" in _WEATHER_CACHE:
        cached_data, cached_at = _WEATHER_CACHE["latest"]
        if (now - cached_at) <= WEATHER_CACHE_TTL_SECONDS:
            data = cached_data
            stale = True

    if not data:
        return {"error": "Weather service unavailable"}
    return _summarize(data, stale)


def _summarize(data: dict, stale: bool) -> dict:
    hourly = data.get("hourly", {})
    current = data.get("current_weather", {})
    current_temp = current.get("temperature")

    times = hourly.get("time", [])
    temps = hourly.get("temperature_2m", [])
    precip = hourly.get("precipitation", [])
    precip_probs = hourly.get("precipitation_probability", [])
    codes = hourly.get("weather_code", [])

    day_window = []
    for i, t in enumerate(times):
        hour = int(t.split("T")[1].split(":")[0])
        if WEATHER_WINDOW_START <= hour <= WEATHER_WINDOW_END:
            day_window.append({
                "time": t,
                "hour": hour,
                "temp": temps[i],
                "precip": precip[i],
                "code": _believable_code(codes[i], temps[i]),
                "precip_chance": precip_probs[i] if i < len(precip_probs) else 0,
            })

    if not day_window:
        return {"error": "No forecast data for window"}

    max_temp = max(h["temp"] for h in day_window)
    min_temp = min(h["temp"] for h in day_window)
    max_precip_chance = max((h["precip_chance"] for h in day_window), default=0)

    code_counts = Counter(h["code"] for h in day_window)
    most_common_code = code_counts.most_common(1)[0][0]
    condition = WMO_CODES.get(most_common_code, "Unknown")

    morning_window = [h for h in day_window if MORNING_START <= h["hour"] <= MORNING_END]
    evening_window = [h for h in day_window if AFTERNOON_START <= h["hour"] <= AFTERNOON_END]

    morning_temp = round(sum(h["temp"] for h in morning_window) / len(morning_window)) if morning_window else min_temp
    evening_temp = round(sum(h["temp"] for h in evening_window) / len(evening_window)) if evening_window else max_temp

    morning_severe = _find_severe(morning_window)
    evening_severe = _find_severe(evening_window)

    warnings = []
    if morning_severe:
        warnings.append(
            f"{SEVERE_CODES[morning_severe['code']]} around "
            f"{morning_severe['time'].split('T')[1]} during morning commute"
        )
    if evening_severe:
        warnings.append(
            f"{SEVERE_CODES[evening_severe['code']]} around "
            f"{evening_severe['time'].split('T')[1]} during evening commute"
        )

    # The clothing tip is for getting ready to commute, so a commute that is
    # over no longer counts: a wet morning shouldn't still say "umbrella" at
    # 3 PM. After the evening commute it keeps showing the evening's tip.
    hour = _now().hour
    windows = ((morning_window, MORNING_END), (evening_window, AFTERNOON_END))
    commute_hours = [h for window, end in windows if hour <= end for h in window] or evening_window
    first_hour = commute_hours[0]["hour"] if commute_hours else 0
    precip_ahead = sum(h["precip"] for h in day_window if h["hour"] >= first_hour)

    commute_rain = any(h["precip"] > 0 or h["precip_chance"] >= 40 for h in commute_hours)
    needs_umbrella = bool(_find_severe(commute_hours)) or commute_rain or (precip_ahead > 0.05)

    temp_spread = evening_temp - morning_temp

    commute_codes = {h["code"] for h in commute_hours}

    if commute_codes & FREEZING_CODES:
        attire = "Freezing rain, icy footing: boots + warm coat 🧊"
    elif commute_codes & SNOW_CODES:
        attire = "Snow: boots + heavy coat ❄️"
    elif needs_umbrella:
        attire = "Raincoat + umbrella ☔"
    elif temp_spread >= 18 and morning_temp < 60:
        attire = f"Chilly AM ({morning_temp}°F) → Warm PM ({evening_temp}°F): Wear layers 🧥"
    elif morning_temp >= 75:
        attire = "Summer / light attire ☀️"
    elif morning_temp >= 65:
        attire = "T-shirt / light clothes 👕"
    elif morning_temp >= 50:
        attire = "Light jacket / sweater 🧥"
    elif morning_temp >= 38:
        attire = "Warm coat / sweater 🧶"
    else:
        attire = "Heavy winter coat 🥶"

    return {
        "high_f": round(max_temp),
        "low_f": round(min_temp),
        "morning_temp_f": morning_temp,
        "evening_temp_f": evening_temp,
        "condition": condition,
        "needs_umbrella": needs_umbrella,
        "attire_suggestion": attire,
        "commute_warnings": warnings,
        "hourly_detail": day_window,
        "current_temp_f": round(current_temp) if current_temp is not None else None,
        "precip_chance": max_precip_chance,
        "morning_warning": _commute_warning(morning_window),
        "evening_warning": _commute_warning(evening_window),
        "weather_stale": stale,
    }