"""The backend's one clock.

Every timestamp this app stores or compares is UTC without a timezone
attached ("naive UTC"): the DateTime columns in models.py, the in-memory
session and link-state timers, and what the firmware and GUI are sent.
datetime.utcnow()/utcfromtimestamp() produced exactly that but are
deprecated in Python 3.12, so these two do the same job the supported way.
The one deliberate exception is door schedules, which are judged in the
configured local timezone (services.get_timezone()).
"""

import datetime


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)


def from_timestamp(seconds: float) -> datetime.datetime:
    """Unix seconds -> naive UTC."""
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).replace(tzinfo=None)
