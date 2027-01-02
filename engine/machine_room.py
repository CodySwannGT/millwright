"""Whether this machine has enough room for the factory's work, most of the time.

It does not ask whether the machine is shared: one with room to spare is fine, and one of its own can be too small. Only time
in which the factory worked here counts. What is kept is one small record with a sum for each day.
"""

import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path

from core import ROOT, digest, now

DAY, WEEK = 86400, 7
GAP = 900  # Seconds between two looks. After more than that the machine slept or the factory stood still.
WORKED = 900  # Seconds of work that make a day count.
LOST = 0.2  # The part of its working time a day has to lose before it counts as short.
ENOUGH = 3  # Days that an answer needs: as many bad ones make it `short`, as many with room make it `ready`.
WHAT = ("processor", "memory", "disk")
ENDED = ("renewed", "went_back", "stopped")  # As in renew_service.py.
RENEWAL = ("waiting", "renewing", "returning", *ENDED)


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


def label(home):
    """What provision.py calls the service of this factory. macOS tells it only to the first process of a service, and this
    never runs there."""
    return "org.millwright." + digest(str(Path(home).resolve()).encode())[:16]


def service(home):
    """How macOS runs the service of this factory, and with it everything the factory does here: `limited` or `free`.
    `unknown` if it does not say so. None on another system."""
    if sys.platform != "darwin":
        return None
    try:
        seen = subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/{label(home)}"], capture_output=True, text=True, timeout=5)
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown"
    kind = re.search(r"^\s*spawn type = (\w+)", seen.stdout, re.M)
    if seen.returncode or not kind:
        return "unknown"
    return "free" if kind[1] == "interactive" else "limited"


def renewal(home):
    """What renew_service.py last wrote about replacing the definition of this service. None if it never did."""
    if ROOT.parent.name != "versions":
        return None
    try:
        with (ROOT.parents[1] / "service-renewal/state.json").open("rb") as f:
            row = json.loads(f.read(65536))
        return row if row["label"] == label(home) and row["state"] in RENEWAL and type(row["at"]) is int and type(row["since"]) is int else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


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
    short, hidden, mixed = [], [], []
    runs, row = service(c.home), renewal(c.home)
    if runs == "limited":
        short.append(dict(
            what="service", say="macOS gives this factory's service less processor time and disk than other programs. "
                                "In a measurement the same tests took twice as long.", options=renew(row)))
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
        **({"service": about_service(c, runs, row)} if runs else {}),
        **({} if told else dict(next=(
            " ".join(mixed) + f" That is between the two: `ready` needs {ENOUGH} days with room, and `short` needs {ENOUGH} without."
            if mixed else f"An answer needs {ENOUGH} days of a week on which the factory works on this machine."))))


def renew(row):
    """What helps against the limit of macOS, given what has been tried."""
    if row and row["state"] in ("waiting", "renewing"):
        return ["Nothing now: the service is renewed as soon as nothing runs here.",
                "If that takes too long, pause the factory with the reason maintenance. Then it happens when the running work "
                "has ended. Resume the factory when it says `renewed` here."]
    return ["Run millwright provision once with this machine's configuration, then look here again. The service is renewed as "
            "soon as nothing runs here. If the factory does not answer as usual afterwards, the old definition comes back."]


def about_service(c, runs, row):
    """How macOS runs the service, and what came of a renewal. Whoever paused the factory for that has to hear that it can go on."""
    state, row = c.need("system", "instance"), row or dict(state=None)
    paused = row["state"] in ENDED and state["paused"] and state.get("pause_reason") == "maintenance"
    return dict(runs=runs, **({"renewal": {k: row[k] for k in ("state", "since", "at", "reason", "spawn", "cut_off") if k in row}} if row["state"] else {}),
                **({"next": "The factory is still paused for maintenance. Resume it if that was for this."} if paused else {}))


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
