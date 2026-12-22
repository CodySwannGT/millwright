#!/usr/bin/env python3
"""Keep the old runtime while work is active. Run under launchd/systemd."""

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


def rollback(prefix, failed):
    """Use the independent updater after shutdown. The updater rechecks the running digest."""
    subprocess.run(
        [sys.executable, str(Path(prefix) / "recovery.py"), "rollback",
         "--prefix", str(prefix), "--failed", failed],
        check=True, timeout=120, capture_output=True,
    )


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
    while not stopping:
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
                        missing = any(a[0] in faults for a in health["alerts"])
                        failures = failures + 1 if missing and not health["storage"]["paused"] else 0
                    except (subprocess.SubprocessError, ValueError, KeyError, OSError):
                        failures += 1
                    if failures >= 3:
                        unhealthy = True
                        break
                if resume_revision is not None and committed() == pinned:
                    # An intervening operator revision must survive the switch.
                    try:
                        status = call(exe, "status")["instance"]
                        if status["rev"] == resume_revision and status["paused"]:
                            call(exe, "resume", "--expected", str(resume_revision))
                        resume_revision = None
                    except (subprocess.SubprocessError, ValueError, KeyError, OSError):
                        pass  # A controller that is still starting must not leave the factory paused.
                if committed() != pinned:
                    try:
                        status = call(exe, "status")["instance"]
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
        if unhealthy and not stopping and committed() == pinned:
            rollback(prefix, pinned.name)


if __name__ == "__main__":
    os.umask(0o077)
    supervise(sys.argv[1])
