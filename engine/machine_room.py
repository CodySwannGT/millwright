"""Whether this machine has enough room for the factory's work, most of the time.

It does not ask whether the machine is shared: one with room to spare is fine, and one of its own can be too small. Only time
in which the factory worked here counts. What is kept is one small record with a sum for each day.
"""

import os
import platform
import re
import subprocess
import sys
from pathlib import Path

from core import digest, now

DAY, WEEK = 86400, 7
GAP = 900  # Seconds between two looks. After more than that the machine slept or the factory stood still.
WORKED = 900  # Seconds of work that make a day count.
LOST = 0.2  # The part of its working time a day has to lose before it counts as short.
ENOUGH = 3  # Days that an answer needs: as many bad ones make it `short`, as many with room make it `ready`.
WHAT = ("processor", "memory", "disk")


def waits():
    """Seconds that work has waited since the system started, for each of the three. What it does not show is missing."""
    if sys.platform != "linux":
        # A Mac counts no waiting, only how much wants to run. What is more than its processors can take has to wait.
        load = os.getloadavg()[0]
        return dict(share=max(0, 1 - (os.cpu_count() or 1) / load) if load else 0)
    seen = {}
    try:
        rows = [line.split() for line in Path("/proc/schedstat").read_text().splitlines() if line.startswith("cpu")]
        # Waiting tasks alone would say too much: one more than there are processors already keeps one waiting all the time.
        if ran := sum(int(row[7]) for row in rows) / 1e9:
            seen = dict(ran=ran, processor=sum(int(row[8]) for row in rows) / 1e9)
            # In a virtual machine: what ran for these processors while their host gave the time to somebody else.
            seen["host"] = int(Path("/proc/stat").read_text().split(None, 9)[8]) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        pass
    for what, name in (("memory", "memory"), ("disk", "io")):
        try:
            # `full` is the time in which nothing at all could go on. With other work on the machine it rather says too little.
            full = next(x for x in Path("/proc/pressure", name).read_text().splitlines() if x.startswith("full "))
            seen[what] = int(full.rpartition("total=")[2]) / 1e6
        except (OSError, StopIteration, ValueError):
            pass
    return seen


def held_back():
    """Whether macOS limits the service this runs in, and with it everything the factory does here."""
    label = os.environ.get("XPC_SERVICE_NAME", "0")
    if sys.platform != "darwin" or label == "0":
        return False
    try:
        seen = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label}"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    kind = re.search(r"^\s*spawn type = (\w+)", seen, re.M)
    return bool(kind) and kind[1] in ("daemon", "background")  # A service set to `Interactive` has no limit.


def lost(then, seen, seconds):
    """Seconds lost between two looks. None when the counters began anew, because the system did."""
    found = {}
    if "share" in then and "share" in seen:
        found["processor"] = seconds * (then["share"] + seen["share"]) / 2
    more = {k: seen[k] - then[k] for k in then.keys() & seen.keys() - {"share"}}
    if any(value < 0 for value in more.values()):
        return None
    if "processor" in more:
        taken = more.get("host", 0)  # It counts as time that ran, but nothing was done in it.
        wanted = more["processor"] + more["ran"]
        found["processor"] = seconds * min(1, (more["processor"] + taken) / wanted) if wanted else 0
        found["host"] = seconds * min(1, taken / wanted) if wanted else 0
    for what in ("memory", "disk"):
        if what in more:
            found[what] = min(seconds, more[what])
    return found


def look(c, at):
    """Called every few minutes. Writes nothing while the factory does not work here."""
    import work

    on, kept = digest([platform.node(), os.cpu_count()]), c.get("telemetry", "machine", {})
    then = kept.get("last", {})
    working = work.busy_here(c, at)
    limited = (working or "held_back" in kept) and held_back()
    if not working and not then.get("working") and limited == ("held_back" in kept):
        return
    # What was measured on another machine, or on this one before it got more processors, says nothing about this one.
    days = {k: v for k, v in kept.get("days", {}).items() if kept.get("on") == on and 0 <= at // DAY - int(k) < WEEK}
    seen, seconds = waits(), at - then.get("at", at)
    if working and then.get("working") and kept["on"] == on and 0 < seconds <= GAP:
        if (more := lost(then["seen"], seen, seconds)) is not None:
            day = days.get(str(at // DAY), dict(worked=0))
            days[str(at // DAY)] = dict(day, worked=day["worked"] + seconds,
                                        **{what: round(day.get(what, 0) + s, 1) for what, s in more.items()})
    c.put("telemetry", "machine", dict(on=on, last=dict(at=at, working=working, seen=seen), days=days,
                                       **({"held_back": True} if limited else {})))


def report(c):
    """One answer for the whole factory. It blocks nothing, and it is no alert: those hold up updates."""
    today, kept = now() // DAY, c.get("telemetry", "machine", {})
    days = [v for k, v in kept.get("days", {}).items()
            if 0 <= today - int(k) < WEEK and v["worked"] >= WORKED]
    short, hidden, mixed = [], [], []
    if kept.get("held_back"):
        short.append(dict(
            what="service", say="macOS gives this factory's service less processor time and disk than other programs. "
                                "In a measurement the same tests took twice as long.",
            options=["Run millwright provision again with this machine's configuration. It renews the service once nothing "
                     "runs here, and goes back if the new one does not start."]))
    for what in WHAT:
        known = [v for v in days if what in v]
        bad = [v for v in known if v[what] >= LOST * v["worked"]]
        if len(bad) >= ENOUGH:
            minutes = lambda key: round(sum(v.get(key, 0) for v in bad) / len(bad) / 60)
            host = minutes("host") if what == "processor" else 0
            say = f"Work waited for the {what} on {len(bad)} of {len(known)} days, about {minutes(what)} minutes a day."
            short.append(dict(
                what=what, days=len(bad), of=len(known), minutes_a_day=minutes(what), **({"taken_by_host": host} if host else {}),
                say=say + (f" The host of this virtual machine took about {host} of them." if host else ""),
                options=options(c, what, host)))
        elif len(days) >= ENOUGH > len(known) - len(bad):
            # Few days alone leave only this one open. A bad one among them is a sign, and then it is not `ready`.
            if bad:
                mixed.append(f"Work waited for the {what} on {len(bad)} of {len(known)} days.")
            else:
                hidden.append(what)
    told = len(days) >= ENOUGH and len(hidden) < len(WHAT) and (short or not mixed)
    return dict(
        state="short" if short else "ready" if told else "unknown", days=len(days), **({"short": short} if short else {}),
        # Never guessed. Whoever reads `ready` has to see what it does not cover.
        **({"not_shown": hidden} if hidden else {}),
        **({} if told else dict(next=(
            " ".join(mixed) + f" That is between the two: `ready` needs {ENOUGH} days with room, and `short` needs {ENOUGH} without."
            if mixed else f"An answer needs {ENOUGH} days of a week on which the factory works on this machine."))))


def options(c, what, host=0):
    """What can help, the cheapest first. Nobody has to do any of it."""
    slots = c.need("system", "instance")["slots"]
    return [
        *(["Ask for reserved processors where this virtual machine runs, or move it to another host."] if host else []),
        *(["Keep temporary files in memory, if there is enough: start the service with TMPDIR on a disk in memory."]
          if what == "disk" else []),
        *([f"Work on fewer tickets at once. Now it may be {slots}."] if slots > 1 else []),
        "Let another approved machine take part of the work.",
        "If other programs run here: limit them, or give the factory priority over them.",
        f"Give the factory a machine of its own{' with a faster disk' if what == 'disk' else ''}. Where it has to be shared, a virtual "
        "machine with reserved processors and memory. That can cost money, so the owner decides. A container does not help: its "
        "limit holds back the factory and not the others.",
    ]


def pointer(c):
    """For the reports of one project. Whoever reads only those should not miss it. `health` has all of it."""
    found = report(c).get("short", [])
    return dict(machine=dict(state="short", say=[row["say"] for row in found],
                             next="This concerns the whole factory. health says what can help.")) if found else {}
