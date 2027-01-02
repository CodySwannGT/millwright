"""Whether anyone would notice that a change made the product better or worse for the people who use it.

An agent looks for what is measured already and proposes. The owner only says what matters. Their pick becomes an objective,
and from then on that objective answers the question, here and in mission.status. Nobody enters anything twice.
"""

from core import require, safe

QUESTION = "running.outcome"
NEEDS = {"metric", "denominator", "cohort", "source", "window", "min_sample", "guardrails", "privacy", "stop"}
MAY = {"baseline", "direction", "freshness"}
# What an objective says once it is measured. Worse than wanted is an answer too.
KNOWN = ("objective_measured", "objective_holding", "objective_drift", "guardrail_breach")


def named(p, option):
    return safe(f"{p['id']}-{option}")


def check(p, option, text):
    """Refuse a measure that could not become an objective. Without today's value it can still be proposed."""
    from economy_learn import o_valid

    measure = option["measure"]
    require(isinstance(measure, dict) and NEEDS <= set(measure) <= NEEDS | MAY, "invalid_measure",
            "measure takes " + ", ".join(sorted(NEEDS)) + " and may have " + ", ".join(sorted(MAY)) + ".")
    for field in ("source", "privacy", "stop"):
        text(measure[field], 300, "invalid_measure", field)
    guards = measure["guardrails"]
    require(isinstance(guards, dict) and 0 < len(guards) <= 5, "counterweight_missing",
            "guardrails names what must not get worse meanwhile, with the most cases that are still fine.")
    for name in (measure["metric"], measure["denominator"], measure["cohort"], *guards):
        safe(name)
    require(o_valid({"baseline": 0, **measure}) and measure["min_sample"] > 0
            and not {measure["metric"], measure["denominator"]} & set(guards), "invalid_measure",
            "baseline, window and freshness are numbers from 0, min_sample counts people or cases, and metric, denominator and "
            "guardrails are different events.")
    named(p, option["id"])


def listed(c, p, names):
    """The objectives of this project that an answer says measure it."""
    require(isinstance(names, list) and len(names) <= 20 and all(isinstance(n, str) for n in names)
            and len(set(names)) == len(names), "invalid_objectives")
    for name in names:
        require(c.get("objective", name, {}).get("project") == p["id"], "unknown_objective", name)
    return names


def accept(c, p, offer):
    """The owner picked it. Now it is an objective like any other, and mission.status says what it still needs."""
    from economy_learn import objective

    name = named(p, offer["id"])
    require(not c.get("objective", name), "objective_exists", f"Change {name} with objective.set.")
    return objective(c, "objective.set", dict(offer["measure"], id=name, project=p["id"]))["id"]


def rows(c, p, record):
    """What the objectives behind this answer say now."""
    names = {*record.get("objectives", ()), *record.get("picked", ())}
    found = [o for o in map(lambda name: c.get("objective", name), sorted(names)) if o and o["project"] == p["id"]]
    return _rows(c, p, found)


def _rows(c, p, found):
    if not found:
        return []
    import readiness_outcomes

    observe, result = readiness_outcomes.measurements(c), []
    for o in found:
        row = readiness_outcomes.assess(c, p, dict(kind="objective", id=o["id"]), observe)[0]
        result.append(dict(kind="factory", id=o["id"], status="holds", grade="verified" if row["reason"] in KNOWN else "declared",
                           scope="An objective of this project. mission.status says what it needs", reason=row["reason"]))
    return result


def settle(state, measured):
    """An objective with enough data answers the question. One without says at least what is going to be measured."""
    known = [row for row in measured if row["reason"] in KNOWN]
    if known:
        return "covered", known[0]["reason"]
    return ("covered", "recorded") if state == "covered" else ("partial", measured[0]["reason"])


def shown(c, p):
    """For the agent that examines the project. Where the numbers come from and whom they are about is the owner's."""
    found = [o for o in c.all("objective") if o["project"] == p["id"]]
    return [dict(id=o["id"], metric=o["metric"], out_of=o["denominator"], must_not_get_worse=sorted(o["guardrails"]),
                 reason=row["reason"]) for o, row in zip(found, _rows(c, p, found))]


def asked(c, p):
    """Whether anyone has answered it. Until then there is nothing to read the whole report for."""
    return any(r["project"] == p["id"] and QUESTION in (r["question"], r.get("replaces")) for r in c.all("guardrail_answer"))


def mission(view):
    """What mission.status says while the project has no objective, so that both reports say the same."""
    from readiness import row

    found = next((q for q in view[0]["running"]["questions"] if QUESTION in (q["id"], q.get("replaces"))), None)
    if not found:
        return None
    if found["state"] in ("covered", "not_needed"):
        return row("ready", "outcome_" + found["state"], "none", "", question=found["id"])
    if found["next"] in ("choose", "ask"):
        return row("unknown", "outcome_proposed" if found["next"] == "choose" else "outcome_question", "human",
                   f"Say what matters most. quality.guardrails shows the {'proposals' if found['next'] == 'choose' else 'question'} "
                   f"under {found['id']}.", question=found["id"])
    return None
