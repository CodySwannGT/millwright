"""Health probes and disposable telemetry. The immutable journal remains authoritative."""

import hashlib
import json
import os
import shutil
import socket
import stat
from pathlib import Path

from core import canonical, digest, now, require, safe
import blind_checks
import faults
import machine_room
import spend_cap
import upstream
from ops import pending_publications, write

HOST_INTERVAL = 300
MAX_POLL_WAIT = 15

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


def unchanged(c):
    """Only defer a service poll that immediately follows its own complete, unblocked idle cycle."""
    until = c.poll.get("until")
    event = c.db.execute("SELECT kind,id,hash,data FROM events ORDER BY seq DESC LIMIT 1").fetchone()
    if not event or event[:3] != ("telemetry", "scheduler", c.poll.get("hash")):
        return False
    last = c.get("telemetry", "scheduler", {})
    return (type(last.get("time")) is int and type(until) is int
            and last["time"] <= now() < until <= last["time"] + MAX_POLL_WAIT
            and json.loads(event["data"])["body"] == last)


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
        from metric_events import host_sample, idle_seconds

        stamp, idle = now(), idle_seconds()
        seen = (previous or {}).get("idle", [])
        if idle is not None and (not seen or not 0 <= stamp - seen[-1][0] < 30):
            seen = [*seen[-1:], [stamp, idle]]
        sampled = (previous or {}).get("sampled", 0)
        capture = stamp - sampled >= HOST_INTERVAL or sampled > stamp
        c.wake_by((stamp if capture else sampled) + HOST_INTERVAL)
        if capture:
            machine_room.look(c, stamp)
        c.put("telemetry", "scheduler", dict(sha256=digest(data), bytes=len(data), time=stamp, last=digest(job),
                                             sampled=stamp if capture else sampled, idle=seen,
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


def instrument_outputs(home, verify):
    """Check each content address once, relative to the opened artifact directory."""
    missing = "missing_instrument_output"
    if not verify:
        return {}
    root = home / "artifacts"
    try:
        directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return dict.fromkeys(verify, missing)
    faults = {}
    try:
        for h, rehash in verify.items():
            try:
                before = os.stat(h, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(before.st_mode):
                    faults[h] = missing
                elif rehash:
                    fd = os.open(h, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                    with os.fdopen(fd, "rb") as stream:
                        if before != os.fstat(fd) or hashlib.file_digest(stream, "sha256").hexdigest() != h:
                            faults[h] = "changed_instrument_output"
                        elif not os.path.samestat(before, os.stat(h, dir_fd=directory, follow_symlinks=False)):
                            faults[h] = missing
            except OSError:
                faults[h] = missing
        if not os.path.samestat(os.fstat(directory), root.lstat()):
            return dict.fromkeys(verify, missing)
    except OSError:
        return dict.fromkeys(verify, missing)
    finally:
        os.close(directory)
    return faults


def instruments(c, stamp, max_age, deep, alerts):
    """Keep age actionable until both commissioning provenance and all bytes are known."""
    from commission_history import historical

    rows = [(kind, r) for kind in ("cache", "index", "proof") for r in c.all(kind)]
    cutoff = stamp - max_age
    old = [["stale_cache", kind, r["id"]] for kind, r in rows if r["updated"] < cutoff]
    retired = {(kind, key) for _, kind, key in historical(c, old)}
    verify = {}
    outputs = {}
    for kind, row in rows:
        key = (kind, row["id"])
        if kind == "index":
            refs = [(name, row.get(name)) for name in ("blob", "inventory", "readiness")
                    if name == "blob" or name in row]
        else:
            evidence = row.get("evidence", [])
            refs = [("evidence", h) for h in evidence] if isinstance(evidence, list) else [("evidence", None)]
        outputs[key] = {}
        for name, h in refs:
            if not isinstance(h, str) or len(h) != 64 or any(x not in "0123456789abcdef" for x in h):
                outputs[key][name] = "missing_instrument_output"
            else:
                outputs[key][h] = None
                verify[h] = deep or key in retired or verify.get(h, False)

    faults = instrument_outputs(c.home, verify)
    history = []
    for kind, row in rows:
        key = (kind, row["id"])
        refs = outputs[key]
        errors = [[error or faults[h], *key, h] for h, error in refs.items() if error or h in faults]
        if row["updated"] < cutoff:
            target = history if key in retired and refs and not errors else alerts
            target.append(["stale_cache", *key])
        if kind == "proof" and row["state"] == "running" and stamp - row["updated"] > 600:
            alerts.append(["missing_verdict", row["id"]])
        alerts.extend(errors)
    return history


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
            # A key of a place outside may end whenever the owner wants. outside.list shows it. The factory works on.
            if not r.get("enabled", True) or r.get("outside"):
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
    for route in c.all("route"):
        if route.get("enabled") and "sync" in route["actions"]:
            sync = c.get("sync", route["id"])
            if sync and not sync.get("complete"):
                alerts.append(["sync_incomplete", route["id"]])
    for r in c.all("objective_reading"):
        if c.get("objective", r["id"], {}).get("rev") != r["revision"]:
            continue
        if r["state"] != "complete":
            alerts.append(["observation_" + r["state"], r["id"], *([r["reason"]] if "reason" in r else [])])
        if "newest_could_not_start" in r:
            alerts.append(["newest_could_not_start", r["id"], r["newest_could_not_start"]])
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
    for publication in pending_publications(c):
        alerts.append(["publication_reconciliation", publication["kind"], publication["id"]])
    for effect in c.all("effect"):
        if effect.get("state") == "uncertain":
            alerts.append(["effect_reconciliation", effect["id"]])
    for row in faults.fresh(c, stamp):
        alerts.append(["unexpected_error", row["kind"], row["of"], row["reason"], row["at"]])
    for r in c.all("reservation"):
        if r["status"] == "reserved" and c.get("attempt", r["id"], {}).get("state") != "active":
            alerts.append(["orphan_reservation", r["id"]])
    history = instruments(c, stamp, policy["max_cache_age"], deep, alerts)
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
    report = dict(alerts=alerts, last_scheduler_cycle=latest, runs=runs, terminal=terminals)
    if history:
        report["historical"] = history
    # Not an alert: the factory is well, and alerts hold up its updates.
    if blind := [dict(row, project=p["id"]) for p in c.all("project") for row in blind_checks.of(p.get("policy", {}))]:
        report["never_pass"] = blind
    if waits := upstream.report(c):
        report["not_sent"] = waits
    import follow
    if rows := [x for x in follow.report(c) if "problem" in x or "waits_for_a_merge" in x]:
        report["upstream"] = rows
    report.update(spend_cap.told(c))
    report["machine"] = machine_room.report(c)
    return report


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
