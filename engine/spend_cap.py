"""What ends a run that costs money once it has cost as much as it may.

`enforced_cash` in a profile is only a number. So the factory asks here what makes it true. An agent that is not listed gets no
work while its runs cost money. Its tickets go to another one or wait.
"""

from core import Error, require

CAUSE = "agent_uncapped"
# How its own program hears of the amount, and ends the run there. The command is built from this, so what it says is what is done.
STOPS = dict(claude=lambda cash: ["--max-budget-usd", str(cash)])
WAY = ("With profile.put, give it a login whose runs cost nothing extra, such as a subscription, and leave out metered. Or enroll "
       + " or ".join(STOPS) + " with a key instead")
NEXT = ("an agent that ends a run once it has cost what it may. Nothing ends the runs of this one. " + WAY
        + ". A ticket that names this agent then has to name the other one")


def enforced(p):
    """Whether a run ends at what it may cost. One that costs nothing extra needs no end."""
    return not p.get("metered") or p.get("provider") in STOPS


def arguments(p):
    """Nothing starts without these. Whoever builds the command has to ask for them."""
    require(enforced(p), CAUSE)
    return STOPS[p["provider"]](p["enforced_cash"]) if p.get("metered") else []


def enroll(p):
    """One that is turned off gets no work, so it may be kept as it is."""
    if p.get("enabled", True) and not enforced(p):
        raise Error("unbounded_meter", f"Nothing ends a run of {p['provider']} once it has cost enforced_cash, so it can cost more.",
                    next=WAY + ". To turn off an agent that is there already, use profile.enable with enabled false.")


def told(c, project=None):
    """The agents that get no work for this reason. No alert, because alerts hold up the factory's updates."""
    rows = [dict(agent=p["id"], provider=p["provider"], next=f"{WAY}. Or turn it off: millwright profile enable --id {p['id']} --enabled false")
            for p in c.all("profile")
            if p.get("enabled") and not enforced(p) and (not project or not p.get("projects") or project in p["projects"])]
    return dict(no_spend_cap=rows) if rows else {}
