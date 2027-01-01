"""When the backup container last finished an archive.

It writes the time to a small shared folder. The backend never sees the
archives themselves: they hold the CA and signing keys.
"""

import datetime
import os
from typing import Optional

from .clock import utcnow

STATUS_FILE = os.environ.get("BACKUP_STATUS_FILE", "/backup-status/last-backup")
try:
    INTERVAL_DAYS = max(1, int(os.environ.get("BACKUP_INTERVAL_DAYS") or 7))
except ValueError:
    INTERVAL_DAYS = 7  # what backup/entrypoint.sh falls back to


def last_backup() -> Optional[datetime.datetime]:
    try:
        with open(STATUS_FILE) as f:
            stamp = int(f.read().strip())
        return datetime.datetime.fromtimestamp(stamp, datetime.timezone.utc).replace(tzinfo=None)
    except (OSError, ValueError, OverflowError):
        return None


def is_overdue(last: Optional[datetime.datetime]) -> bool:
    """A day's grace on top of the interval, for a run that is retried."""
    return last is None or utcnow() - last > datetime.timedelta(days=INTERVAL_DAYS + 1)
