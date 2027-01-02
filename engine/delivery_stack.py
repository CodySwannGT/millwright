"""A check on top of a ticket of the same project that has not landed yet.

The upper ticket is built on the lower one's candidate, and its check is worked out as if the lower one had landed. When
it is the upper one's turn, everything is worked out again from what is really there. The result counts only if it is
the same. Otherwise the draft moves on and is checked again.
"""
from contextlib import contextmanager

from core import digest

OPEN = ("verifying", "integrating", "staging")


def key(t, spec, manifest, history):
    import assurance

    return digest([assurance.keyed(spec), manifest, history, t.get("design"), t.get("scenario"), t.get("dependencies")])


def mark(cid):
    """Stands for the release of a ticket below. Its real id contains the result of that ticket's check."""
    return "on:" + cid


def landed(c, cid):
    """Whether the ticket below is through: in the project's branch, released and active."""
    active = c.get("deployment", c.need("candidate", cid)["project"], {}).get("active")
    return bool(active) and c.need("release", active)["manifest"]["candidate"] == cid


def standing(c, cid):
    """Whether this candidate may still land the way it is, and so may everything below it."""
    import delivery
    import work

    cand = c.get("candidate", cid, {})
    t = c.get("ticket", cand.get("ticket") or "", {})
    x = c.get("attempt", cand.get("attempt") or "", {})
    proof = c.get("proof", cid, {})
    if (t.get("candidate") != cid or t.get("attempt") != cand["attempt"] or t["state"] not in OPEN or t.get("hold")
            or not x or not work.working(x) or proof.get("state") not in (None, "running", "passed")):
        return False
    if cand.get("on") and not landed(c, cand["on"]):
        return standing(c, cand["on"])
    now = delivery.heads(c.need("project", cand["project"]))
    return now.keys() == cand["bases"].keys() and all(
        now[n] in (base, cand["pins"][n]) for n, base in cand["bases"].items())


def base(c, t, attempt):
    """The candidate this attempt builds on, if that may still land. Only one that waits for its turn can do so."""
    on = t.get("on")
    return on if on and c.need("attempt", attempt).get("automatic") and standing(c, on) else None


def apart(c, cid):
    """Whether another check of this project can run beside the one of this candidate. Not when they share a place
    outside, and not when a ticket waits for a review by others between its check and its landing."""
    import code_review

    cand, plan = c.need("candidate", cid), c.need("proof", cid).get("plan") or {}
    return (bool(plan) and not plan.get("remote") and plan.get("environment", {}).get("adapter") != "orchard"
            and not code_review.policy(c.need("project", cand["project"])["policy"]))


def below(c, cand):
    """The candidates this one waits for, the lowest first."""
    rows = []
    while cand.get("on") and not landed(c, cand["on"]):
        cand = c.need("candidate", cand["on"])
        rows.insert(0, cand)
    return rows


def waits(c, cand):
    """Whether a ticket below is still on its way. False also when it has failed: then this draft has to move."""
    return bool(cand.get("on")) and not landed(c, cand["on"]) and standing(c, cand["on"])


@contextmanager
def assumed(c, cand):
    """As if every ticket below had landed. Nothing of this is kept."""
    import delivery

    rows = below(c, cand)
    if not rows:
        yield
        return
    c.db.execute("savepoint assumed")
    try:
        for x in rows:
            p = c.need("project", x["project"])
            manifest = delivery.recipe(c, x, p, c.need("ticket", x["ticket"]))[1]
            d = c.get("deployment", p["id"], dict(sequence=0))
            c.put("release", mark(x["id"]), dict(project=p["id"], manifest=manifest, state="active"))
            c.put("deployment", p["id"], dict(d, active=mark(x["id"]), pending=None, sequence=d["sequence"] + 1))
            c.put("pr", x["id"], dict(c.get("pr", x["id"], {}), project=p["id"], ticket=x["ticket"], pins=x["pins"], state="landed"))
        yield
    finally:
        c.db.execute("rollback to assumed")
        c.db.execute("release assumed")


def foreseen(c, cand, t, spec, manifest, history):
    """The key that the check had while the ticket below was only assumed to land. None if something else is there."""
    previous = c.get("release", manifest["previous"] or "")
    if not cand.get("on") or not previous or previous["manifest"]["candidate"] != cand["on"]:
        return None
    return key(t, spec, dict(manifest, previous=mark(cand["on"])), history)


def settle(c, cand):
    """Bind the result to the release that is really there now. False if what was checked is not what would land."""
    import delivery
    import delivery_readiness

    if cand.get("on") and not landed(c, cand["on"]):
        return False
    run = c.need("proof", cand["id"])
    t, _, spec, manifest, history, real = delivery.preflight(c, cand, review=True)
    if run["key"] == real:
        return True
    if run["key"] != foreseen(c, cand, t, spec, manifest, history):
        return False
    bound = dict(run, key=real, manifest=dict(run["manifest"], previous=manifest["previous"]),
                 evidence=list(run["evidence"]), foreseen=dict(key=run["key"], on=cand["on"]))
    if run["passed"]:
        delivery_readiness.seal(c, bound)  # The first seal names the key that was foreseen. It stays in the evidence.
    c.put("verification", run["run"], bound)
    c.put("proof", cand["id"], bound)
    return True
