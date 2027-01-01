#!/usr/bin/env python3
"""Monthly update of the DoorKey containers on the host, with an emailed report.

Rebuilds every image on the newest base within its pinned line (postgres 16,
python 3.12, mosquitto 2, current nginx), restarts what changed, then checks
that the containers and the controllers are back. If they aren't, it puts the
old images back. Doors keep working from their saved lists throughout.

Python packages move to the newest release that is at least a week old and
inside the range in requirements.txt. The image builds run the tests, so a
package that breaks them stops the update before anything restarts. The report
lists packages that still have a known vulnerability.

    doorkey-update.py           run
    doorkey-update.py --check   checks and package report only; changes nothing
"""

import datetime
import fcntl
import json
import os
import smtplib
import ssl
import subprocess
import sys
import time
import traceback
import urllib.request
from email.message import EmailMessage

STACK = os.environ.get("DOORKEY_STACK", "/opt/stacks/dooraccesscontrol")
MAIL_TO = os.environ.get("MAIL_TO", "")
MAIL_FROM = os.environ.get("MAIL_FROM", "")
SMTP_HOST = os.environ.get("SMTP_HOST", "127.0.0.1")
GATEWAY_HEALTH = "https://127.0.0.1:8443/health"
PYTHON_SERVICES = ("backend", "pki", "firmware-builder")
PACKAGE_AGE_DAYS = 7  # time for a broken or hijacked release to be noticed and pulled
KEEP_DUMPS = 3
SETTLE_SECONDS = 12 * 60
report = []
packages = None  # with known vulnerabilities; None until checked


def log(line):
    print(line, flush=True)
    report.append(line)


def run(*cmd, timeout=120, check=True):
    r = subprocess.run(cmd, cwd=STACK, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd[:6])}: {(r.stderr or r.stdout).strip()[-600:]}")
    return r.stdout.strip()


def compose(*args, **kw):
    return run("docker", "compose", *args, **kw)


def sql(query):
    return compose("exec", "-T", "db", "psql", "-U", "doors", "doors", "-At", "-v", "ON_ERROR_STOP=1", "-c", query)


def containers():
    """service -> docker inspect of its container"""
    ids = compose("ps", "-aq").split()
    found = json.loads(run("docker", "inspect", *ids)) if ids else []
    return {c["Config"]["Labels"]["com.docker.compose.service"]: c for c in found}


def live_controllers(since_sql):
    return set(sql(f"select id from controllers where api_key is not null and last_heartbeat_at > {since_sql}").split())


def problems():
    """What is wrong with the containers right now."""
    out = []
    services = set(compose("config", "--services").split())
    now = containers()
    for name in sorted(services):
        state = now.get(name, {}).get("State", {})
        health = state.get("Health", {}).get("Status", "healthy")
        if state.get("Status") != "running" or health != "healthy":
            out.append(f"{name} is {state.get('Status', 'missing')}/{health}")
    if not out:
        try:
            # The certificate is from our own CA; only the answer matters here.
            with urllib.request.urlopen(GATEWAY_HEALTH, timeout=10, context=ssl._create_unverified_context()) as r:
                if r.status != 200:
                    out.append(f"the server answered {r.status}")
        except Exception as exc:
            out.append(f"the server doesn't answer: {exc}")
        if not compose("exec", "-T", "webgui", "wget", "-qO-", "http://127.0.0.1/", check=False):
            out.append("the GUI page doesn't load")
    return out


def restarts():
    return sum(c.get("RestartCount", 0) for c in containers().values())


def wait_until_well(expected_controllers):
    """(ok, text). Two good looks a minute apart with no restart between, and controllers heard from
    since now. One missing is reported but allowed: that is usually its Wi-Fi."""
    since = "'" + sql("select now() at time zone 'utc'") + "'"
    deadline = time.time() + SETTLE_SECONDS
    good = 0
    count = -1
    while True:
        try:
            last, count = count, restarts()
            bad = problems()
            missing = expected_controllers - live_controllers(since)
        except Exception as exc:
            bad, missing = [str(exc)], set(expected_controllers)
        well = not bad and len(missing) <= (1 if len(expected_controllers) > 2 else 0)
        if well and not missing:
            good = good + 1 if count == last else 1
            if good >= 2:
                return True, f"All containers are up and all {len(expected_controllers)} controllers are online."
        else:
            good = 0
        if time.time() > deadline:
            if well:
                return True, f"All containers are up. Controller {', '.join(sorted(missing))} has not been heard from."
            return False, "; ".join(bad) or f"controllers not heard from: {', '.join(sorted(missing))}"
        time.sleep(60 if good else 20)


def dump_database():
    folder = os.path.join(STACK, "backups")
    final = os.path.join(folder, f"pre-update-{datetime.datetime.now():%Y%m%d-%H%M%S}.sql.gz")
    old_mask = os.umask(0o077)
    try:
        subprocess.run(
            ["bash", "-o", "pipefail", "-c",
             'docker compose exec -T db pg_dump -U doors doors | gzip > "$1.partial"'
             ' && gunzip -c "$1.partial" | tail -n 20 | grep -q "database dump complete" && mv "$1.partial" "$1"',
             "dump", final], cwd=STACK, check=True, timeout=600)
    finally:
        os.umask(old_mask)
    for old in sorted(f for f in os.listdir(folder) if f.startswith("pre-update-"))[:-KEEP_DUMPS]:
        os.remove(os.path.join(folder, old))
    return final


def previous_tag(service):
    return f"doorkey-previous/{service}:latest"


def put_back(before):
    for image_id, ref in before.values():
        run("docker", "tag", image_id, ref)


def versions():
    out = {}
    for service, cmd in (("db", "postgres --version"), ("mosquitto", "mosquitto -h | head -1"),
                         ("gateway", "nginx -v 2>&1"), ("webgui", "nginx -v 2>&1"), ("backend", "python --version")):
        out[service] = compose("exec", "-T", service, "sh", "-c", cmd, check=False).splitlines()[:1]
    return {k: v[0] if v else "?" for k, v in out.items()}


def set_packages_date(value):
    """PACKAGES_AS_OF in .env, so later builds by hand get the same packages. None removes it.
    Returns the old value."""
    path = os.path.join(STACK, ".env")
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    old = [line.partition("=")[2] for line in lines if line.startswith("PACKAGES_AS_OF=")]
    lines = [line for line in lines if not line.startswith("PACKAGES_AS_OF=")]
    if value:
        lines.append(f"PACKAGES_AS_OF={value}")
    fd = os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(path + ".new", path)
    return old[-1] if old else None


def python_packages():
    """service -> {package: version}"""
    out = {}
    for service in PYTHON_SERVICES:
        pairs = [line.partition("==") for line in compose("exec", "-T", service, "pip", "freeze").splitlines()]
        out[service] = {name: version.split(";")[0].strip() for name, _, version in pairs if version}
    return out


def vulnerable_packages():
    """Asks osv.dev about our Python packages. Sends only public names and versions."""
    wanted = {}
    for service, found in python_packages().items():
        for pair in found.items():
            wanted.setdefault(pair, []).append(service)
    keys = list(wanted)
    body = json.dumps({"queries": [{"package": {"name": n, "ecosystem": "PyPI"}, "version": v} for n, v in keys]})
    req = urllib.request.Request("https://api.osv.dev/v1/querybatch", body.encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        results = json.load(r)["results"]
    return [f"{n} {v} ({', '.join(wanted[n, v])}): {len(res['vulns'])} known issue(s)"
            for (n, v), res in zip(keys, results, strict=True) if res.get("vulns")]


def report_packages():
    global packages
    try:
        found = packages = vulnerable_packages()
        log("")
        log("Python packages that still have a known vulnerability:" if found
            else "No Python package in use has a known vulnerability.")
        for line in found:
            log(f"  - {line}")
    except Exception as exc:
        log(f"Could not check the Python packages: {exc}")


def update():
    """Returns the word for the subject line."""
    bad = problems()
    if bad:
        log("Skipped: the system isn't healthy to begin with. " + "; ".join(bad))
        return "SKIPPED"
    if sql("select 1 from doors where lockdown_until > now() at time zone 'utc' or hold_until > now() at time zone 'utc'"):
        log("Skipped: a door is locked down or held open.")
        return "SKIPPED"
    controllers = live_controllers("(now() at time zone 'utc') - interval '5 minutes'")
    before = {name: (c["Image"], c["Config"]["Image"]) for name, c in containers().items()}
    old_versions, old_packages = versions(), python_packages()
    log(f"Database saved to {dump_database()}")

    stale = [run("docker", "image", "inspect", "-f", "{{.Id}}", previous_tag(s), check=False) for s in before]
    for service, (image_id, _) in before.items():
        run("docker", "tag", image_id, previous_tag(service))
    try:
        compose("pull", "-q", "--ignore-buildable", timeout=1800)
        as_of = f"{datetime.date.today() - datetime.timedelta(days=PACKAGE_AGE_DAYS)}"
        os.environ["PACKAGES_AS_OF"] = as_of  # beats .env until the new images have proved themselves
        compose("build", "-q", "--pull", timeout=3600)
        old_date = set_packages_date(as_of)
    except Exception:
        put_back(before)
        log("The new images could not be built. Nothing was restarted.")
        raise
    try:
        compose("up", "-d", "--no-build", timeout=900)
        ok, text = wait_until_well(controllers)
    except Exception as exc:
        ok, text = False, str(exc)
    if not ok:
        log(f"The update went wrong: {text}")
        put_back(before)
        set_packages_date(old_date)
        compose("up", "-d", "--no-build", timeout=900)
        ok, text = wait_until_well(controllers)
        log(("The old versions are back. " if ok else "PUTTING THE OLD VERSIONS BACK DID NOT HELP: ") + text)
        return "FAILED, rolled back" if ok else "FAILED, NEEDS ATTENTION"

    now = containers()
    changed = sorted(s for s in now if now[s]["Image"] != before.get(s, ("",))[0])
    log(f"Updated: {', '.join(changed)}." if changed else "Everything was already current.")
    for service, new in versions().items():
        if new != old_versions[service]:
            log(f"  - {service}: {old_versions[service]} -> {new}")
    for service, new in python_packages().items():
        old = old_packages[service]
        moved = [f"{n} {old.get(n, 'new')} -> {new.get(n, 'gone')}" for n in sorted({*old, *new}) if old.get(n) != new.get(n)]
        if moved:
            log(f"  - {service} packages: {', '.join(moved)}")
    log(text)
    # Last month's copies. Docker refuses any that are still in use.
    for image_id in set(filter(None, stale)) - {i for i, _ in before.values()} - {c["Image"] for c in now.values()}:
        run("docker", "image", "rm", image_id, check=False)
    return "OK"


def next_run(now):
    """First Sunday of the month at 09:00 UTC, as in doorkey-update.timer."""
    year, month = now.year, now.month
    while True:
        first = datetime.datetime(year, month, 1, 9)
        when = first + datetime.timedelta(days=(6 - first.weekday()) % 7)
        if when > now:
            return when
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)


def save_status(status, details):
    """For Settings -> System & Security in the GUI."""
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    folder = os.path.join(STACK, "data", "update-status")
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, "last.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"finished": f"{now:%Y-%m-%dT%H:%M:%SZ}", "status": status, "details": details,
                   "packages": packages, "next_run": f"{next_run(now):%Y-%m-%dT%H:%M:%SZ}"}, f, indent=1)
    os.replace(tmp, os.path.join(folder, "last.json"))


def send(status):
    if not MAIL_TO:
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = f"[DoorKey monthly update] {status}", MAIL_FROM, MAIL_TO
    msg.set_content("\n".join(report) + "\n\nScript: /usr/local/sbin/doorkey-update.py (doorkey-update.timer)\n")
    with smtplib.SMTP(SMTP_HOST, 25, timeout=30) as s:
        s.send_message(msg)


def main():
    if "--check" in sys.argv:
        log("; ".join(problems()) or "Healthy.")
        log(f"{len(live_controllers('''(now() at time zone 'utc') - interval '5 minutes' '''))} controllers online.")
        log(str(versions()))
        report_packages()
        return 0
    lock = open("/run/doorkey-update.lock", "w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        status = update()
    except Exception:
        status = "FAILED"
        log(traceback.format_exc())
    details = list(report)
    report_packages()
    try:
        save_status(status, details)
    except OSError as exc:
        log(f"Could not save the result for the GUI: {exc}")
    send(status)
    return 0 if status == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
