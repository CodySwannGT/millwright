"""Rolling evidence for standing objectives. No network or model work on the observation path."""

import json
from core import digest, now, require, safe

STATISTICS = {"rate", "p50", "p95", "p99", "mean", "min", "max", "sum"}
WATCH = "guardrail_watch"


def numeric(o):
    return o.get("standing", {}).get("statistic", "rate") != "rate"


def validate(c, o):
    spec = o["standing"]
    require(isinstance(spec, dict) and set(spec) <= {"seconds", "statistic", "protect", "advisor"}
            and type(spec.get("seconds")) is int and 0 < spec["seconds"] < 2**53
            and isinstance(spec.get("statistic", "rate"), str) and spec.get("statistic", "rate") in STATISTICS
            and "target" in o and o.get("freshness", 86400) > 0 and o["window"] < 2**53
            and o["guardrails"] and o["stop"] and o["privacy"] and o["denominator"] != o["metric"]
            and not set(o["guardrails"]).intersection(
                {"eligible", "exposure", "refund", "click", o["metric"], o["denominator"]})
            and o["denominator"] not in {"eligible", "exposure", "refund", "click"}
            and (not numeric(o) or o["window"] == 0 and not o.get("weighted")), "invalid_standing_objective")
    protected = spec.get("protect", [])
    require(isinstance(protected, list) and all(isinstance(x, str) for x in protected)
            and len(protected) == len(set(protected)), "invalid_protection")
    seen = set()
    pending = list(protected)
    while pending:
        key = safe(pending.pop())
        require(key != o["id"], "objective_cycle")
        if key in seen:
            continue
        seen.add(key)
        other = c.get("objective", key, {})
        require(other.get("project") == o["project"] and other.get("standing"), "invalid_protection")
        pending.extend(other["standing"].get("protect", []))
    if "advisor" in spec:
        a = spec["advisor"]
        require(isinstance(a, dict) and set(a) == {"profile", "revision", "until", "limit", "seconds"}
                and all(type(a[k]) is int and a[k] > 0 for k in ("revision", "limit", "seconds", "until"))
                and a["until"] > now() and advisor_available(c, o), "invalid_advisor")


def index(c):
    # Partial expression indexes also work on existing v1 controllers. No ledger rewrite.
    c.db.execute("""CREATE INDEX IF NOT EXISTS measurement_time ON records(
        json_extract(data,'$.objective'), json_extract(data,'$.revision'), json_extract(data,'$.at'))
        WHERE kind='measurement'""")
    c.db.execute("""CREATE INDEX IF NOT EXISTS measurement_subject ON records(
        json_extract(data,'$.objective'), json_extract(data,'$.revision'),
        json_extract(data,'$.release'), json_extract(data,'$.subject')) WHERE kind='measurement'""")


def check_event(c, o, row, trial, subject):
    if not numeric(o):
        return
    require(row["kind"] in {o["metric"], *o["guardrails"]} and row["cohort"] == o["cohort"]
            and (row["kind"] != o["metric"] or "amount" in row), "measurement_schema")
    # One value per release and sample identity. Replays with the original ID were checked by the caller.
    if row["kind"] == o["metric"]:
        duplicate = c.db.execute("""SELECT 1 FROM records WHERE kind='measurement'
            AND json_extract(data,'$.objective')=? AND json_extract(data,'$.revision')=?
            AND json_extract(data,'$.release')=? AND json_extract(data,'$.subject')=?
            AND json_extract(data,'$.experiment') IS ? AND json_extract(data,'$.kind')=? LIMIT 1""",
            (o["id"], o["rev"], row["release"], subject, trial, row["kind"])).fetchone()
        require(not duplicate, "measurement_conflict")


def rows(c, o, since=None):
    # Use the time index for recent sample IDs. Join back to the same subject's earlier
    # eligibility and first exposure, even if they predate the recent interval.
    sql = """SELECT data FROM records WHERE kind='measurement'
        AND json_extract(data,'$.objective')=? AND json_extract(data,'$.revision')=?"""
    args = (o["id"], o["rev"])
    if since is not None:
        if numeric(o):
            sql += " AND json_extract(data,'$.at')>?"
            args += (since,)
        else:
            sql = """WITH recent AS (
                SELECT DISTINCT json_extract(data,'$.release') AS rel, json_extract(data,'$.subject') AS person
                FROM records WHERE kind='measurement' AND json_extract(data,'$.objective')=?
                AND json_extract(data,'$.revision')=? AND json_extract(data,'$.at')>?)
                SELECT data FROM recent CROSS JOIN records WHERE kind='measurement'
                AND json_extract(data,'$.objective')=? AND json_extract(data,'$.revision')=?
                AND json_extract(data,'$.release')=recent.rel AND json_extract(data,'$.subject')=recent.person"""
            args = (*args, since, *args)
    return (json.loads(row[0]) for row in c.db.execute(sql, args))


def rate_window(o, events, start, end):
    anchors, eligibility = {}, {}
    guards = {key: set() for key in o["guardrails"]}
    for row in events:
        key = row["release"], row["subject"]
        kind = row["kind"]
        if kind in ("exposure", "eligible"):
            times = anchors if kind == "exposure" else eligibility
            times[key] = min(times.get(key, row["at"]), row["at"])
        if kind in guards and row["at"] > start:
            # Safety observations take effect immediately, including during maturation.
            guards[kind].add(key)
    times = {**eligibility, **anchors}
    cohort = {key for key, at in times.items() if start < at <= end}
    pending = [stamp + o["window"] for stamp in times.values() if stamp > end]
    return ([r for r in events if (r["release"], r["subject"]) in cohort],
            {k: len(v) for k, v in guards.items()}, min(pending, default=None))


def annotate(o, result, start, end):
    condition = "unknown"
    if result["state"] == "guardrail":
        condition = "guardrail"
    elif result["state"] == "measured":
        met = (result["estimate"] >= o["target"] if result["direction"] == "maximize"
               else result["estimate"] <= o["target"])
        condition = "holding" if met else "drift"
    return dict(result, standing=dict(condition=condition, target=o["target"], start_exclusive=start,
                                     end_inclusive=end, statistic=o["standing"].get("statistic", "rate")))


def blocked(c, o, observe):
    """Higher-priority outcomes must be holding before a dependent experiment can proceed."""
    pending = list(o.get("standing", {}).get("protect", []))
    seen = set()
    missing = None
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        other = c.get("objective", key, {})
        if other.get("project") != o["project"] or not other.get("standing"):
            missing = "unavailable"
            continue
        status = observe(other)["standing"]["condition"]
        if status in ("drift", "guardrail"):
            return status
        if status != "holding":
            missing = status
        pending.extend(other["standing"].get("protect", []))
    return missing


def experiment_blocker(c, o, current=None):
    if not o.get("standing"):
        return None
    from economy_learn import outcome
    current = current or outcome(c, o)
    if current["standing"]["condition"] == "unknown":
        return "observation_required"
    if current["state"] == "guardrail":
        return "guardrail"
    if current["standing"]["condition"] == "holding":
        return "objective_met"
    if blocked(c, o, lambda other: outcome(c, other)):
        return "protected_objective"


def watch(c, project):
    """A standing objective keeps monitoring active even without a hand-written mission."""
    declared = any(m["project"] == project and m["active"] for m in c.all("mission"))
    monitored = any(o["project"] == project and o.get("standing") for o in c.all("objective"))
    if not (declared or monitored):
        if c.get("mission_watch", project):
            c.delete("mission_watch", project)
    elif not c.get("mission_watch", project):
        c.put("mission_watch", project, dict(due=now()))


def advisor_available(c, o):
    return granted(c, o["project"], o["standing"]["advisor"])


def granted(c, project, a):
    """An owner approved this exact profile for advice on this project, without a metered cost, until a set time."""
    p = c.get("profile", safe(a["profile"]), {})
    allowed = c.need("project", project)["policy"].get("profiles")
    return bool(p.get("rev") == a["revision"] and p.get("authorized") and p.get("enabled")
                and not p.get("metered") and p.get("provider") != "offline" and "foreman" in p.get("roles", [])
                and (not p.get("projects") or project in p["projects"]) and (not allowed or a["profile"] in allowed)
                and min(p.get("expires", 0), a["until"]) > now())


def examines(t):
    """Whether this advisory work only reads the project and reports: guardrail_look, ticket_prepare or second_look."""
    return isinstance(t.get("consultation"), dict)


def prepares(t):
    """Whether this advisory work gets one ticket ready. See ticket_prepare."""
    return examines(t) and "prepares" in t["consultation"] and "judges" not in t["consultation"]


def judges(t):
    """Whether this advisory work looks at one finished change. See second_look."""
    return examines(t) and "judges" in t["consultation"]


def looks(t):
    return examines(t) and not prepares(t) and not judges(t)


def look_approved(c, t):
    """The approval an examination started under must still stand, unchanged."""
    w, s, given = c.get(WATCH, t["project"]), c.need("system", "instance"), t["consultation"]
    return bool(w and not w.get("stopped") and s["autonomous"] and not s["paused"]
                and all(w.get(k) == given[k] for k in given)
                and t["profile"] == w["profile"] and not t.get("profiles")
                and t["budget"] == dict(cash=0, seconds=w["seconds"]) and granted(c, t["project"], w))


def look_overtaken(c, t):
    """Somebody began or reported a look after this one was queued. A version without this feature cannot cancel it."""
    latest = c.get("guardrail_look", t["project"], {})
    return t["consultation"].get("after") != latest.get("rev", 0) and (not t.get("look") or t["look"] != latest.get("look"))


def queue_advice(c, gap, check):
    """A separate, bounded owner grant may queue one advisory attempt per incident."""
    import work
    s = c.need("system", "instance")
    if (not s["autonomous"] or s["paused"] or check["kind"] != "objective"
            or check["reason"] not in ("objective_drift", "guardrail_breach")):
        return None
    o = c.need("objective", check["id"])
    a = o.get("standing", {}).get("advisor")
    if not a or not advisor_available(c, o):
        return None
    ticket = c.need("ticket", gap["ticket"])
    if ticket["rev"] != 1 or ticket["state"] != "submitted":
        return None
    key = digest([o["id"], o["rev"]])
    used = c.get("advisor_usage", key, {}).get("count", 0)
    if used >= a["limit"]:
        return None
    m = check["evidence"]["measurement"]
    binding = dict(id=o["id"], revision=o["rev"], gap=gap["id"], issue=ticket["id"])
    observation = {k: m[k] for k in ("estimate", "denominator", "direction", "breaches", "period", "standing")}
    task = work.queue_consultation(c, dict(project=o["project"], tickets=[ticket["id"]], profile=a["profile"],
        consult="Assess this standing outcome. Identify uncertainty and suggest the smallest useful investigation.",
        budget=dict(cash=0, seconds=a["seconds"])), monitor=binding, observation=observation)
    c.put("advisor_usage", key, dict(count=used+1))
    return task["id"]


def current_advice(c, task):
    from economy_learn import outcome
    link = task["monitor"]
    o = c.need("objective", link["id"])
    gap = c.get("mission_gap", link["gap"], {})
    s = c.need("system", "instance")
    if (not s["autonomous"] or s["paused"] or o["rev"] != link["revision"] or not advisor_available(c, o)
            or gap.get("ticket") != link["issue"] or not gap.get("active")
            or c.need("ticket", link["issue"])["rev"] != 1
            or task["profile"] != o["standing"]["advisor"]["profile"] or task.get("profiles")
            or task["budget"] != dict(cash=0, seconds=o["standing"]["advisor"]["seconds"])):
        return False
    return outcome(c, o)["standing"]["condition"] in ("drift", "guardrail")
