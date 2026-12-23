#!/usr/bin/env python3
"""Keep the old runtime while work is active. Run under launchd/systemd."""

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path


def call(exe, *args):
    out = subprocess.run([exe, *args], capture_output=True, timeout=45, check=True)
    return json.loads(out.stdout)["result"]


def instance(exe):
    # A switch only needs the pause and its revision here.
    row = call(exe, "record", "--kind", "system", "--id", "instance")
    if (not isinstance(row, dict) or type(row.get("paused")) is not bool
            or type(row.get("rev")) is not int or row["rev"] < 1):
        raise ValueError("invalid_instance")
    return row


SOURCE = Path(__file__).resolve()
LOADED = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
MARKER = ".supervisor.json"
RETRY = 15
RELOAD = False  # Only the program itself replaces its process, never code that imports it.


def started():
    """When this process started, as the updater reads it from /proc. None where there is no /proc."""
    try:
        ticks = int(Path("/proc/self/stat").read_text().rpartition(")")[2].split()[19])
        boot = next(int(line.split()[1]) for line in Path("/proc/stat").read_text().splitlines()
                    if line.startswith("btime "))
        return round(boot + ticks / os.sysconf("SC_CLK_TCK"), 2)
    except (OSError, ValueError, IndexError, StopIteration):
        return None


def announce(prefix):
    """Say which supervisor code runs in which process, so the updater can tell a newer copy that has not started
    yet, or a note left by a process that has ended."""
    try:
        new = prefix / ("." + MARKER + ".new")
        new.write_text(json.dumps(dict(sha256=LOADED, pid=os.getpid(), started=started())))
        new.replace(prefix / MARKER)
    except OSError:
        pass  # Supervising matters more. The updater then treats this copy as one that does not say which it is.


def renewed():
    """Whether the updater has placed a different copy of this program that is ready to run."""
    try:
        data = SOURCE.read_bytes()
        if hashlib.sha256(data).hexdigest() == LOADED:
            return False
        compile(data, str(SOURCE), "exec")
        return True
    except (OSError, SyntaxError, ValueError):
        return False  # Keep running the copy that works.


def rollback(prefix, failed):
    """Use the independent updater after shutdown. The updater rechecks the running digest.

    Return False when it refuses, for example because this release already replaced a failed one. Then the release
    starts again here, as a restart by systemd would, without the supervisor exiting."""
    done = subprocess.run(
        [sys.executable, str(Path(prefix) / "recovery.py"), "rollback",
         "--prefix", str(prefix), "--failed", failed],
        timeout=120, capture_output=True,
    )
    if done.returncode:
        # Only the exit status. The installer's own output can name private paths or content.
        print("rollback refused with exit status", done.returncode, file=sys.stderr, flush=True)
    return not done.returncode


def supervise(prefix):
    prefix = Path(prefix).resolve()

    def committed():
        state = json.loads((prefix / "install.json").read_bytes())
        if state.get("switch"):
            # Serialized with the installer. A dead installer leaves a
            # journal entry, a live one finishes before recovery runs.
            out = subprocess.check_output(
                [sys.executable, prefix / "recovery.py", "recover", "--prefix", prefix], timeout=180
            )
            state = json.loads(out)
        return prefix / "versions" / state["active"]

    stopping = False

    def stop(sig, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    resume_revision = None
    announce(prefix)
    while not stopping:
        if RELOAD and resume_revision is None and renewed():
            # Between two runs of the controller, so nothing is cut off and no pause of ours is outstanding.
            os.execv(sys.executable, [sys.executable, str(SOURCE), str(prefix)])
        pinned = committed()
        exe = pinned / "bin/millwright"
        child = subprocess.Popen([exe, "serve"])
        failures = 0
        next_probe = time.monotonic() + 10
        unhealthy = False
        try:
            while not stopping and child.poll() is None:
                time.sleep(2)
                if committed() == pinned and time.monotonic() >= next_probe:
                    next_probe = time.monotonic() + 20
                    try:
                        health = call(exe, "health", "--controller")
                        faults = {"controller_disconnected", "missing_scheduler_proof", "stale_scheduler_proof"}
                        missing = sorted({a[0] for a in health["alerts"]} & faults)
                        failures = failures + 1 if missing and not health["storage"]["paused"] else 0
                        seen = missing
                    except (subprocess.SubprocessError, ValueError, KeyError, OSError) as e:
                        failures += 1
                        seen = [type(e).__name__]
                    if failures >= 3:
                        # Kept apart from what the rollback does, which can refuse.
                        print("unhealthy after 3 checks:", ", ".join(seen), file=sys.stderr, flush=True)
                        unhealthy = True
                        break
                if resume_revision is not None and committed() == pinned:
                    # An intervening operator revision must survive the switch.
                    try:
                        status = instance(exe)
                        if status["rev"] == resume_revision and status["paused"]:
                            call(exe, "resume", "--expected", str(resume_revision))
                        resume_revision = None
                    except (subprocess.SubprocessError, ValueError, KeyError, OSError):
                        pass  # A controller that is still starting must not leave the factory paused.
                if committed() != pinned:
                    try:
                        status = instance(exe)
                        if not status["paused"]:
                            held = call(exe, "pause", "--expected", str(status["rev"]))
                            resume_revision = held["rev"]
                        leases = call(exe, "list", "--kind", "attempt")
                        if any(x["state"] == "active" for x in leases):
                            continue
                        break
                    except (subprocess.SubprocessError, ValueError, KeyError, OSError):
                        continue
            if not stopping and child.poll() is not None:
                unhealthy = True
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=30)
        if unhealthy and not stopping and committed() == pinned and not rollback(prefix, pinned.name):
            time.sleep(RETRY)


if __name__ == "__main__":
    os.umask(0o077)
    RELOAD = True
    supervise(sys.argv[1])
