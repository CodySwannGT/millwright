"""A used-up subscription limit belongs to the agent. Its tickets wait and go on by themselves.

After a limit the agent rests. Then one ticket tries it. As long as that fails, the next rest is longer, up to an hour.
When a limit resets is not read from anywhere: each provider says it differently, and a try costs one short start.
"""

from core import now
import faults

KIND = "agent_limit"
FIRST, LONGEST = 600, 3600
TRY = 180  # An agent at its limit says so within the first minutes.
STUCK = 8 * 86400  # The longest limits last a week. After that something else is wrong.


def _rest(c, p):
    row = c.get(KIND, p.get("id") or "", {})
    return row if row and row["revision"] == p["rev"] else None  # Somebody changed the agent, so it counts as new.


def until(c, p, attempts=None):
    """When a ticket may use this agent again. None when it may now."""
    row = _rest(c, p)
    if not row:
        return None
    at = now()
    if row["until"] > at:
        return row["until"]
    trying = [a["started"] + TRY for a in (c.all("attempt") if attempts is None else attempts)
              if a["state"] == "active" and a["route"]["profile"] == p["id"] and not a.get("place")]  # A rest is longer than a try, so no older one.
    return max(trying) if trying and max(trying) > at else None


def waiting(c, names, attempts=None):
    """Why no agent of a ticket may start now, and when one may. None when at least one may."""
    agents = [c.get("profile", name, {}) for name in names]
    times = [until(c, p, attempts) for p in agents]
    if not times or None in times:
        return None
    first = min(_rest(c, p)["since"] for p in agents)
    return dict(reason="agent_stuck" if now() - first > STUCK else "agent_limit", until=min(times))


def hit(c, slot):
    p = c.get("profile", slot["route"]["profile"], {})
    if p.get("rev") != slot["route"]["profile_revision"]:
        return
    row, at = _rest(c, p), now()
    if row and slot["started"] < row["until"]:
        return  # It started before the rest, so it met the same limit.
    times = row["times"] + 1 if row else 0
    c.put(KIND, p["id"], dict(revision=p["rev"], since=row["since"] if row else at, times=times,
                              until=at + min(FIRST * 2 ** min(times, 9), LONGEST)))


def worked(c, slot):
    """The agent did its work, so the limit has reset. One that started before the rest says nothing about that."""
    row = c.get(KIND, slot["route"]["profile"])
    if row and slot["started"] >= row["until"]:
        c.delete(KIND, row["id"])


def resume(c):
    """An older version suspends a ticket at the limit. Let it go on."""
    import work

    for t in c.all("ticket"):
        if t["state"] != "suspended":
            continue
        with faults.apart(c, "ticket", t["id"]):
            if (t["cause"] != "quota" or t.get("attempt") or asked(t)
                    or t.get("review_target") or t.get("review_submission") or c.get("pr", t.get("candidate") or "")):
                continue
            last = c.get("attempt", t.get("last_attempt") or "", {})
            # Without a saved draft somebody has to look at the work first.
            if last.get("reason") == "quota" and not last.get("launching") and (t.get("checkpoint") or not c.get("workspace", last["id"])):
                work.transition(c, t, "ready", "the agent's limit no longer stops it", spared=work.spare(c, t, last["id"]))


def asked(t):
    """Advice that somebody waits for. They got the answer that the limit is used up, and nothing comes later."""
    return t.get("source") == "consultation" and not t.get("monitor")


def summary(c):
    return [dict(agent=r["id"], since=r["since"], until=r["until"], tries=r["times"] + 1)
            for r in c.all(KIND) if r["revision"] == c.get("profile", r["id"], {}).get("rev")]
