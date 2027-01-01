"""Whether this machine has enough room for the factory's work, most of the time.

It does not ask whether the machine is shared: one with room to spare is fine, and one of its own can be too small. Only time
in which the factory worked here counts. What is kept is one small record with a sum for each day.
"""

import os
import platform
import sys
from pathlib import Path

from core import digest, now

DAY, WEEK = 86400, 7
GAP = 900  # Seconds between two looks. After more than that the machine slept or the factory stood still.
WORKED = 900  # Seconds of work that make a day count.
LOST = 0.2  # The part of its working time a day has to lose before it counts as short.
ENOUGH = 3  # Days with work that an answer needs. Fewer say nothing about what keeps coming back.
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


def lost(then, seen, seconds):
    """Seconds lost between two looks. None when the counters began anew, because the system did."""
    found = {}
    if "share" in then and "share" in seen:
        found["processor"] = seconds * (then["share"] + seen["share"]) / 2
    for what in WHAT:
        if what in then and what in seen:
            more = seen[what] - then[what]
            ran = seen["ran"] - then["ran"] if what == "processor" else 0
            if more < 0 or ran < 0:
                return None
            if what == "processor":
                more = seconds * more / (more + ran) if more else 0
            found[what] = min(seconds, more)
    return found


def look(c, at):
    """Called every few minutes. Writes nothing while the factory does not work here."""
    import work

    on, kept = digest([platform.node(), os.cpu_count()]), c.get("telemetry", "machine", {})
    then = kept.get("last", {})
    working = work.busy_here(c, at)
    if not working and not then.get("working"):
        return
    # What was measured on another machine, or on this one before it got more processors, says nothing about this one.
    days = {k: v for k, v in kept.get("days", {}).items() if kept.get("on") == on and 0 <= at // DAY - int(k) < WEEK}
    seen, seconds = waits(), at - then.get("at", at)
    if working and then.get("working") and kept["on"] == on and 0 < seconds <= GAP:
        if (more := lost(then["seen"], seen, seconds)) is not None:
            day = days.get(str(at // DAY), dict(worked=0))
            days[str(at // DAY)] = dict(day, worked=day["worked"] + seconds,
                                        **{what: round(day.get(what, 0) + s, 1) for what, s in more.items()})
    c.put("telemetry", "machine", dict(on=on, last=dict(at=at, working=working, seen=seen), days=days))


def report(c):
    """One answer for the whole factory. It blocks nothing, and it is no alert: those hold up updates."""
    today = now() // DAY
    days = [v for k, v in c.get("telemetry", "machine", {}).get("days", {}).items()
            if 0 <= today - int(k) < WEEK and v["worked"] >= WORKED]
    short, hidden = [], []
    for what in WHAT:
        known = [v for v in days if what in v]
        bad = [v[what] for v in known if v[what] >= LOST * v["worked"]]
        if len(days) >= ENOUGH and not known:
            hidden.append(what)
        elif len(known) >= ENOUGH and len(bad) >= min(ENOUGH, len(known) // 2 + 1):
            minutes = round(sum(bad) / len(bad) / 60)
            short.append(dict(what=what, days=len(bad), of=len(known), minutes_a_day=minutes, options=options(c, what),
                              say=f"Work waited for the {what} on {len(bad)} of {len(known)} days, about {minutes} minutes a day."))
    told = len(days) >= ENOUGH and len(hidden) < len(WHAT)
    return dict(
        state="short" if short else "ready" if told else "unknown", days=len(days), **({"short": short} if short else {}),
        # Never guessed. Whoever reads `ready` has to see what it does not cover.
        **({"not_shown": hidden} if hidden else {}),
        **({} if told else dict(next=f"An answer needs {ENOUGH} days of a week on which the factory works on this machine.")))


def options(c, what):
    """What can help, the cheapest first. Nobody has to do any of it."""
    slots = c.need("system", "instance")["slots"]
    return [
        *(["Keep temporary files in memory, if there is enough: start the service with TMPDIR on a disk in memory."]
          if what == "disk" else []),
        *([f"Work on fewer tickets at once. Now it may be {slots}."] if slots > 1 else []),
        "Let another approved machine take part of the work.",
        f"Use {'a faster disk' if what == 'disk' else 'a bigger machine'} or a separate one. That can cost money, so the owner decides.",
    ]
