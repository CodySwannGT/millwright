"""One standing yes from the owner in place of one for each ticket.

The setting has its own record. A version that does not know it goes back to asking for every ticket.
Nothing here marks a ticket as approved. The answer is worked out at admission and again while the work
runs, so a change by the owner counts at once.
"""
from collections import Counter
from functools import cached_property

from core import digest, now, require
import faults
import spend_cap
import upstream
from operations import TICKET_START as OPS
from trackers import link

KIND = "ticket_start"
DAY = 86400
MODES = ("ask", "chosen", "everything")
LIMITS = dict(ticket_seconds=3600, ticket_cash=0, day_tickets=20, day_seconds=28800, day_cash=0, chain=3)
USUAL = 900  # The seconds a ticket asks for when nobody said otherwise.
KEPT = 5  # One part in five of each day stays free for errors that a tool reports, and at least enough for one of them.
NAMES = ("ready", "hold", "authors")
PIPELINE = (" Agents may also change how the project is built, checked and released, where a ticket names these files. Whoever "
            "changes them can change what is checked and what gets which credentials. Nothing of that goes out before another agent "
            "has found it fine. The code host has to allow it as well: start.show says under pipeline whether it does.")
FINISHED = ("completed", "cancelled", "rejected", "integrated", "observing")
LANDED = (*FINISHED, "sync_pending")  # No status in the tracker keeps this back.
TRACKER = "tracker"  # On a ticket's own `hold`: its status in the tracker says so, and not the owner.
# These carry their own approval, or are not a change that somebody asked for.
OWN_APPROVAL = ("instrument", "experiment", "consultation", "monitor", "release_request", "review_target",
                "embedded_refresh", "lane_source", "lane_grant")
FACTORY = ("ticket.notice", "mission.scan", "guardrail.choose", "assurance", "product verification")
NEXT = {
    "authorization": "ticket.revise with authorized, or let tickets start within limits with start.set",
    "start_unread": "the next complete read of the tracker",
    "start_waiting": "start.set with waiting include, for tickets that were there before",
    "start_outside": "somebody on the team gives it the ready status, or start.set with this author",
    "start_not_chosen": "the ready status, set after the last change of the text",
    "start_ready_is_default": "start.set with a ready status that new tickets do not get by themselves",
    "start_budget": "a smaller ticket budget, or an owner's approval for this ticket",
    "start_risk": "an owner's approval for this ticket",
    "start_chain": "an owner's approval for this ticket: too many tickets came out of one another",
    "start_day": "tomorrow's allowance, or a higher limit with start.set. Where a tool reports errors, a fifth of each day is kept for them",
    "on_hold": "a different status in the tracker",
    "agent_limit": "nothing. The agent used up its limit. It is tried again by itself, at most an hour later",
    "agent_stuck": "a look at the agent. It says for more than a week that its limit is used up. Sign it in again or change it with profile.put",
    "no_agent": "an enrolled agent that may work on this project, with profile.put. A worker on another machine can take it as well",
    spend_cap.CAUSE: spend_cap.NEXT,
}


def active(c, project):
    rule = c.get(KIND, project)
    return rule if rule and rule["tickets"] != "ask" else None


def watched(c, project):
    """A status that holds tickets back does so also while the owner approves each one."""
    rule = c.get(KIND, project)
    return rule if rule and (rule["tickets"] != "ask" or rule["hold"]) else None


def names(rule):
    """Tells a reading of the tracker made for these names from one made for others."""
    return digest([rule["ready"], rule["hold"]])[:16]


def terms(rule):
    """Who may start. While the owner keeps this as it was, work that has begun need not be chosen again."""
    return {k: rule[k] for k in ("tickets", "ready", "authors")}


def text(t):
    return digest([t["title"], t.get("tracker_body_hash")])


def ordinary(p, t):
    return not p.get("delivery_lane") and not t.get("own_approval") and t["role"] == "implementation" and not any(t.get(k) for k in OWN_APPROVAL)


def crew(c, p, cash=0, enforced=True):
    """Enrolled agents that may change this project. One that costs money for each run needs that much in the ticket's budget, and
    something that ends the run there. With `enforced` false, those that lack only that. With None, both."""
    allowed = p["policy"].get("profiles")
    return sorted(x["id"] for x in c.all("profile")
                  if x.get("enabled") and x.get("authorized") and x["provider"] != "offline" and x.get("expires", 0) > now()
                  and "implementation" in x.get("roles", ["implementation"]) and not x.get("resume")
                  and (not x.get("projects") or p["id"] in x["projects"]) and (not allowed or x["id"] in allowed)
                  and (not x.get("metered") or x["enforced_cash"] <= cash)
                  and (enforced is None or spend_cap.enforced(x) == enforced))


def workers(c, p, t, enforced=True):
    """Who may work on a ticket that starts by itself and names nobody. None when that is settled in another way.

    Worked out each time and never saved on the ticket: agents come and go, and somebody may still name one.
    """
    if (t.get("profiles") or t.get("profile") != "offline" or "edits" in t or t.get("authorized")
            or not active(c, p["id"]) or not ordinary(p, t)):
        return None
    cash = (t.get("budget") or {}).get("cash", 0)
    # A finished change only moves to what is there now. That starts no agent, so it costs nothing.
    return crew(c, p, cash if type(cash) in (int, float) else 0, None if moves(t) else enforced)


def moves(t):
    """Whether this change is finished and only has to go to what is there now, or to the project's own repository."""
    import work

    return work.drafted(t) or upstream.waiting(t)


def uncapped(c, p, t):
    """Whether this ticket has an agent, and nothing would end its runs at what they may cost."""
    if moves(t):
        return False
    found = workers(c, p, t)
    if found is None:
        named = [c.get("profile", key, {}) for key in t.get("profiles") or [t.get("profile") or "offline"]]
        able = [x for x in named if x.get("enabled") and x.get("expires", now()) >= now() and p["id"] in (x.get("projects") or [p["id"]])]
        return bool(able) and not any(map(spend_cap.enforced, able))
    return not found and bool(workers(c, p, t, enforced=False))


def portable(c, p, t):
    """A worker on another machine returns a change of its own. It gets no ticket that names an agent or that one here can do."""
    return (t.get("profiles") or [t.get("profile") or "offline"]) == ["offline"] and not workers(c, p, t)


def staffed(c, t):
    """The ticket as it goes to the router on this machine. Never to the offline worker, which would change nothing."""
    found = workers(c, c.need("project", t["project"]), t)
    require(found != [], "no_agent")
    return dict(t, profiles=found) if found else t


def origin(c, t):
    if t.get("external") and not t.get("own_issue"):
        return "outside" if link(c, t).get("seen", {}).get("outside") else "team"
    if t.get("episode"):
        return "alert"
    return "agent" if t.get("parent") or t.get("source") in FACTORY else "team"


def steady(c, p, t):
    """Whether the standing yes holds for an alert that stops or returns. Its cause is usually still there."""
    rule = ordinary(p, t) and active(c, p["id"])
    return bool(rule and rule["tickets"] == "everything")


def own(c, p, t):
    """The factory's own tickets have no issue in the tracker. The tracker must still be readable."""
    return not t.get("external") and steady(c, p, t)


def observe(rule, old, title, body_hash, fact, ours=lambda marks: False, closed=False, again=False):
    """What the tracker says about one ticket. `chosen` keeps the text that somebody said yes to.

    Where the factory itself put the ticket says nothing new about that, neither yes nor no.
    A closed issue that is opened again is asked for anew. `opened` says when that was seen. It only counts when the
    issue was seen closed since the owner's last word on what may start. Otherwise it may have been open before that.
    Who opened it is not known here, so this says nothing about whether the team chose it.
    """
    marks = {m.strip().casefold() for m in fact["marks"]}
    before = old.get("seen", {})
    given = fact["default"]
    if given is None:
        # Jira does not say which status new tickets get. A stranger's ticket that never was in another one got it by itself.
        seen_so = before.get("names") == names(rule)
        given = fact["outside"] and not before.get("chosen") and (not seen_so or before["default"])
    default = bool(given and marks & set(rule["ready"]))
    chosen = None
    placed = ours(marks)
    # A new issue begins somewhere. Where the factory's own one began, nobody has said "not now" by that.
    held = sorted(marks & set(rule["hold"]))
    free = bool(held and fact.get("own") and (placed or fact["unmoved"] and (
        before.get("free") == held if old else fact.get("triage") or fact["default"] is not False)))
    if placed:
        chosen = before.get("chosen")
    elif marks & set(rule["ready"]) and not default:
        chosen = (None if before.get("placed") else before.get("chosen")) or digest([title, body_hash])
    shut, opened = before.get("closed", 0), before.get("opened")
    if old.get("route") in rule["routes"]:  # It is listed once its first complete read is over.
        edge = max(rule["since"], rule.get("everything_since", 0))
        if closed and shut <= edge:
            shut = now()
        if again and not placed and shut > edge:
            opened = now()
    return dict(**({"placed": True} if placed else {}), **({"closed": shut} if shut else {}), **({"opened": opened} if opened else {}), **({"finished": True} if fact.get("finished") else {}),
                names=names(rule), outside=fact["outside"], author=fact["author"] if fact["outside"] else None,
                hold=bool(held and not free), chosen=chosen, default=default, **({"free": held} if free else {}))


def first_read(c, rule, route):
    """Tickets that were there when a tracker was first read do not start by surprise."""
    if route not in rule["routes"]:
        c.put(KIND, rule["project"], dict(rule, routes=dict(rule["routes"], **{route: now()})), rule["rev"])


def start_anew(c, project, routes):
    """The next complete read of these lists counts as their first one."""
    rule = c.get(KIND, project, {})
    left = {ident: at for ident, at in rule.get("routes", {}).items() if ident not in routes}
    if left != rule.get("routes", {}):
        c.put(KIND, project, dict(rule, routes=left), rule["rev"])


class Usage:
    """What started without a person in the last 24 hours. Read once for each scan of the queue."""

    def __init__(self, c):
        self.c = c
        self.errors = {}  # The part of it that went to reported errors.
        self.took = {}  # The seconds of each ticket so far, on any day.

    @cached_property
    def reported(self):
        """The projects for which a tool can report errors."""
        return {r["project"] for r in self.c.all("route") if r.get("enabled") and "intake" in r["actions"]}

    @cached_property
    def projects(self):
        import work

        found, at = {}, now()
        since = at - DAY
        for a in self.c.all("attempt"):
            if not a.get("start"):
                continue
            rows = [found.setdefault(a["start"]["project"], dict(tickets=set(), seconds=0, cash=0))]
            if a["start"].get("origin") == "alert":
                rows.append(self.errors.setdefault(a["start"]["project"], dict(tickets=set(), seconds=0, cash=0)))
            # Reading a ticket takes time from the day, and is not another ticket.
            if a["started"] > since and "prepares" not in a["start"]:
                for row in rows:
                    row["tickets"].add(a["ticket"])
            end = work.ends(a, at) if a["state"] == "active" else a.get("ended", a["expires"])
            self.took[a["ticket"]] = self.took.get(a["ticket"], 0) + work.worked(dict(a, ended=end) if a["state"] != "active" else a)
            if end > since:
                # Of work that began earlier, only the part within these 24 hours counts. When it cost what is not known.
                # Waiting for others is no work.
                for row in rows:
                    row["seconds"] += work.worked(dict(a, ended=end) if a["state"] != "active" else a, since)
                    row["cash"] += self.c.get("reservation", a["id"], {}).get("debit", {}).get("cash", 0)
        return found

    def of(self, project):
        return self.projects.get(project, dict(tickets=set(), seconds=0, cash=0))

    def rest(self, t, seconds):
        """What this ticket may still take of the time it asks for. Its earlier tries are in the count of their day already."""
        self.of(t["project"])  # Counts everything once.
        return max(0, seconds - self.took.get(t["id"], 0))

    def full(self, t, limits, seconds, cash, starts=True):
        """Whether the day has no room for this ticket. Some of it is kept for reported errors, which cannot wait until tomorrow.

        The first other ticket of a day always finds room, however small the limits are. What is done for a ticket that runs
        already is no other ticket. Then nothing counts but the time, also when the owner has lowered another limit since.
        """
        used = self.of(t["project"])
        errors = self.errors.get(t["project"], dict(tickets=set(), seconds=0, cash=0))
        others = used["tickets"] - errors["tickets"] - {t["id"]}
        keeps = not t.get("episode") and others and t["project"] in self.reported
        for limit, spent, more, gone, least in (
                (limits["day_tickets"], len(used["tickets"]), int(starts and t["id"] not in used["tickets"]), len(errors["tickets"]), 0),
                (limits["day_seconds"], used["seconds"], seconds, errors["seconds"], USUAL),
                (limits["day_cash"], used["cash"], cash, errors["cash"], 0)):
            kept = max(0, max(least, limit / KEPT) - gone) if keeps and more else 0
            if (starts or more) and spent + more > limit - kept:
                return True
        return False


def held(c, t):
    if not t.get("external") or not watched(c, t["project"]):
        return False
    seen = link(c, t).get("seen")
    # An older version drops what was seen when it reads a changed ticket. The next complete read says it again.
    return bool(seen["hold"]) if seen else t.get("hold") == TRACKER


def unread(c, t):
    """Whether its status may hold this ticket back is not known: not read since the setting, or since an older version ran."""
    rule = watched(c, t["project"]) if t.get("external") else None
    row = link(c, t) if rule and rule["hold"] else {}
    route = c.get("route", row.get("route") or "", {})
    return bool(route.get("enabled") and "sync" in route["actions"] and row.get("seen", {}).get("names") != names(rule))


def own_hold(c, t, wanted):
    """What the owner's word on a hold leaves on the ticket. The status in the tracker is not the owner's to lift here."""
    return bool(wanted) or (TRACKER if t["state"] not in LANDED and (held(c, t) or unread(c, t)) else False)


def mirror(c, t, hold):
    """A version without this setting knows only a ticket's own hold, so the tracker's word is kept there too.

    Here `held` decides, and the owner's own hold stays as it is.
    """
    if hold and not t.get("hold") and t["state"] not in LANDED:
        c.put("ticket", t["id"], dict(t, hold=TRACKER))
    elif not hold and t.get("hold") == TRACKER:
        c.put("ticket", t["id"], dict(t, hold=False))


def _read_lately(c, route):
    """What the tracker said about a ticket counts as long as the factory can still read it."""
    row = c.get("sync", route, {})
    return bool(c.get("route", route, {}).get("enabled") and row.get("complete") and 0 <= now() - row.get("updated", 0) <= 300)


def reasons(c, p, t, *, admit=True, usage=None, rule=None):
    """Empty when the owner's standing yes covers this ticket. Says nothing about whether it is complete."""
    rule = rule or active(c, p["id"])
    if not rule or not ordinary(p, t):
        return ["authorization"]
    why = []
    start = t.get("start", {})
    begun = start.get("text") == text(t)
    chosen = begun and start.get("terms") == terms(rule)
    came = t["created"]
    if t.get("external"):
        row = link(c, t)
        seen = row.get("seen", {})
        if seen.get("names") != names(rule) or row.get("route") not in rule["routes"] or not _read_lately(c, row["route"]):
            return ["authorization", "start_unread"]
        chosen = chosen or seen["chosen"] == text(t)
        if seen["outside"] and not chosen and (seen["author"] or "").casefold() not in rule["authors"]:
            why.append("start_outside")
        elif seen["default"] and rule["tickets"] == "chosen":
            why.append("start_ready_is_default")
        elif rule["tickets"] == "chosen" and not chosen:
            why.append("start_not_chosen")
        since, came = max(rule["since"], rule["routes"][row["route"]]), max(came, seen.get("opened", 0))
    else:
        if rule["tickets"] == "chosen" and not chosen:
            why.append("start_not_chosen")
        since = rule["since"]
    if not begun and (came <= since and t["id"] not in rule.get("included", ()) or not chosen and came <= rule.get("everything_since", 0)):
        why.append("start_waiting")
    limits, budget = rule["limits"], t.get("budget") or {}
    seconds, cash = budget.get("seconds", USUAL), budget.get("cash", 0)
    if not all(type(v) in (int, float) for v in (seconds, cash)):
        return ["authorization", *why, "start_budget"]
    if seconds > limits["ticket_seconds"] or cash > limits["ticket_cash"]:
        why.append("start_budget")
    if t.get("risk") != "routine":
        why.append("start_risk")
    if t.get("depth", 0) > limits["chain"]:
        why.append("start_chain")
    if admit and not why:
        usage = usage or Usage(c)
        if usage.full(t, limits, usage.rest(t, seconds), cash):
            why.append("start_day")
    return ["authorization", *why] if why else []


def evidence(c, t):
    """Kept with the attempt: whose yes this work relied on."""
    if isinstance(t.get("consultation"), dict) and "prepares" in t["consultation"]:
        return dict(start={"project": t["project"], **{k: t["consultation"][k] for k in ("prepares", "judges") if k in t["consultation"]}})
    if t.get("authorized"):
        return {}
    rule = active(c, t["project"])
    if not rule or not ordinary(c.need("project", t["project"]), t):
        return {}
    return dict(start=dict(project=t["project"], rule=rule["rev"], terms=terms(rule), text=text(t), origin=origin(c, t)))


def fill(c):
    """An alert that the project already maps to one outcome needs nobody to repeat it."""
    import ticket_investigation

    for t in c.all("ticket"):
        if t["state"] != "submitted" and not t.get("source_changed"):
            continue
        with faults.apart(c, "ticket", t["id"]):
            if (t.get("source_changed") and t.get("episode") and not t.get("external") and not t.get("attempt")
                    and t["state"] not in FINISHED and steady(c, c.need("project", t["project"]), t)):
                # Its alert stopped before the standing yes, or under a version that made that a reason to wait.
                t = c.put("ticket", t["id"], {k: v for k, v in t.items() if k != "source_changed"})
            if (t["state"] != "submitted" or t.get("attempt") or t.get("authorized") or t.get("hold")
                    or t["scope"] and t["acceptance"]):
                continue
            p = c.need("project", t["project"])
            if (not p["policy"].get("review", {}).get("bindings") or not active(c, p["id"])
                    or reasons(c, p, t, admit=False) or held(c, t)):
                continue
            found = ticket_investigation.current(c, p, t)
            if found["ready"] and found["gaps"] and set(found["gaps"]) <= set(found["proposal"]):
                c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=found["proposal"]))


def resume(c):
    """A version without this setting suspends work that relied on it. Go on once nothing else is in the way."""
    import work

    for t in c.all("ticket"):
        if t["state"] != "suspended":
            continue
        with faults.apart(c, "ticket", t["id"]):
            if (t["cause"] != "ineligible" or t.get("authorized") or t.get("attempt")
                    or t.get("start", {}).get("text") != text(t) or t.get("review_target") or t.get("review_submission")
                    or c.get("pr", t.get("candidate") or "")):  # From there on, something may have landed.
                continue
            last = c.get("attempt", t.get("last_attempt") or "", {})
            if (last.get("start") and last.get("reason") == "ineligible" and not last.get("launching")
                    and not work.blockers(c, t, False)):
                work.transition(c, t, "ready", "the owner's setting counts again")


def stopped(c, rule):
    """Work that had begun and no longer fits, because the owner changed who may start. Says what changed."""
    p, new, found = c.need("project", rule["project"]), terms(rule), []
    for t in c.all("ticket"):
        old = t.get("start", {}).get("terms")
        if (t["project"] != p["id"] or not old or old == new or t.get("authorized") or t["start"]["text"] != text(t)
                or t["state"] in FINISHED
                or not (why := reasons(c, p, t, admit=False))):
            continue
        found.append(dict(ticket=t["id"], state=t["state"], stopped="terms changed", reasons=why,
                          changed={k: dict(before=old[k], now=new[k]) for k in new if old[k] != new[k]}))
    return found


def _names(value):
    require(isinstance(value, list) and len(value) <= 50 and all(isinstance(v, str) and v.strip() and len(v) <= 100
                                                                 for v in value), "invalid_names")
    return sorted({v.strip().casefold() for v in value})


def _limits(value, before):
    require(isinstance(value, dict) and set(value) <= set(LIMITS), "invalid_limits")
    merged = {**before, **value}
    for key, amount in merged.items():
        whole = type(amount) is int
        require((whole or "cash" in key and type(amount) is float) and 0 <= amount < 10**9, "invalid_limits", key)
    require(0 < merged["ticket_seconds"] <= merged["day_seconds"] and merged["day_tickets"] > 0
            and merged["ticket_cash"] <= merged["day_cash"] and merged["chain"] <= 6, "invalid_limits")
    return merged


def outlook(c, p, rule):
    """Where every open ticket would stand under this setting."""
    import work

    why, starts, incomplete, outside = Counter(), [], 0, Counter()
    total = 0
    reads = work._QueueReads(c)
    for t in c.all("ticket"):
        if t["project"] != p["id"] or t["state"] not in work.CLAIMABLE or t.get("external_closed"):
            continue
        total += 1
        found = [] if t.get("authorized") else reasons(c, p, t, admit=False, rule=rule)
        why.update(r for r in found if r != "authorization" or len(found) == 1)
        if "start_outside" in found:
            outside[link(c, t)["seen"]["author"] or "unknown"] += 1
        if not found:
            gaps = [r for r in work.blockers(c, t, False, reads=reads)
                    if r.startswith("missing_") or r in ("unverified_acceptance", "source_changed")]
            if gaps:
                incomplete += 1
            else:
                starts.append(t["id"])
    return dict(open=total, complete=len(starts), tickets=sorted(starts)[:20], need_details=incomplete,
                wait_for=dict(sorted(why.items())), outside_authors=dict(outside.most_common(10)))


def filling(c, project):
    import ticket_prepare
    return ticket_prepare.summary(c, project)


def looked(c, project):
    import second_look
    return second_look.summary(c, project)


def faster(c, project):
    import faster_checks
    return faster_checks.summary(c, project)


def pipeline(c, project):
    import publication
    return publication.opened(c, project)


def connection(c, project):
    import follow
    return follow.summary(c, project)


def _strict(c, p):
    import faster_checks
    return faster_checks.strict(c, p)


def voice(c, project):
    import ticket_voice
    return ticket_voice.summary(c, project)


def voice_warnings(c, project, rule):
    import ticket_voice
    return ticket_voice.warnings(c, project, rule.get("tell"))


def issues(c, tell):
    import ticket_issue
    return ticket_issue.effect(c, tell)


def people(c, project):
    import ticket_people
    return ticket_people.count(c, project)


def show(c, a):
    require(set(a) <= {"project"}, "invalid_start")
    p = c.need("project", a["project"])
    rule = c.get(KIND, p["id"])
    if not rule:
        return dict(project=p["id"], revision=0, tickets="ask", limits=LIMITS, people=people(c, p["id"]), **spend_cap.told(c, p["id"]),
                    next="Every ticket waits for ticket.revise with authorized. Preview start.set to change that.")
    used = Usage(c).of(p["id"])
    return dict(project=p["id"], revision=rule["rev"], tickets=rule["tickets"], limits=rule["limits"],
                **{k: rule[k] for k in NAMES}, agents=crew(c, p), **spend_cap.told(c, p["id"]),
                last_day=dict(tickets=len(used["tickets"]), seconds=round(used["seconds"]), cash=used["cash"]),
                now=outlook(c, p, active(c, p["id"])) if rule["tickets"] != "ask" else None,
                stopped=stopped(c, rule), agent=rule.get("agent"), filling=filling(c, p["id"]), look=looked(c, p["id"]),
                faster_checks=faster(c, p["id"]), pipeline=pipeline(c, p["id"]), upstream=connection(c, p["id"]),
                tell=rule.get("tell"), on_the_tickets=voice(c, p["id"]), people=people(c, p["id"]),
                warnings=voice_warnings(c, p["id"], rule), meaning=NEXT)


def configure(c, a):
    require(c.actor == c.role == "owner", "denied")
    require(set(a) <= {"project", "expected", "tickets", "limits", "waiting", "agent", "look", "faster_checks", "pipeline", "upstream", "tell", "approve", *NAMES}, "invalid_start")
    p = c.need("project", a["project"])
    before = c.get(KIND, p["id"], {})
    require(type(a.get("expected")) is int and a["expected"] == before.get("rev", 0), "stale_revision")
    require(a["tickets"] in MODES, "invalid_start")
    require(a.get("waiting", "leave") in ("leave", "include"), "invalid_start")
    require(not p.get("delivery_lane") or a["tickets"] == "ask", "lane_approval",
            "Tickets on a delivery lane need their own approval.")
    rule = dict(project=p["id"], tickets=a["tickets"], limits=_limits(a.get("limits", {}), before.get("limits", LIMITS)),
                **{k: _names(a.get(k, before.get(k, []))) for k in NAMES})
    agent = a["agent"] if "agent" in a else before.get("agent")
    if agent and ("agent" in a or a["tickets"] != "ask"):
        import ticket_prepare
        rule["agent"] = ticket_prepare.validate(c, p["id"], agent)
    elif agent:
        rule["agent"] = agent  # Kept for when tickets may start again. It is checked then.
    require(type(a.get("look", True)) is bool, "invalid_start", "look takes true or false.")
    if not a.get("look", before.get("look", True)):
        rule["look"] = False
    require(type(a.get("faster_checks", True)) is bool, "invalid_start", "faster_checks takes true or false.")
    if not a.get("faster_checks", before.get("faster_checks", True)):
        rule["faster_checks"] = False
    elif rule.get("agent") and a["tickets"] == "everything" and "look" not in rule and not _strict(c, p):
        rule["faster_checks"] = True  # Only a yes to the preview that says so. One from before did not know of this.
    require(type(a.get("pipeline", False)) is bool, "invalid_start", "pipeline takes true or false.")
    looks = rule.get("agent") and a["tickets"] != "ask" and "look" not in rule and not _strict(c, p)
    require(looks or not a.get("pipeline"), "invalid_start", "pipeline needs an agent that looks at every finished change: name one "
            "in agent, leave look on and let tickets start. With the level regulated it stays off.")
    if looks and a.get("pipeline", before.get("pipeline", False)):
        rule["pipeline"] = True  # Without the look it is gone, and comes back only when somebody asks for it again.
    import follow
    most = follow.most(c, p["id"])
    far = a.get("upstream", before.get("upstream", most if a["tickets"] != "ask" else None))
    require(far in (None, False, *follow.FAR), "invalid_start", "upstream takes follow, send or false.")
    require("upstream" not in a or not far or far == most or (far, most) == ("follow", "send"), "no_connection",
            "No connection of this project allows that. git.connect or the GitHub App's actions say what it may do.")
    if far is not None:
        rule["upstream"] = far  # Like the one above: only a yes to the preview that says so.
    tell = a["tell"] if "tell" in a else before.get("tell")
    if tell and ("tell" in a or a["tickets"] != "ask"):
        import ticket_voice
        rule["tell"] = ticket_voice.validate(c, p["id"], rule, tell)
        if "tell" in a:  # A list that was connected later must not keep the owner from changing a limit.
            ticket_voice.ticket_issue.check(c, p["id"], rule["tell"])
    elif tell:
        rule["tell"] = tell
    require(a["tickets"] != "chosen" or rule["ready"], "ready_status_required")
    require(not set(rule["ready"]) & set(rule["hold"]), "status_conflict")
    stamp, routes = now(), before.get("routes", {})
    since, included = before.get("since", 0), before.get("included", [])
    if before.get("tickets", "ask") == "ask":
        since, included = stamp, []
        routes = {r["id"]: stamp for r in c.all("route") if r["project"] == p["id"] and "sync" in r["actions"]
                  and c.get("sync", r["id"], {}).get("complete")}
    # What nobody chose while only chosen tickets could start was there before, too.
    everything = stamp if before.get("tickets") == "chosen" and a["tickets"] == "everything" else before.get("everything_since", 0)
    if a.get("waiting") == "include":
        # Only what the owner has seen on this list. Whatever else was there keeps waiting.
        included = sorted(t["id"] for t in c.all("ticket") if t["project"] == p["id"] and ordinary(p, t)
                          and t["state"] not in FINISHED and not t.get("external_closed"))
        since, everything, routes = stamp, 0, dict.fromkeys(routes, stamp)
    full = dict(rule, since=since, routes=routes, **({"included": included} if included else {}),
                **({"everything_since": everything} if everything else {}),
                **({"tell_since": before.get("tell_since") if before.get("tell") else stamp} if rule.get("tell") else {}))
    now_open = outlook(c, p, full) if a["tickets"] != "ask" else None
    proposal = dict(project=p["id"], revision=before.get("rev", 0), setting=rule, waiting=a.get("waiting", "leave"),
                    included=included if a.get("waiting") == "include" else [])
    if found := voice_warnings(c, p["id"], rule):
        proposal["warnings"] = found
    approval = digest([c.instance, "start.set", proposal])
    if "approve" not in a:
        most = rule["limits"]
        return dict(applied=False, **proposal, now=now_open, agents=crew(c, p), **spend_cap.told(c, p["id"]), meaning=NEXT, approve=approval,
                    effect="Every ticket waits for an approval." if a["tickets"] == "ask" else
                    f"Tickets start without another approval: at most {most['day_tickets']} and "
                    f"{most['day_seconds']} seconds of work in 24 hours, {most['day_cash']} in cash." +
                    (" A fifth of that is kept for errors that a tool reports." if p["id"] in Usage(c).reported else "") +
                    (" An agent fills in what a ticket leaves out" + (
                        "." if "look" in rule else ", and looks at every finished change before it goes out.") if rule.get("agent") else
                     " A ticket that leaves something out waits for somebody to add it.") +
                    (" The factory makes the project's own checks faster by itself, one change at a time, and checks as much as before."
                     if rule.get("faster_checks") else "") +
                    (PIPELINE if rule.get("pipeline") else "") +
                    follow.effect(c, p["id"], rule.get("upstream")) +
                    (" The factory writes on the tickets. Whoever can read a ticket can read that, too." if rule.get("tell") else "") +
                    issues(c, rule.get("tell")))
    require(a["approve"] == approval, "approval_changed")
    saved = c.put(KIND, p["id"], full, a["expected"])
    if not rule["hold"]:  # Nobody reads the status for this any more.
        for t in c.all("ticket"):
            if t["project"] == p["id"]:
                mirror(c, t, False)
    return dict(applied=True, revision=saved["rev"], **{k: v for k, v in proposal.items() if k != "revision"})


def brief(c, project):
    rule = c.get(KIND, project)
    return dict(tickets=rule["tickets"], limits=rule["limits"]) if rule else dict(tickets="ask")


def summary(c):
    usage = Usage(c)
    return {r["project"]: dict(tickets=r["tickets"], limits=r["limits"],
                               last_day_tickets=len(usage.of(r["project"])["tickets"]), stopped=stopped(c, r)[:20])
            for r in c.all(KIND)}


def handle(c, op, a):
    return show(c, a) if op == "start.show" else configure(c, a)
