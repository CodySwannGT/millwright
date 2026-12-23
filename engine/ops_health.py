"""Health probes and disposable telemetry. The immutable journal remains authoritative."""

import hashlib
import json
import os
import shutil
import socket
import stat
from pathlib import Path

from core import canonical, digest, now, require, safe
from ops import write

DEFAULTS = dict(
    max_bytes=0,
    log_bytes=256 * 1024,
    disk_floor=256 << 20,
    controller=False,
    max_idle=60,
    max_cache_age=604800,
    max_backup_age=86400,
)
TERMINAL = ("success", "failed", "empty")


def emergency(home, op):
    """Fail closed when even opening SQLite may require more space than available."""
    if not (home / "state.db").is_file() or home.stat().st_uid != os.getuid() or home.stat().st_mode & 0o077:
        return None
    free = shutil.disk_usage(home).free
    if free >= 256 * 1024:
        return None
    if op == "tick":
        return dict(state="held", reason="storage_pressure", journal_available=False)
    return dict(alerts=[["low_disk"], ["journal_unavailable"]], time=now(), free=free,
                storage=dict(paused=True, automatic=True, free=free), journal_available=False)


def limits(c, a):
    prior = c.get("health_policy", "limits", {})
    policy = {k: a.get(k, prior.get(k, v)) for k, v in DEFAULTS.items()}
    require(
        all(type(policy[k]) is type(v) and policy[k] >= 0 for k, v in DEFAULTS.items())
        and 256 <= policy["log_bytes"] <= 4 << 20
        and policy["max_idle"] > 0,
        "INVALID_HEALTH_POLICY",
    )
    return policy


def footprint(c):
    """Count private logical bytes without crossing symlinks or charging hard links twice."""
    usage, seen = {}, set()

    def visit(fd, area):
        # Count files before descending so a hard link at the root retains
        # its prior attribution. Open directories relative to the parent.
        children = []
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    children.append(entry.name)
                    continue
                try:
                    s = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(s.st_mode):
                    key = (s.st_dev, s.st_ino)
                    if key not in seen:
                        seen.add(key)
                        group = area or "authority"
                        usage[group] = usage.get(group, 0) + s.st_size
        return iter(children)

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    stack = [(os.open(c.home, flags), None, None)]
    try:
        while stack:
            fd, area, children = stack[-1]
            if children is None:
                children = visit(fd, area)
                stack[-1] = fd, area, children
            name = next(children, None)
            if name is None:
                stack.pop()
                os.close(fd)
            else:
                # A vanished file can be log rotation. A missing subtree
                # leaves the total unknown, just like a denied directory.
                stack.append((os.open(name, flags, dir_fd=fd), area or name, None))
    finally:
        for fd, _, _ in reversed(stack):
            os.close(fd)
    return usage


def measure(c):
    try:
        return footprint(c), []
    except OSError:
        return {}, [["storage_measurement_unavailable"]]


def pressure(c, policy, apply=False, detailed=False, measured=None):
    if measured is None:
        measured = measure(c) if policy["max_bytes"] or detailed else ({}, [])
    usage, alerts = measured
    free = shutil.disk_usage(c.home).free
    if free < policy["disk_floor"]:
        alerts.append(["low_disk"])
    used = sum(usage.values())
    if policy["max_bytes"] and used >= policy["max_bytes"]:
        alerts.append(["storage_ceiling"])
    state = c.need("system", "instance")
    hold = c.get("health_hold", "storage", {})
    if apply:
        if alerts and not state["paused"]:
            state = c.call("pause", dict(expected=state["rev"], reason="storage"))
            hold = c.put("health_hold", "storage", dict(pause_rev=state["rev"], causes=alerts))
        elif not alerts and hold.get("pause_rev"):
            # Never clear an operator hold placed during pressure, even if already paused.
            if state["paused"] and state["rev"] == hold["pause_rev"]:
                state = c.call("resume", dict(expected=state["rev"]))
            hold = c.put("health_hold", "storage", dict(pause_rev=None, causes=[]))
    return dict(
        alerts=alerts,
        free=free,
        bytes=used,
        by_area=usage,
        paused=state["paused"],
        automatic=state["paused"] and hold.get("pause_rev") == state["rev"],
    )


def admission_held(c):
    """Record the first pressure cycle, then stop allocating journal entries until recovery."""
    return bool(pressure(c, limits(c, {}), apply=True)["alerts"])


def sample(c, policy, job):
    """Maintain only a bounded tail of sanitized samples, never prune operator logs."""
    directory = c.home / "logs"
    ring = directory / "scheduler.jsonl"
    try:
        if directory.resolve() != directory or not directory.is_dir():
            return
        sample = canonical(dict(
            run=digest(job["id"]), time=job["time"], stage=job["stage"], due=job["due"]
        )).encode() + b"\n"
        previous = c.get("telemetry", "scheduler")
        data = b""
        if ring.exists() or ring.is_symlink():
            s = ring.lstat()
            if not (stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and previous
                    and s.st_size <= 4 << 20 and digest(ring.read_bytes()) == previous["sha256"]):
                return
            data = ring.read_bytes()
        data += sample
        if len(data) > policy["log_bytes"]:
            data = data[-policy["log_bytes"]:].partition(b"\n")[2]
        write(ring, data)
        # This is a rebuildable cache. Its checksum belongs to the same transaction
        # as the canonical schedule sample, so interruption becomes visible.
        from metric_events import host_sample

        stamp = now()
        sampled = (previous or {}).get("sampled", 0)
        capture = stamp - sampled >= 300 or sampled > stamp
        c.put("telemetry", "scheduler", dict(sha256=digest(data), bytes=len(data), time=stamp, last=digest(job),
                                             sampled=stamp if capture else sampled,
                                             host=host_sample(c.home) if capture else None))
    except OSError:
        # A full or read-only log filesystem cannot suppress the terminal ledger event.
        return


def schedule(c, a):
    stage = a["stage"]
    rec = c.get("schedule", a["id"])
    require(isinstance(a["id"], str) and 1 <= len(a["id"]) <= 256, "INVALID_ID")
    require(stage in {"expected", "started", "progress", *TERMINAL}, "INVALID_STAGE")
    require(
        (rec is None and stage == "expected")
        or (rec and rec["stage"] == "expected" and stage == "started")
        or (rec and rec["stage"] in ("started", "progress") and stage in ("progress", *TERMINAL)),
        "INVALID_SEQUENCE",
    )
    t = a.get("time", now())
    due = (rec or a)["due"]
    require(
        type(due) is int and 0 <= due < 2**63 and type(t) is int
        and (not rec or t >= rec["time"]) and 0 <= t <= now() + 60,
        "INVALID_TIME",
    )
    blocked = dict(blocked=safe(a["blocked"])) if stage == "empty" and "blocked" in a else {}
    job = c.put("schedule", a["id"], dict(stage=stage, time=t, due=due, **blocked))
    policy = limits(c, {})
    if stage == "started" and a["id"].startswith("scheduler-"):
        pressure(c, policy, apply=True)
    if stage in TERMINAL:
        sample(c, policy, job)
    return job


def online(c):
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(0.2)
            s.connect(str(c.home / "mw.sock"))
            return True
    except OSError:
        return False


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def investigate(c, policy, deep):
    alerts = []
    stamp = now()
    # Order only row IDs before fetching the payloads. The primary key
    # orders random job IDs, while a table scan also reads unrelated rows.
    rows = c.db.execute(
        "SELECT data FROM records WHERE rowid IN "
        "(SELECT rowid FROM records WHERE kind='schedule') ORDER BY rowid"
    )
    runs = 0
    latest = None
    terminals = 0
    last_terminal = None
    blocked = None
    for row in rows:
        runs += 1
        r = json.loads(row[0])
        if any(type(r.get(k)) is not int or r[k] < 0 for k in ("due", "time")) or r["time"] > stamp + 60:
            alerts.append(["invalid_clock", r["id"]])
            continue
        if r["stage"] == "failed" or (r["stage"] not in TERMINAL and r["due"] < stamp):
            alerts.append(["missed_or_failed", r["id"]])
        if r["stage"] in TERMINAL:
            terminals += 1
            # Context.all orders by insertion rowid. Updating the terminal record
            # replaces its row even when multiple jobs complete in one second.
            last_terminal = r
            if r["id"].startswith("scheduler-"):
                blocked = r.get("blocked")
        if r["id"].startswith("scheduler-") and (not latest or latest["time"] <= r["time"]):
            latest = r
    if blocked:
        alerts.append([blocked, "scheduler"])
    if policy["controller"] or c.need("system", "instance")["autonomous"]:
        if not online(c):
            alerts.append(["controller_disconnected"])
        if not latest:
            alerts.append(["missing_scheduler_proof"])
        elif latest["stage"] in TERMINAL and latest["time"] < stamp - policy["max_idle"]:
            alerts.append(["stale_scheduler_proof"])
    ring = c.home / "logs" / "scheduler.jsonl"
    telemetry = c.get("telemetry", "scheduler", {})
    if terminals:
        try:
            valid = (telemetry.get("last") == digest(last_terminal)
                     and ring.parent.resolve() == ring.parent and not ring.is_symlink() and ring.is_file()
                     and ring.stat().st_size == telemetry.get("bytes")
                     and digest(ring.read_bytes()) == telemetry["sha256"])
        except OSError:
            valid = False
        if not valid:
            alerts.append(["missing_or_changed_telemetry"])
        elif telemetry["bytes"] > policy["log_bytes"]:
            alerts.append(["log_rotation_due"])
    for kind in ("binding", "grant", "access", "profile"):
        for r in c.all(kind):
            if not r.get("enabled", True):
                continue
            if "expires" in r and (type(r["expires"]) is not int or r["expires"] < stamp + 3600):
                alerts.append(["expiring", kind, r["id"]])
            if kind == "grant":
                try:
                    key = (c.home / "keys" / r["file"]).lstat()
                    if not stat.S_ISREG(key.st_mode) or key.st_mode & 0o077 or key.st_size == 0:
                        alerts.append(["unsafe_credential", r["id"]])
                except OSError:
                    alerts.append(["missing_credential", r["id"]])
    for r in c.all("attempt"):
        if r.get("state") == "active":
            worker = c.get("worker", r["worker"], {})
            if (r.get("expires", 0) < stamp or not worker.get("enabled")
                    or worker.get("generation") != r.get("generation")):
                alerts.append(["orphan_job", r["id"]])
    for record in c.all("qualification"):
        if record["state"] not in ("running", "interrupted"):
            continue
        suite = c.get("suite", record["suite"])
        if (suite and suite["until"] > stamp and (record["state"] == "interrupted"
                or suite["state"] == "interrupted"
                or (suite["state"] == "running" and suite["expires"] <= stamp))):
            alerts.append(["qualification_interrupted", record["id"]])
    for effect in c.all("effect"):
        if effect.get("state") == "uncertain":
            alerts.append(["effect_reconciliation", effect["id"]])
    for r in c.all("reservation"):
        if r["status"] == "reserved" and c.get("attempt", r["id"], {}).get("state") != "active":
            alerts.append(["orphan_reservation", r["id"]])
    for kind in ("cache", "index", "proof"):
        for r in c.all(kind):
            if r["updated"] < stamp - policy["max_cache_age"]:
                alerts.append(["stale_cache", kind, r["id"]])
            if kind == "proof" and r["state"] == "running" and stamp - r["updated"] > 600:
                alerts.append(["missing_verdict", r["id"]])
            hashes = [r["blob"]] if kind == "index" else r.get("evidence", [])
            for h in hashes:
                path = c.home / "artifacts" / h
                if not path.is_file() or path.is_symlink():
                    alerts.append(["missing_instrument_output", kind, r["id"], h])
                elif deep and checksum(path) != h:
                    alerts.append(["changed_instrument_output", kind, r["id"], h])
    backups = c.all("backup")
    latest_backup = max(backups, key=lambda r: r["updated"], default=None)
    if not latest_backup or latest_backup["updated"] < stamp - policy["max_backup_age"]:
        alerts.append(["backup_overdue"])
    elif deep:
        target = Path(latest_backup["output"])
        if not target.is_file() or target.is_symlink() or checksum(target) != latest_backup["sha256"]:
            alerts.append(["backup_unavailable", latest_backup["id"]])
    for tool in ["git", "docker", "age", "openssl"]:
        if not shutil.which(tool):
            alerts.append(["missing_tool", tool])
    return dict(alerts=alerts, last_scheduler_cycle=latest, runs=runs, terminal=terminals)


def monitor(c, op, a):
    if op == "schedule.record":
        return schedule(c, a)
    if op == "health.configure":
        require(set(a) <= {*DEFAULTS, "expected"}, "UNKNOWN_SETTING")
        return c.put("health_policy", "limits", limits(c, a), a.get("expected", 0))
    if op == "health.refresh":
        require(set(a) <= {"deep"}, "USE_CONFIGURED_LIMITS")
    policy = limits(c, a)
    measured = None
    if op == "health" and getattr(c, "observe_storage", False) and not policy["max_bytes"]:
        # The directory walk only reports usage. Keep the shared authority
        # fence but let the scheduler write. Read the ledger and its matching
        # telemetry together after reacquiring the transaction.
        c.unlock()
        try:
            measured = measure(c)
        finally:
            c.lock()
        require(c.need("system", "instance")["uuid"] == c.instance, "wrong_instance")
        policy = limits(c, a)
        if policy["max_bytes"] and not measured[1]:
            measured = None  # A newly configured ceiling needs a synchronized measurement.
    space = pressure(c, policy, apply=op == "health.refresh", detailed=True, measured=measured)
    report = investigate(c, policy, a.get("deep", False))
    report["alerts"].extend(space.pop("alerts"))
    report.update(storage=space, free=space["free"], policy=policy, time=now(), load=os.getloadavg())
    if a.get("heartbeat"):
        path = Path(a["heartbeat"])
        marker = dict(schema=1, source=digest(c.instance), time=now(), alert_count=len(report["alerts"]))
        if path.exists() or path.is_symlink():
            require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 1024
                    and json.loads(path.read_bytes()).get("source") == marker["source"], "UNOWNED_HEARTBEAT")
        write(path, canonical(marker))
    return report
