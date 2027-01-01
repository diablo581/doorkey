import datetime
import importlib.util
import json
from pathlib import Path

import pytest

from app import schemas, update_status
from app.clock import utcnow

SCRIPT = Path(__file__).resolve().parent.parent.parent / "tools/host_update/doorkey-update.py"


@pytest.fixture()
def script(tmp_path, monkeypatch):
    if not SCRIPT.exists():
        pytest.skip("not in the image build")
    spec = importlib.util.spec_from_file_location("doorkey_update", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STACK = str(tmp_path)
    monkeypatch.setattr(update_status, "STATUS_FILE", str(tmp_path / "data/update-status/last.json"))
    return module


def test_the_backend_reads_what_the_script_writes(script):
    script.packages = ["starlette 0.38.6 (backend): 14 known issue(s)"]
    script.save_status("OK", ["Updated: mosquitto."])
    out = schemas.UpdateStatusOut(**update_status.read())
    assert out.ok and out.status == "OK" and out.details == ["Updated: mosquitto."] and len(out.packages) == 1
    assert utcnow() - out.finished < datetime.timedelta(minutes=1) and out.next_run > utcnow()
    script.packages = None
    script.save_status("FAILED, rolled back", [])
    out = update_status.read()
    assert not out["ok"] and out["packages"] is None


def test_missing_broken_or_old_results_are_not_ok(tmp_path, monkeypatch):
    f = tmp_path / "last.json"
    monkeypatch.setattr(update_status, "STATUS_FILE", str(f))
    assert update_status.read()["finished"] is None
    for text in ("{", "[]"):
        f.write_text(text)
        assert not update_status.read()["ok"]
    f.write_text(json.dumps({"finished": "2026-01-04T09:00:00Z", "status": "OK"}))
    assert update_status.read()["finished"] and not update_status.read()["ok"]


def test_packages_date_keeps_the_other_settings(script, tmp_path):
    env = tmp_path / ".env"
    env.write_text("A=1\nB=x=y\n")
    assert script.set_packages_date("2027-01-01") is None
    assert script.set_packages_date("2027-02-01") == "2027-01-01"
    assert env.read_text() == "A=1\nB=x=y\nPACKAGES_AS_OF=2027-02-01\n" and env.stat().st_mode & 0o777 == 0o600
    script.set_packages_date(None)
    assert env.read_text() == "A=1\nB=x=y\n"


@pytest.mark.parametrize("now,then", [
    ("2026-12-19", "2027-01-03"), ("2027-01-03", "2027-01-03"), ("2027-01-04", "2027-02-07"), ("2027-07-31", "2027-08-01"),
])
def test_next_run_is_the_first_sunday(script, now, then):
    got = script.next_run(datetime.datetime.fromisoformat(now))
    assert got == datetime.datetime.fromisoformat(then + "T09:00:00")
