"""The factory picks a change to a project's own checks by itself, and sees later whether it was worth it.

The examining agent offers such changes. One that costs nothing and keeps every check needs no person. There is one at a
time. Another agent has to find that it checks as much as before, or it does not go out. What would need a person is dropped
and named in `start.show`. When the last changes saved less time than they took, it stops until the checks get clearly slower.
"""
from datetime import datetime, timezone
from statistics import median

import assurance
import check_history
import guardrail_answers as answers
import guardrail_look
import second_look
import ticket_start
import upstream
from core import digest, now
from guardrail_questions import RESULTS

KIND = "faster_checks"
CHECK, DAY = 3600, 86400
FIRST, EVERY, LAST, STUCK = 8 * DAY, 7 * DAY, 42 * DAY, 14 * DAY
KEPT, WEEKS, WORSE = 20, 4, 1.5
MORE = 1.2  # Times the machine time from before. Below that it may be chance.
WHY = dict(no_agent="start.set names no agent for this project", ask="tickets need their own approval here",
           chosen="only chosen tickets start here", off="start.set has look false", faster_off="start.set has faster_checks false",
           regulated="the level regulated wants a proof that no check was removed. Pick one yourself with guardrail.choose",
           not_asked="nobody has said yes to this here yet. Send start.set again and approve its preview",
           needs_a_person="it needs somebody's decision", unclear="another agent could not see whether as much is checked as before", attempt_limit="the agents did not manage it", stuck="nothing came of it in time",
           pipeline_closed="it changes files that the code host does not let the factory change",
           tries_used_up="the agent that gets tickets ready could not describe it", not_approved="the agent in start.set may not be used any more", not_worth_it="the last two saved less time than they took")


def setting(c, project):
    """Why the factory picks nothing here. None when it does."""
    rule, why = second_look.setting(c, project)
    return why or ("chosen" if rule["tickets"] != "everything" else "faster_off" if rule.get("faster_checks") is False
                   else "regulated" if strict(c, c.need("project", project)) else None if rule.get("faster_checks") else "not_asked")


def strict(c, p):
    """This level wants a proof that no check was removed. The factory has only another agent's word for it."""
    return bool(assurance.stored(c, p)) and (assurance.settings_of(c, p) or {}).get("tier") not in ("prototype", "standard")


def schedule(c):
    """Look at each project once an hour. What fails in one stops no other."""
    system = c.need("system", "instance")
    if not system["autonomous"] or system["paused"]:
        return
    for rule in c.all(ticket_start.KIND):
        row = c.get(KIND, rule["project"], {})
        if (row.get("due", 0) <= now() or _came_back(c, row)) and (row.get("picks") or not setting(c, rule["project"])):
            problem = guardrail_look.attempt(c, step, rule["project"])
            row = c.get(KIND, rule["project"], dict(project=rule["project"], picks=[]))
            c.put(KIND, rule["project"], dict(row, due=now() + CHECK, problem=problem))


def _came_back(c, row):
    """A try ended. Whether there is another one is decided before an agent starts again."""
    open_ = [x for x in row.get("picks", ()) if not x.get("end") and not x.get("done")]
    return any(t["state"] == "repair" and not t.get("attempt") for x in open_ if (t := c.get("ticket", x["ticket"])))


def step(c, project):
    p = c.need("project", project)
    row = c.get(KIND, project, dict(project=project, picks=[]))
    picks = [x if x.get("end") else _follow(c, p, x) for x in row["picks"]]
    if picks != row["picks"]:
        row = c.put(KIND, project, dict(row, picks=picks))
    if not setting(c, project) and all(x.get("end") for x in picks) and not _rests(c, p, picks):
        if found := _pick(c, p, picks):
            c.put(KIND, project, dict(row, picks=[*picks, found][-KEPT:]))


def _offers(c, p):
    """What the examining agent offers for the checks, each with the answer it belongs to."""
    for name in sorted(RESULTS, key=lambda name: name != "shipping.keeps-up"):
        record = answers.stored(c, p, name) or {}
        for offer in record.get("options", ()) if record.get("state") in ("missing", "partial") else ():
            yield record, offer, _mark(offer)


def _mark(offer):
    return digest([offer["title"], offer["tradeoffs"]])


def _free(offer):
    return offer["spending"] == "none" and offer.get("effect") == "same"


def _pick(c, p, picks):
    """Open a ticket for the first offer that needs nobody. The agent puts what helps most first."""
    import guardrails

    tried = {x["offer"] for x in picks} | {_mark(r["choice"]["offer"]) for r, *_ in _offers(c, p) if r.get("choice", {}).get("offer")}
    # An answer from before the last change says nothing about what is slow now.
    since = max((x.get("seen", x["done"]) for x in picks if x.get("done")), default=0)
    fits = [(record, offer, mark) for record, offer, mark in _offers(c, p)
            if _free(offer) and mark not in tried and record["updated"] >= since]
    if not fits:
        return None
    areas, _, risks = guardrails.coverage(c, p, risks=True)
    questions = {q["id"]: q for area in areas.values() for q in area["questions"]}
    for record, offer, mark in fits:
        if questions.get(record["question"], {}).get("next") == "choose":  # Otherwise a person spoke, or the answer is out of date.
            saved = answers.choose(c, p, dict(project=p["id"], question=record["question"], option=offer["id"], expected=record["rev"],
                                              respondent_kind="agent"), risks, areas, alone=True)
            return dict(question=record["question"], offer=mark, title=offer["title"], ticket=saved["choice"]["ticket"], at=now(),
                        before={name: wait for name, weeks in _weeks(c, p).items() if (wait := _wait(weeks[-2:])) is not None},
                        machine_before={name: time for name, weeks in _weeks(c, p).items() if (time := _machine(weeks[-2:])) is not None})
    return None


def _weeks(c, p):
    """The weeks of each repository in which enough changes came to say how long they waited."""
    return {name: [w for w in row["weeks"] if w["wait_minutes"] is not None]
            for name, row in check_history.current(c, p).items() if row["state"] == "read"}


def _wait(weeks):
    return median(w["wait_minutes"] for w in weeks) if weeks else None


def _machine(weeks):
    known = [w["machine_minutes"] for w in weeks if w.get("machine_minutes") is not None]
    return median(known) if known else None


def _follow(c, p, x):
    """What became of the change that was picked last."""
    import work

    t = c.need("ticket", x["ticket"])
    if x.get("done"):
        return _measure(c, p, x)
    if t["state"] in answers.CLOSED:
        return dict(x, end="dropped", why=t["cause"])
    if t["state"] in ticket_start.FINISHED:
        changed = c.get("candidate", t.get("candidate") or "", {}).get("changed", {})
        return dict(x, done=now(), repositories=sorted(name for name, paths in changed.items() if paths), seconds=_took(c, t))
    if t.get("attempt") or t.get("authorized") or t.get("hold") or upstream.waiting(t):
        return x  # Somebody works on it, or a person has said what is to become of it, or it is finished and has to be sent.
    fill = c.get("ticket_fill", t["id"], {})
    # A finished draft takes no more tries. It only has to move.
    tried = work.counted(t) >= t.get("max_attempts", 4) and not work.drafted(t)
    why = (setting(c, p["id"]) or (fill["why"] if fill.get("state") == "failed" and not fill.get("after") else None)
           or ("needs_a_person" if "start_risk" in ticket_start.reasons(c, p, t) else None)
           or ("attempt_limit" if tried else None)
           # Whoever makes the change was told once what is missing. Trying on would only cost time.
           or ("unclear" if [k["state"] for k in c.get(second_look.KIND, t["id"], {}).get("looks", [])][-2:] == ["cannot_tell"] * 2 else None)
           or ("stuck" if now() - x["at"] >= STUCK else None))
    if not why:
        return x
    work.transition(c, t, "cancelled", "nobody is asked about a faster check: " + why, authorized=False)
    return dict(x, end="dropped", why=why)


def _took(c, t):
    """Seconds that agents worked on it: on the change, on getting it ready and on looking at it."""
    import work

    return round(sum(work.worked(a) for a in c.all("attempt") if t["id"] in (a["ticket"], a.get("start", {}).get("prepares"))))


def _measure(c, p, x):
    """Compare how long changes waited before and after, once there are enough of them."""
    age, day = now() - x["done"], datetime.fromtimestamp(x["done"], timezone.utc).strftime("%Y-%m-%d")
    weeks = {name: [w for w in rows if w["start"] > day] for name, rows in _weeks(c, p).items() if name in x["repositories"] and name in x["before"]}
    after = {name: rows for name, rows in weeks.items() if rows}
    if after and len(after) == len(weeks):
        saved = sum((x["before"][name] - _wait(rows)) * median(w["merged"] for w in rows) for name, rows in after.items())
        read = check_history.current(c, p)
        before, machine = x.get("machine_before", {}), {name: time for name, rows in after.items() if (time := _machine(rows)) is not None}
        # Each of these minutes can cost money in a private repository. In a public one it usually costs none.
        more = sorted(name for name, time in machine.items() if read[name].get("private") and name in before
                      and time >= MORE * before[name] and time - before[name] >= 1)
        if more:
            guardrail_look.again(c, p["id"], RESULTS)  # Somebody looks at once for what brings it down again.
        return dict(x, end="measured", after={name: _wait(rows) for name, rows in after.items()}, saved_minutes_a_week=round(saved, 1),
                    machine_after=machine, costs_more=more, worth_it=saved * 60 * WEEKS > x["seconds"] and not more,
                    seen=max(read[name]["at"] for name in after))
    if age >= LAST:
        return dict(x, end="not_measured")
    if age >= FIRST and now() - x.get("asked", 0) >= EVERY:
        # Another examination reads the history again and says what is slow now.
        guardrail_look.again(c, p["id"], RESULTS)
        return dict(x, asked=now())
    return x


def _rests(c, p, picks):
    """Whether the last two were not worth it, and no repository waits clearly longer since."""
    last = [x for x in picks if x["end"] == "measured"][-2:]
    if len(last) < 2 or any(x["worth_it"] for x in last):
        return False
    waits = {name: _wait(weeks[-2:]) for name, weeks in _weeks(c, p).items()}
    return not any(waits.get(name) is not None and waits[name] >= WORSE * was for name, was in last[-1]["after"].items())


def summary(c, project):
    """For `start.show`: what was picked, what it brought, and what was left for a person."""
    p, row = c.need("project", project), c.get(KIND, project, {})
    picks, why = row.get("picks", []), setting(c, project)
    if not why and all(x.get("end") for x in picks) and _rests(c, p, picks):
        why = "not_worth_it"
    tried = {x["offer"] for x in picks}
    left = [dict(title=offer["title"], why="it costs money or does not say" if offer["spending"] != "none" else "it would check less before a release")
            for _, offer, mark in _offers(c, p) if not _free(offer) and mark not in tried]
    shown = ("title", "ticket", "at", "before", "after", "saved_minutes_a_week", "worth_it", "why")
    # What the code host does not tell is named. It never looks like no cost.
    machine = lambda x: {name: dict(before=x.get("machine_before", {}).get(name, "not known"), after=x.get("machine_after", {}).get(name, "not known"),
                                    **({"costs_more": True} if name in x.get("costs_more", ()) else {})) for name in x["after"]}
    return dict(on=not why, **({"why": WHY[why]} if why else {}), **({"problem": row["problem"]} if row.get("problem") else {}),
                picked=[dict({k: WHY.get(x[k], x[k]) if k == "why" else x[k] for k in shown if x.get(k) is not None}, **({"machine_minutes": machine(x)} if x.get("after") else {}), state=x.get("end") or ("landed" if x.get("done") else "open"))
                        for x in picks[-5:]], left_for_a_person=left)
