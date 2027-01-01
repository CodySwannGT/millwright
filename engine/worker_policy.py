"""Intersect funding constraints before routing by preference."""

from core import require
import agent_limit

MODES = ("subscription-only", "local-only", "api-only", "subscription-preferred",
         "lowest-cost", "highest-quality", "fastest")


def validate(record):
    require("routing" not in record or record["routing"] in MODES, "invalid_routing")


def resolve(c, t):
    project = c.need("project", t["project"])
    sources = {"factory": c.need("system", "instance"), "project": project["policy"], "ticket": t}
    values = {name: src["routing"] for name, src in sources.items() if "routing" in src}
    require(all(v in MODES for v in values.values()), "invalid_routing")
    return values


def rank(c, t, p, reasons):
    modes = resolve(c, t)
    provider = p.get("provider")
    sub = provider in ("codex", "claude") and not p.get("metered") and bool(p.get("volume"))
    local = provider == "offline" or (provider == "external" and p.get("network", "none") == "none")
    eligibility = {"subscription-only": sub, "api-only": p.get("metered"), "local-only": local}
    for source, mode in modes.items():
        if mode in eligibility and not eligibility[mode]:
            reasons.append("routing:" + source)
    here = not t.get("place")  # Another machine has a login of its own.
    if sub and here:
        login = c.get("login", p["id"], {})
        if login.get("revision") == p["rev"] and not login.get("available"):
            reasons.append("reauthenticate")
    if p.get("concurrency"):
        occupied = sum(x["state"] == "active" and x["route"]["profile"] == p["id"] for x in c.all("attempt"))
        if occupied >= p["concurrency"]:
            reasons.append("profile_capacity")
    if here and agent_limit.until(c, p):
        reasons.append("quota")
    if p.get("resume"):
        prior = c.get("attempt", p.get("resume_attempt"), {})
        if (prior.get("ticket") != t.get("id") or prior.get("session") != p["resume"]
                or prior.get("route", {}).get("profile") != p["id"]):
            reasons.append("session_scope")
    order = [v for v in modes.values() if v not in eligibility]
    strategy = order[-1] if order else None
    return {"subscription-preferred": int(not sub), "lowest-cost": p.get("expected_cost", p.get("enforced_cash", 0)),
            "highest-quality": -p.get("quality", 1), "fastest": p.get("expected_seconds", 60)}.get(strategy, 0)
