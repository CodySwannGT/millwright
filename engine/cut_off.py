"""Work that ended before it was finished goes on by itself from what was there, whatever ended it.

The machine starts again, a process is killed, or a laptop sleeps past the end of a run. What the work must keep to was
changed meanwhile: a rule, the project or the agent. Or the agent itself hung, took too long or failed. None of it needs
somebody's decision. While an agent works, the factory keeps what it has done so far (`saved`), so little is lost.
By the time of the next try the run is settled: its container is gone, its draft is saved, and a cost that nobody knows is
counted with the most it could be. Another machine that comes back later is turned away.

Claiming the ticket again asks everything anew, so what a change forbids does not start. Each run counts as one of the
ticket's tries, so it ends. `MEANING` lists the few cases that wait for a person.
"""

from collections import Counter
from contextlib import contextmanager
import os
import threading
import time

from core import now
import faults

CUT = ("launch_reconcile", "stale_attempt", "stale_intent", "stale_policy", "profile_changed")
ENDED = ("agent_timeout", "agent_failed", "agent_error", "invalid_output")  # The agent itself did not get to the end.
LEAD = ("it was cut off", "an agent could not finish it")
LEAST = 300  # Seconds. With less than this left, another agent is not worth its start.
NAMES = 100
NOTE = "An agent before you did not get to the end. These files hold what it changed, and nobody has checked them."
BEAT = 10  # Seconds between two signs of life.
HANGS = 3600  # A program that does not end by then no longer holds up its ticket. Its result is refused anyway.
RECENT = 7 * 86400  # An older version left such work lying. What is older may have been done by hand since.
MOST = 3  # A ticket that is cut off again and again may be the reason for it.
MEANING = dict(
    may_have_landed="part of it may already be in place",
    done_by_hand="somebody was working on it step by step",
    draft_not_saved="its draft could not be saved",
    long_ago="that was more than a week ago, so somebody may have done it since",
    too_often="it was cut off too often",
    tries_used_up="its tries are used up",
    no_time_left="the time it may take is used up",
    no_money_left="the money it may cost is used up")


def saved(c, id):
    """Where the work of a run is as long as an agent works on it."""
    return c.home / "saved" / id


def _last(c, t):
    """The run that ended too early, when this ticket waits because of it."""
    last = c.get("attempt", t.get("last_attempt") or "", {})
    if t["state"] != "suspended" or t["cause"] not in (*CUT, *ENDED) or t.get("attempt") or last.get("reason") != t["cause"]:
        return None
    # Whoever works step by step sees an agent fail and decides what comes next. And what an older version left for a person
    # stays with that person: an update starts nothing that was waiting before it.
    return None if t["cause"] in ENDED and (t["role"] != "implementation" or not (last.get("automatic") and last.get("goes_on"))) else last


def _finished(c, t, last):
    """A change that was already being checked is finished work. It needs no agent again, unless what it had to keep to has
    changed since."""
    import knowledge

    draft = c.get("checkpoint", t.get("checkpoint") or "", {})
    return bool(draft.get("candidate") and draft["candidate"] == t.get("candidate")
                and last["version"] == t.get("version", 0) and last["intent"] == knowledge.pins(c, t))


def _price(c, t):
    """The most that another run costs, with the cheapest agent that may do it. One with a subscription costs nothing."""
    import economy
    import ticket_start

    found = ticket_start.workers(c, c.need("project", t["project"]), t)
    agents = [c.get("profile", name, {}) for name in (economy._options(t) if found is None else found)]
    return min((p["enforced_cash"] if p.get("metered") else 0 for p in agents if p.get("enabled")), default=0)


def _usual(t):
    """The time in its budget that the factory put there because nobody chose one. Before tickets kept that, those from an
    issue list or an error report could not bring a time of their own."""
    import ticket_start

    return t.get("usual", dict(seconds=ticket_start.USUAL) if t.get("external") or t.get("episode") else {})


def _time(c, t, last):
    """What is missing for another try, and the budget the ticket gets for it when its time is used up.

    A ticket that starts by itself asks for the usual time because nobody said otherwise (`_usual`). The owner has set how
    much one ticket may take, so another try may use that. What somebody chose stays as it is.
    """
    import economy
    import ticket_start

    used = c.need("reservation", last["id"])["limits"]
    need = 1 if _finished(c, t, last) else min(LEAST, used["seconds"])
    policy = economy._policy(c, t["project"])
    left, _, ledger = economy._available(c, t, policy)
    if left["cash"] < _price(c, t):
        return "no_money_left", None
    if min(left["seconds"], left["compute"]) >= need:
        return None, None
    rule, budget, own = ticket_start.active(c, t["project"]), dict(t["budget"]), _usual(t)
    if (not rule or t.get("authorized") or not ticket_start.ordinary(c.need("project", t["project"]), t)
            or budget.get("seconds") != own.get("seconds")):
        return "no_time_left", None
    spent = sum(x["debit"]["seconds"] for x in ledger if "ticket:" + t["id"] in x["scopes"])
    budget["seconds"] = min(int(spent) + ticket_start.USUAL, rule["limits"]["ticket_seconds"])
    if budget.get("compute") == own.get("compute"):
        budget["compute"] = economy.most(dict(budget=dict(seconds=budget["seconds"])))["compute"]  # An older version needs it.
    left = economy._available(c, dict(t, budget=budget), policy)[0]
    return (None, budget) if min(left["seconds"], left["compute"]) >= need else ("no_time_left", None)


def _tries(c, t, causes):
    """Runs that ended like this. Somebody who changes the ticket has looked at it, so the count starts again."""
    return [a for a in c.all("attempt") if a["ticket"] == t["id"] and a.get("reason") in causes
            and a["version"] == t.get("version", 0)]


def runs(c, t):
    """How often each agent could not finish this ticket. Another one that may do it goes first."""
    return Counter(a["route"]["profile"] for a in _tries(c, t, ENDED)) if t.get("tries") else {}


def pauses(c, t):
    """When the next try begins, if the agent failed and there is a pause. What is down for a moment should not use up every
    try. A run that took longer than its pause needs none."""
    last = _last(c, t)
    if not last or t["cause"] not in ENDED or why(c, t):
        return None
    times = min(len(_tries(c, t, ENDED)), len(faults.PAUSES))
    until = last["started"] + faults.PAUSES[times - 1]
    return until if until > now() else None


def notes(c, x):
    """What the next agent has to know: these files are not as they are in the project."""
    draft = c.get("checkpoint", x.get("continues") or "", {})
    files = c.get("attempt", draft.get("attempt") or "", {}).get("unfinished")
    return dict(unfinished=dict(note=NOTE, files=files)) if files else {}


def shown(c, t):
    """Why nothing is left of what an agent had done. It can have worked for a long time, so nobody should have to guess."""
    last = c.get("attempt", t.get("last_attempt") or "", {})
    return dict(draft_refused=dict(attempt=last["id"], code=last["draft_refused"])) if last.get("draft_refused") else {}


def why(c, t):
    """What speaks against going on by itself. None when nothing does, or when this is no work that ended too early."""
    import work

    last = _last(c, t)
    if not last:
        return None
    if t.get("review_target") or t.get("review_submission") or c.get("pr", t.get("candidate") or ""):
        return "may_have_landed"  # Its record comes before the first step. Without one nothing went out.
    if last["worker"] == "local" and not last.get("automatic"):
        return "done_by_hand"  # Or it was waiting for somebody's review.
    if t["cause"] in CUT and c.get("workspace", last["id"]) and c.get("checkpoint", t.get("checkpoint") or "", {}).get("attempt") != last["id"]:
        return "draft_not_saved"  # Also when the draft of an earlier run is still there. It lacks what this one did.
    if now() - last["ended"] > RECENT:
        return "long_ago"
    if t["cause"] in CUT and len(_tries(c, t, CUT)) >= MOST or work.counted(t) >= t.get("max_attempts", 4):
        return "too_often" if t["cause"] in CUT else "tries_used_up"
    return _time(c, t, last)[0]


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


def _sweep(c):
    """What a run had saved is in its folder by now, or belongs to nobody any more."""
    for path in (c.home / "saved").glob("*") if (c.home / "saved").is_dir() else ():
        if c.get("attempt", path.name.partition(".")[0], {}).get("state") != "active":
            path.unlink(missing_ok=True)


def resume(c):
    import readiness
    import work

    _sweep(c)
    for t in c.all("ticket"):
        if t["state"] != "suspended":
            continue
        with faults.apart(c, "ticket", t["id"]):
            # An examination and the filling in of a ticket start anew by their own rules. So does a comparison of agents.
            if (t["cause"] not in (*CUT, *ENDED) or t["role"] != "implementation" or t.get("experiment")
                    or why(c, t) or not _last(c, t) or readiness.qualification_project(c, c.need("project", t["project"]))):
                continue
            if ending(c, t):
                c.wake_by(now() + BEAT)
                continue
            if until := pauses(c, t):
                c.wake_by(until)
                continue
            last = c.need("attempt", t["last_attempt"])
            (c.home / "pulse" / last["id"]).unlink(missing_ok=True)
            if last.get("launching"):
                c.put("attempt", last["id"], dict(last, launching=False))  # Its container is gone, so its folder is free.
            finished, more = _finished(c, t, last), _time(c, t, last)[1]
            work.transition(c, t, "ready", LEAD[t["cause"] in ENDED] + " and it goes on",
                            **({"drafted": t["checkpoint"]} if finished else {}),
                            # If somebody changes the same files meanwhile, the next try starts without this draft.
                            **({"sent_back": True} if last.get("unfinished") else {}),
                            **({"budget": more, "usual": {k: more[k] for k in ("seconds", "compute")
                                                          if t["budget"].get(k) == _usual(t).get(k)}} if more else {}))
