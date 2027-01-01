"""Work that was cut off goes on by itself, when nothing of it is left and nothing of it went out.

The machine starts again, a process is killed, or a laptop sleeps past the end of a run. That is nobody's failure and
needs nobody's decision. `recover` has settled the run by then: its container is gone, its draft is saved, and a cost
that nobody knows is counted with the most it could be. Another machine that comes back later is turned away.

The same holds when what the work must keep to was changed meanwhile: a rule, the project or the agent. Claiming the
ticket again asks everything anew, so what the change forbids does not start.
"""

from contextlib import contextmanager
import os
import threading
import time

from core import now
import faults

CUT = ("launch_reconcile", "stale_attempt", "stale_intent", "stale_policy", "profile_changed")
BEAT = 10  # Seconds between two signs of life.
HANGS = 3600  # A program that does not end by then no longer holds up its ticket. Its result is refused anyway.
RECENT = 7 * 86400  # An older version left such work lying. What is older may have been done by hand since.
MOST = 3  # A ticket that is cut off again and again may be the reason for it.
MEANING = dict(
    may_have_landed="part of it may already be in place",
    done_by_hand="somebody was working on it step by step",
    draft_not_saved="its draft could not be saved",
    long_ago="that was more than a week ago, so somebody may have done it since",
    too_often="it was cut off too often")


def why(c, t):
    """What speaks against going on by itself. None when nothing does, or when this is no work that was cut off."""
    import work

    last = c.get("attempt", t.get("last_attempt") or "", {})
    if t["state"] != "suspended" or t["cause"] not in CUT or t.get("attempt") or last.get("reason") != t["cause"]:
        return None
    if t.get("review_target") or t.get("review_submission") or c.get("pr", t.get("candidate") or ""):
        return "may_have_landed"  # Its record comes before the first step. Without one nothing went out.
    if last["worker"] == "local" and not last.get("automatic"):
        return "done_by_hand"  # Or it was waiting for somebody's review.
    if c.get("workspace", last["id"]) and c.get("checkpoint", t.get("checkpoint") or "", {}).get("attempt") != last["id"]:
        return "draft_not_saved"  # Also when the draft of an earlier run is still there. It lacks what this one did.
    if now() - last["ended"] > RECENT:
        return "long_ago"
    # Somebody who changes the ticket has looked at it, so the count starts again.
    cuts = [a for a in c.all("attempt") if a["ticket"] == t["id"] and a.get("reason") in CUT
            and a["version"] == t.get("version", 0)]
    return "too_often" if len(cuts) >= MOST or work.counted(t) >= t.get("max_attempts", 4) else None


def _there(c, x):
    """Whether the program of this run still leaves its sign of life. Its number alone says nothing: after a restart
    another program may have it."""
    import work

    try:
        last = int((c.home / "pulse" / x["id"]).read_text())
    except (OSError, ValueError):
        return False
    return abs(time.monotonic_ns() - last) < 3 * BEAT * 10**9 and work.alive(x["driver"])


def ending(c, t):
    """Whether the run that was cut off has not noticed it yet, for example just after the machine woke up. Its program
    may still check something or write into its folder."""
    last = c.get("attempt", t.get("last_attempt") or "", {})
    return (t["state"] == "suspended" and t["cause"] in CUT and not t.get("attempt")
            and last.get("ended", 0) + HANGS > now() and _there(c, last))


@contextmanager
def pulse(c, id):
    """Leave a sign of life while a process works on this. Without it nobody knows later how long it worked."""
    path, over = c.home / "pulse" / id, threading.Event()

    def beat():
        while True:
            try:
                path.parent.mkdir(mode=0o700, exist_ok=True)
                with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
                    f.write(f"{time.monotonic_ns():020}")
            except OSError:
                pass  # It only makes the count better. The work goes on without it.
            if over.wait(BEAT):
                return
    thread = threading.Thread(target=beat, daemon=True)
    thread.start()
    try:
        yield
    finally:
        over.set()
        thread.join()
        path.unlink(missing_ok=True)


def idle(c, x, reason, at):
    """Nobody worked while the machine slept or was off. Count that as a wait, so that it uses up no budget."""
    import work

    path = c.home / "pulse" / x["id"]
    try:
        last = int(path.read_text())
    except (OSError, ValueError):
        last = None
    mine, there = x.get("driver") == os.getpid(), _there(c, x)
    if mine or not there:
        path.unlink(missing_ok=True)  # Otherwise `ending` still needs it.
    r = c.need("reservation", x["id"])
    if reason not in CUT or "started_ns" not in r:
        return x
    # This clock stands still while the machine sleeps, and starts anew when the machine does.
    clock, until = time.monotonic_ns(), x["reserved_until"]
    there = mine or there
    if there or last is not None:
        seen = clock if there else max(clock, last + BEAT * 10**9)
        worked = r["at"] + (seen - r["started_ns"]) // 10**9 + 1
        # Its container may have gone on without the process, but not past its end.
        until = worked if there else min(until, worked)
    until = max([until, x["started"], *(end for _, end in x.get("waits", []))])
    return work.waited(c, c.put("attempt", x["id"], dict(x, waiting=until))["id"], at) if until < at else x


def resume(c):
    import knowledge
    import readiness
    import work

    for t in c.all("ticket"):
        if t["state"] != "suspended":
            continue
        with faults.apart(c, "ticket", t["id"]):
            # An examination and the filling in of a ticket start anew by their own rules. So does a comparison of agents.
            if (t["cause"] not in CUT or t["role"] != "implementation" or t.get("experiment")
                    or why(c, t) or readiness.qualification_project(c, c.need("project", t["project"]))):
                continue
            if ending(c, t):
                c.wake_by(now() + BEAT)
                continue
            last = c.need("attempt", t["last_attempt"])
            (c.home / "pulse" / last["id"]).unlink(missing_ok=True)
            if last.get("launching"):
                c.put("attempt", last["id"], dict(last, launching=False))  # Its container is gone, so its folder is free.
            # A change that was already being checked is finished work. It needs no agent again, unless what it had to keep to
            # has changed since.
            draft = c.get("checkpoint", t.get("checkpoint") or "", {})
            finished = (draft.get("candidate") and draft["candidate"] == t.get("candidate")
                        and last["version"] == t.get("version", 0) and last["intent"] == knowledge.pins(c, t))
            work.transition(c, t, "ready", "it was cut off and goes on", **({"drafted": t["checkpoint"]} if finished else {}))
