"""Small time-parsing/formatting helpers shared across modules."""
import re
from datetime import datetime


def parse_time(t: str) -> datetime:
    """Parse SEPTA's '2:03PM' style strings. Returned datetime is anchored
    to year 1900 (strptime's default) - only .hour/.minute should be trusted."""
    return datetime.strptime(t, "%I:%M%p")


# SEPTA sends 999 minutes when it has no delay for a train (seen while a line
# was suspended): a placeholder, not a delay. It is read as unknown.
DELAY_PLACEHOLDER_MINUTES = 999


def parse_delay_minutes(delay_str: str) -> int:
    """Convert SEPTA's delay string into minutes. 'On time' -> 0, '5 mins' -> 5.
    Unreadable text and the 999 placeholder give 0; is_delay_unknown flags them."""
    if not delay_str or "on time" in delay_str.lower():
        return 0
    match = re.search(r"(\d+)", delay_str)
    if not match or int(match.group(1)) >= DELAY_PLACEHOLDER_MINUTES:
        return 0
    return int(match.group(1))


def is_cancelled_delay(delay_str: str) -> bool:
    """SEPTA puts cancellations in the delay field ('Cancelled', 'Suspended')."""
    text = str(delay_str or "").lower()
    return "cancel" in text or "suspend" in text


def is_delay_unknown(delay_str: str) -> bool:
    """True when SEPTA sent delay text we can't turn into minutes. parse_delay_minutes
    reads that as 0, so callers must not present it as 'on time'."""
    text = str(delay_str or "").strip().lower()
    if not text or "on time" in text or is_cancelled_delay(text):
        return False
    match = re.search(r"(\d+)", text)
    return match is None or int(match.group(1)) >= DELAY_PLACEHOLDER_MINUTES


def format_time_no_leading_zero(dt: datetime) -> str:
    """Format a datetime as '2:03PM' (no leading zero), cross-platform safe."""
    return dt.strftime("%I:%M%p").lstrip("0")


def anchor_to_today(reference_now: datetime, time_of_day: datetime) -> datetime:
    """Take a datetime that only has a meaningful hour/minute (e.g. from
    parse_time, which defaults to year 1900) and re-anchor it to today's date."""
    return reference_now.replace(
        hour=time_of_day.hour, minute=time_of_day.minute, second=0, microsecond=0
    )


def is_recent(date_str: str, days: int = 3) -> bool:
    """Check whether a SEPTA 'last_updated' timestamp falls within the last N days."""
    try:
        parsed = datetime.strptime(date_str.strip(), "%b %d %Y %I:%M%p")
        return (datetime.now() - parsed).days <= days
    except (ValueError, AttributeError):
        return False
