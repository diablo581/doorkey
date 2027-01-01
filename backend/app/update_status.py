"""The last monthly container update, as tools/host_update/doorkey-update.py
left it in a small shared folder. Read only: nothing here can start one."""

import datetime
import json
import os

from .clock import utcnow

STATUS_FILE = os.environ.get("UPDATE_STATUS_FILE", "/update-status/last.json")
MAX_AGE_DAYS = 40  # it runs monthly


def _time(value):
    """"2026-12-19T21:05:00Z" as naive UTC, or None."""
    try:
        return datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


def read() -> dict:
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError):
        data = {}
    finished = _time(data.get("finished"))
    return {
        "finished": finished,
        "status": str(data.get("status") or ""),
        "details": [str(line) for line in data.get("details") or []],
        "packages": None if data.get("packages") is None else [str(p) for p in data["packages"]],
        "next_run": _time(data.get("next_run")),
        "ok": finished is not None and data.get("status") == "OK"
        and utcnow() - finished <= datetime.timedelta(days=MAX_AGE_DAYS),
    }
