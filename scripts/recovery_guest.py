"""Run only inside the isolated rehearsal container. Inputs arrive through stdin."""

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import subprocess
import sys


def check(condition):
    if not condition:
        raise RuntimeError("restore verification failed")


def reconciliation(result):
    """Only counts leave the guest. A missing publication list cannot prove zero pending writes."""
    counts = {}
    for name in ("uncertain", "detached", "publications", "reference_conflicts"):
        # The restore record omits reference_conflicts when there are none.
        rows = result.get(name, [] if name == "reference_conflicts" else None)
        check(isinstance(rows, list))
        counts[name] = len(rows)
    return counts


def available(storage, floor):
    stats = os.statvfs("/scratch")
    check(os.stat("/scratch").st_dev == storage["device"] and stats.f_fsid == storage["filesystem"])
    free = stats.f_frsize * stats.f_bavail
    check(free >= storage[floor])
    return free


def timeout(signum, frame):
    raise TimeoutError("restore deadline")


def receive(source, archive, storage):
    with archive.open("xb") as out:
        if "incoming" not in storage:
            shutil.copyfileobj(source, out)
            return
        remaining = storage["incoming"]
        check(type(remaining) is int and remaining > 0)
        while remaining:
            data = source.read(min(remaining, 1024 * 1024))
            check(data and out.write(data) == len(data))
            remaining -= len(data)
        check(source.read(1) == b"")
        out.flush()
        os.fsync(out.fileno())
    # The host's last free-space observation cannot account for buffered writes here.
    return available(storage, "required")


def main():
    # A lost Docker client must not leave a stopped reader holding the volume forever.
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(1800)
    os.umask(0o077)
    msg = json.loads(sys.stdin.buffer.readline(32768))
    routine = msg.get("routine", {})
    root = Path("/scratch/drill" if routine.get("disk") else "/tmp/drill")
    if "storage" in routine:
        check(routine.get("disk") is True)
        storage = routine["storage"]
        start = available(storage, "required")
    root.mkdir()
    home = root / "controller"
    os.environ.update(MW_HOME=str(home), HOME=str(root))
    os.chdir(root)
    identity = Path("/tmp/key")
    with identity.open("x") as key:
        key.write(msg.pop("identity"))
    archive = root / "archive.age"
    ready = receive(sys.stdin.buffer, archive, routine.get("storage", {}))
    sealed = base64.b64decode(msg["marker"], validate=True)
    binding = json.loads(subprocess.check_output(["age", "-d", "-i", identity], input=sealed))
    check(re.fullmatch("[0-9a-f]{32}", binding["name"]) and re.fullmatch("[0-9a-f]{64}", binding["marker"]))
    authority = Path(routine.get("parent", "/srv/millwright")) / ".mw-fences" / binding["name"]
    authority.parent.mkdir(parents=True, exist_ok=True)
    authority.write_text(binding["marker"])

    def call(*args):
        result = json.loads(subprocess.check_output(["millwright", *args]))
        check(result["ok"])
        return result["result"]

    check(call("setup")["uuid"] != msg["controller"])
    result = call("restore", "--file", archive, "--identity", identity, "--sha256", msg["sha256"])
    identity.unlink()
    check(result["source"] == msg["sha256"] and result["instance"] == msg["controller"])
    check(authority.read_text() != binding["marker"])
    s = call("status")["instance"]
    check(s["uuid"] == msg["controller"] and s["paused"] and not s["autonomous"])
    audit = call("audit", "verify")
    with sqlite3.connect(home / "state.db") as db:
        check(db.execute("pragma integrity_check").fetchone()[0] == "ok")
        check(db.execute("select count(*) from events").fetchone()[0] == audit["count"] > 0)
    for kind, field in (("worker", "qualified"), ("route", "enabled"), ("grant", "enabled")):
        check(not any(item[field] for item in call("list", "--kind", kind)))
    check(not any(item["state"] == "active" for item in call("list", "--kind", "attempt")))
    extra = {}
    if routine:
        check(subprocess.check_output(["millwright", "--version"]).decode().strip() == routine["version"])
        # The isolated guest has no scheduler or earlier exports. Only inspect restored evidence.
        alerts = call("health", "--deep")["alerts"]
        check(not any(a[0] in ("missing_instrument_output", "changed_instrument_output") for a in alerts))
        projects = call("list", "--kind", "project", "--workloads", "true")
        pins = []
        for project in projects:
            for name, path in project["mirrors"].items():
                mirror = Path(path)
                check(mirror.resolve() == mirror and mirror.is_relative_to(home / "repos"))
                git = ["git", "--no-replace-objects", "-C", mirror]
                ref = "refs/heads/" + project["branch"]
                pin = subprocess.check_output([*git, "rev-parse", "--verify", ref + "^{commit}"])
                pins.append([project["id"], name, ref, pin.decode().strip()])
                subprocess.run([*git, "fsck", "--full", "--no-dangling"], check=True, stdout=subprocess.DEVNULL)
        heads = json.dumps(sorted(pins), separators=(",", ":")).encode()
        extra = dict(projects=len(projects), mirrors=len(pins), heads_sha256=hashlib.sha256(heads).hexdigest())
        extra["snapshot_audit"] = result["snapshot_audit"]
        if "storage" in routine:
            extra["storage"] = dict(storage, start=start, finish=available(storage, "reserve"))
            if ready is not None:
                extra["storage"]["ready"] = ready
    print(json.dumps(dict(controller=s["uuid"], sha256=result["source"], events=audit["count"],
                          paused=True, **reconciliation(result), **extra)))


if __name__ == "__main__":
    main()
