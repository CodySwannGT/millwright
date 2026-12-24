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
STARVED = ".starved.json"  # Read by the updater, so factory status can name a starved host.
RETRY = 15
# A host that cannot give the controller CPU fails health checks whichever release runs, so a rollback there undoes a
# good release. While the host is starved, failed checks wait, but only this many, so a broken release still goes.
STARVED_CHECKS = 30  # About ten minutes at one check every 20 seconds.
STOLEN = 0.25  # Share of CPU time the hypervisor or a burst-credit limit took from this host.
STALLED = 0.5  # Share of wall time in which runnable tasks waited for a CPU (Linux pressure stall information).
# Tasks also wait when the controller itself spins, which is the release at fault. So waiting counts only while the
# factory service, the controller with everything in its cgroup, used less than this share of the busy CPU.
OTHERS = 0.5
PROC, CGROUP = Path("/proc"), Path("/sys/fs/cgroup")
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


def used(pid):
    """CPU seconds the service around a process has used: its cgroup, or the process and its ended children."""
    try:
        line = next(x for x in (PROC / str(pid) / "cgroup").read_text().splitlines() if x.startswith("0::"))
        stat = CGROUP / line[3:].lstrip("/") / "cpu.stat"
        return next(int(x.split()[1]) for x in stat.read_text().splitlines() if x.startswith("usage_usec ")) / 1e6
    except (OSError, ValueError, IndexError, StopIteration):
        pass  # cgroup v1 or no cgroup file system.
    try:
        fields = (PROC / str(pid) / "stat").read_text().rpartition(")")[2].split()
        return sum(int(x) for x in fields[11:15]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def cpu(pid=None):
    """When, and how much CPU time this host had, lost to the hypervisor, spent waiting, kept busy and used by the
    service around pid. None where there is no /proc."""
    try:
        ticks = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
        if len(ticks) < 8:
            return None
    except (OSError, ValueError):
        return None
    try:
        stalled = int(Path("/proc/pressure/cpu").read_text().split("\n", 1)[0].rpartition("total=")[2]) / 1e6
    except (OSError, ValueError):
        stalled = None  # Older kernels and some containers have no pressure information.
    busy = (sum(ticks) - ticks[3] - ticks[4] - ticks[7]) / os.sysconf("SC_CLK_TCK")  # Not idle, iowait or stolen.
    return time.monotonic(), sum(ticks), ticks[7], stalled, busy, None if pid is None else used(pid)


def starved(before, after):
    """Whether the host itself was short of CPU between two samples, rather than the service using it up."""
    if before is None or after is None or after[1] <= before[1]:
        return False
    if (after[2] - before[2]) / (after[1] - before[1]) >= STOLEN:
        return True  # Taken from the host. A spinning release can drain burst credits too, so the wait is limited.
    waited = after[0] - before[0]
    if None in (before[3], after[3], before[5], after[5]) or waited <= 0:
        return False  # Without knowing who kept the CPU busy, waiting tasks could be this release's own.
    busy, mine = after[4] - before[4], after[5] - before[5]
    return (after[3] - before[3]) / waited >= STALLED and busy > 0 and mine < OTHERS * busy


def note_starved(prefix, since, checks):
    """Say since when the host has been starved and how many failed checks waited, or that it no longer is."""
    try:
        if since is None:
            (prefix / STARVED).unlink(missing_ok=True)
            return
        new = prefix / ("." + STARVED + ".new")
        new.write_text(json.dumps(dict(since=round(since), last=round(time.time()), checks=checks)))
        new.replace(prefix / STARVED)
    except OSError:
        pass  # Supervising matters more than the report.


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
        failures = waited = 0
        since = None
        sample = cpu(child.pid)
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
                        failed = bool(missing) and not health["storage"]["paused"]
                        seen = missing
                    except (subprocess.SubprocessError, ValueError, KeyError, OSError) as e:
                        failed = True
                        seen = [type(e).__name__]
                    before, sample = sample, cpu(child.pid)
                    if not failed:
                        failures = waited = 0
                        if since is not None:
                            since = None
                            note_starved(prefix, None, 0)
                    elif waited < STARVED_CHECKS and starved(before, sample):
                        # A starved host, not this release. An ended controller is still judged at once below.
                        waited += 1
                        since = since or time.time()
                        note_starved(prefix, since, waited)
                        print("host starved, check not counted:", ", ".join(seen), file=sys.stderr, flush=True)
                    else:
                        failures += 1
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
