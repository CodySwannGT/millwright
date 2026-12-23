"""Local, evidence-linked interventions. Observation never grants execution authority."""

import json
import random
import sqlite3
from collections import defaultdict
from pathlib import Path

import economy
import economy_learn
import economy_trials as trials
from core import Error, canonical, digest, now, require, safe
from operations import IMPROVEMENT as OPS

# Components can overlap. Compare like units within one component; never add
# these aggregates or equate occupancy, queue latency and paid compute.
SIGNALS = (
    "queue.initial_seconds",
    "queue.block_seconds",
    "attempt.slot_seconds",
    "attempt.retry",
    "verification.seconds",
    "verification.passed",
    "worker.launch_seconds",
    "check.seconds",
    "quality.review_seconds",
    "quality.false_positives",
    "cost.cash_usd",
    "cost.equivalent_usd",
    "ci.queue_seconds",
    "ci.job_seconds",
    "ci.span_seconds",
    "ci.retry",
    "review.wait_seconds",
    "review.author_seconds",
    "worker.blocked_seconds",
    "worker.resume_seconds",
    "ticket.created",
    "worker.checkout_seconds",
    "billing.unassigned_usd",
    "intervention.rescue",
    "intervention.missed",
    "service.failed",
    "service.rework",
    "quality.uncovered",
    "delivery.verified",
    "release.verified",
    "release.recovered",
    "release.human_assisted",
    "outcome.accepted",
    "incident.opened",
    "delivery.escape",
    "control.detected",
    "intervention.answer",
)


FAIL_ON_ZERO = {"release.verified", "control.detected", "verification.passed", "outcome.accepted"}
FAIL_ON_POSITIVE = {
    "release.recovered",
    "release.human_assisted",
    "intervention.missed",
    "intervention.rescue",
    "delivery.escape",
    "incident.opened",
    "service.failed",
    "service.rework",
    "quality.uncovered",
}


def _brief(c, p):
    state, reason = p["state"], p.get("reason")
    if state == "prepared":
        s = c.get("suite", p["id"], {})
        if s.get("state") == "running":
            state = "interrupted" if s["expires"] <= now() else "running"
        elif s.get("rev") != p["suite_revision"] or s.get("state") != "prepared":
            state = "superseded"
        elif p["grant"]["until"] <= now():
            state = "expired"
    if state == "pilot":
        choice = c.get("choice", p["route"], {})
        if choice.get("evaluation") != p["evaluation"]:
            state = "superseded"
        elif choice.get("profile") and choice["until"] <= now():
            state = "expired"
        else:
            state, reason = choice["stage"], choice.get("reason")
    return dict(
        id=p["id"],
        rev=p["rev"],
        updated=p["updated"],
        state=state,
        reason=reason,
        metric=p["metric"],
        ref=p["ref"],
        score=p["score"],
        minimum=p["minimum"],
        baseline=p["baseline"],
        candidate=p["candidate"],
        pilot_permitted=p["grant"]["pilot"],
        max_seconds=p["ceiling"],
        protected_verdict=p.get("verdict"),
        completed=len(p["batches"]),
        cases=p["count"],
        seconds=p["seconds"],
        remaining_cases=p["count"] - len(p["batches"]) if state == "prepared" else 0,
        automatic=p["grant"]["automatic"],
        until=p["grant"]["until"],
        result=p.get("summary"),
        evaluation=p.get("evaluation"),
        next="improvement.run"
        if state == "prepared"
        else "cost.routes"
        if state in ("pilot", "observing", "adopted")
        else None,
    )


def _next(c, a):
    import metrics
    import feedback
    import prospective
    import outcome_evidence

    project = safe(a["project"])
    c.need("project", project)
    since = a.get("since", 0)
    require(set(a) <= {"project", "since"} and type(since) is int and 0 <= since <= now(), "invalid_range")
    system = c.need("system", "instance")
    groups, truncated, complete = metrics.recent_by_metric(c, project, SIGNALS, since)
    catalog = metrics.catalog()
    # Correlation only. Repeating a check on an identical tree may be required,
    # even on the same ticket. Keep pointers for independent diagnosis.
    repeated = defaultdict(list)
    for x in groups.get("verification.seconds", []):
        tags = x["tags"]
        if tags.get("ticket") and tags.get("tree") and x["amount"] is not None:
            repeated[tags["ticket"], tags["tree"]].append(x)
    recurring = sorted(
        (
            dict(observed=len(rs), seconds=sum(r["amount"] for r in rs), refs=[rs[0]["ref"], rs[-1]["ref"]])
            for rs in repeated.values()
            if len(rs) > 1
        ),
        key=lambda r: -r["seconds"],
    )[:4]
    signals = []
    for name, group in groups.items():
        known = [x for x in group if x["amount"] is not None]
        invert = name in FAIL_ON_ZERO
        worst = (min if invert else max)(known, key=lambda r: r["amount"], default=None)
        signals.append(
            dict(
                metric=name,
                unit=catalog[name][0],
                bounded_sample=name in truncated,
                observed=len(known),
                missing=len(group) - len(known),
                sum=sum(x["amount"] for x in known) if known else None,
                latest=max(x["at"] for x in group),
                extreme=worst["amount"] if worst else None,
                ref=(worst or group[0])["ref"],
            )
        )

    def priority(signal):
        # Totals in seconds, dollars and counts are incomparable.
        name, value = signal["metric"], signal["extreme"]
        adverse = value is not None and (
            (value > 0 and name in FAIL_ON_POSITIVE) or (value == 0 and name in FAIL_ON_ZERO)
        )
        return not adverse, -signal["latest"], name

    signals.sort(key=priority)
    history = [
        _brief(c, json.loads(row[0]))
        for row in c.db.execute(
            """SELECT data FROM records WHERE kind='improvement' AND json_extract(data,'$.project')=?
           ORDER BY (json_extract(data,'$.state')='prepared') DESC, rowid DESC LIMIT 8""",
            (project,),
        )
    ]
    objectives = [
        dict(
            id=o["id"],
            revision=o["rev"],
            direction=o.get("direction", "maximize"),
            target=o.get("target"),
            metric=o["metric"],
            min_sample=o["min_sample"],
        )
        for o in c.all("objective")
        if o["project"] == project
    ][:8]
    policy = economy._policy(c, project)
    ceilings = policy["ceilings"]
    remaining = {}
    for k in ("cash", "seconds", "experiments"):
        used = c.db.execute(
            """SELECT coalesce(sum(json_extract(data,?)),0),
            coalesce(sum(CASE WHEN json_extract(data,'$.project')=? THEN json_extract(data,?) END),0)
            FROM records WHERE kind='reservation'""",
            ("$.debit." + k, project, "$.debit." + k),
        ).fetchone()
        remaining[k] = max(0, min(cap[k] - spent for cap, spent in zip(ceilings, used)))
    effort = prospective.report(c, project)
    return dict(
        project=project,
        since=since,
        as_of=now(),
        signals=signals,
        bounded_sample=bool(truncated),
        projection_complete=complete,
        repeated_tree_checks=recurring,
        objectives=objectives,
        prospective={k: effort[k] for k in ("started", "measured", "scored", "states")},
        recent_implementation=feedback.coverage(c, project, 20),
        independent=outcome_evidence.summary(c, project, since),
        interventions=history,
        paused=system["paused"],
        autonomous=system["autonomous"],
        unreserved=remaining,
        grants_execution=False,
        next=(
            "improvement.run"
            if any(p["state"] == "prepared" for p in history)
            else "metrics.explain"
            if signals
            else "metrics.status"
        ),
        limits="Observed totals overlap. Inspect comparable cases before attributing cause or savings.",
    )


def _fingerprint():
    return digest([trials.fingerprint(), digest(Path(__file__).read_bytes())])


def _source(c, a):
    import metric_store
    import metrics

    if metrics.feed_gaps(c, a["project"], a["metric"]):
        return None
    with metric_store.opened(c, metrics.definition()) as (db, progress):
        require(progress["complete"], "metrics_incomplete")
        row = db.execute(
            """SELECT hash FROM facts WHERE origin='' AND project=? AND ref=?
            AND metric=? AND amount IS NOT NULL AND at>=?""",
            (a["project"], safe(a["ref"]), safe(a["metric"]), progress["detail_since"]),
        ).fetchone()
        return row[0] if row else None


def _plan(c, a):
    require(
        set(a)
        <= {
            "project",
            "ticket",
            "metric",
            "ref",
            "hypothesis",
            "baseline",
            "candidate",
            "score",
            "cases",
            "grant",
            "repeats",
            "minimum",
            "approve",
        },
        "protected_evaluation",
    )
    ticket = c.need("ticket", safe(a["ticket"]))
    project = c.need("project", safe(a["project"]))
    require(ticket["project"] == project["id"], "scope")
    g = a["grant"]
    require(
        isinstance(g, dict)
        and set(g) == {"automatic", "pilot", "until", "seconds"}
        and all(type(g[k]) is bool for k in ("automatic", "pilot"))
        and type(g["until"]) is int
        and g["until"] > now()
        and type(g["seconds"]) is int
        and g["seconds"] > 0,
        "invalid_grant",
    )
    require(a["score"] in ("elapsed", "distance", "discovery", *trials.DIAGNOSTICS) and a["baseline"] != a["candidate"], "invalid_trial")
    require(
        isinstance(a["hypothesis"], str) and a["hypothesis"].strip() and len(a["hypothesis"].encode()) <= 512,
        "invalid_hypothesis",
    )
    cases, repeats, minimum = a["cases"], a.get("repeats", 2), a.get("minimum", 0.05)
    require(
        isinstance(cases, list)
        and 4 <= len(cases) <= 10
        and type(repeats) is int
        and 2 <= repeats <= 4
        and type(minimum) in (float, int)
        and 0.05 <= minimum <= 1,
        "trial_bounds",
    )
    diagnostic = a["score"] in trials.DIAGNOSTICS
    require(not diagnostic or not g["pilot"], "diagnostic_only")
    controls = {}
    for case in cases:
        require(
            isinstance(case, dict)
            and set(case) <= {"input", "expected", "max_extra_seconds"}
            and "input" in case
            and (a["score"] == "distance" or "expected" in case),
            "invalid_case",
        )
        if diagnostic:
            trials.validate_diagnostic(case, a["score"])
        if a["score"] == "discovery":
            trials.validate_discovery(case)
        if "max_extra_seconds" in case:
            limit = case["max_extra_seconds"]
            require(
                a["score"] == "elapsed" and type(limit) in (int, float) and 0 <= limit <= 5,
                "invalid_guardrail",
            )
            controls[digest(case["input"])] = limit
    require(len(cases) - len(controls) >= 4, "trial_bounds")
    require(len({digest(case["input"]) for case in cases}) == len(cases), "duplicate_case")
    ceiling = (12 * repeats + 10) * len(cases)
    require(ceiling <= g["seconds"], "trial_budget")
    metric = safe(a["metric"])
    fact = _source(c, a)
    require(fact, "observation_required")
    methods = [trials.profile(c, safe(a[k])) for k in ("baseline", "candidate")]
    pins = {p["id"]: p["rev"] for p in methods}
    comparable = economy._class(ticket)
    route = digest([comparable, ticket["role"]])
    # Changing the hypothesis text, order, time limit or grant does not buy another run.
    if a["score"] == "discovery":
        # The order of findings or their detecting probes is immaterial.
        cases = [dict(case, expected=sorted(sorted(hits) for hits in case["expected"])) for case in cases]
    cases = sorted(cases, key=digest)
    ident = digest(
        [
            project["id"],
            project["rev"],
            comparable,
            fact,
            a["score"],
            [[p["id"], p["rev"]] for p in methods],
            cases,
            _fingerprint(),
        ]
    )
    old = c.get("improvement", ident)
    if old:
        return dict(_brief(c, old), duplicate=True)
    plan = dict(
        project=project["id"],
        policy=project["rev"],
        ticket=ticket["id"],
        ticket_revision=ticket["rev"],
        route=route,
        metric=metric,
        ref=a["ref"],
        observation=fact,
        hypothesis=a["hypothesis"],
        minimum=minimum,
        evaluator=_fingerprint(),
        controls=controls,
        profiles=pins,
        score=a["score"],
        baseline=a["baseline"],
        candidate=a["candidate"],
        count=len(cases),
        repeats=repeats,
        ceiling=ceiling,
        cash=0,
        grant=g,
    )
    approval = digest([c.instance, ident, plan])
    if "approve" not in a:
        return dict(
            preview=True,
            digest=approval,
            id=ident,
            grant=g,
            cash=0,
            max_seconds=ceiling,
            comparisons=len(cases) * repeats,
            minimum=minimum,
            control_cases=len(controls),
        )
    require(a["approve"] == approval, "plan_changed")
    suite = trials.register(
        c,
        dict(
            id=ident,
            kind="route",
            ticket=ticket["id"],
            cases=cases,
            metric=a["score"],
            baseline=a["baseline"],
            candidate=a["candidate"],
            until=g["until"],
            repeats=repeats,
            runs=len(cases),
        ),
        diagnostic=diagnostic,
    )
    # Prepared suites are deliberately invisible to ordinary learning.scan and learning.run.
    suite = c.put("suite", ident, dict(suite, state="prepared"), suite["rev"])
    plan = c.put(
        "improvement",
        ident,
        dict(
            plan, state="prepared", suite_revision=suite["rev"], book=suite["casebook"], batches=[], seconds=0
        ),
        0,
    )
    return _brief(c, plan)


def _judge(c, p, suite):
    """Only controller-scored outputs enter the decision. Repetitions share one case."""
    rows = []
    for eid in p["batches"]:
        ev = c.need("evaluation", eid)
        require(
            ev["suite"] == p["id"]
            and ev["evaluator"] == trials.fingerprint()
            and ev["profiles"] == p["profiles"]
            and ev["pairs"] == p["repeats"],
            "stale_evaluation",
        )
        rows.extend(json.loads(c.read(ev["evidence"][0])))
    controls = p["controls"]
    measured = [r for r in rows if r["case"] not in controls]
    result = economy_learn.paired(c, measured, p["minimum"])
    p["summary"] = {
        k: result[k] for k in ("relative_gain", "approx_margin", "independent_cases", "cost_per_acceptance")
    }
    p.update(state=result["verdict"], verdict=result["verdict"], reason=result.get("reason"))
    if p["state"] == "accepted" and p["grant"]["pilot"]:
        # Pilot authority is local, limited to the registered class and revocable.
        # Never replace a choice made by another intervention.
        active = c.get("choice", p["route"], {})
        if active.get("profile") and active["until"] > now():
            p.update(reason="preexisting_choice")
            return
        eid = digest(p["batches"])
        suite = c.put("suite", suite["id"], dict(suite, batch=eid), suite["rev"])
        c.put(
            "evaluation",
            eid,
            dict(
                project=p["project"],
                target=p["ticket"],
                ticket=ev["ticket"],
                suite=p["id"],
                revision=suite["rev"],
                profiles=p["profiles"],
                evaluator=suite["evaluator"],
                casebook=p["book"],
                metric=suite["metric"],
                result=result,
                evidence=result["evidence"],
                pairs=len(measured),
                components=p["batches"],
                seconds=0,
                cash=0,
            ),
            0,
        )
        trials.award(c, suite, measured)
        p.update(state="pilot", evaluation=eid)


def _stop(c, p, reason):
    s = c.get("suite", p["id"])
    if s and s["rev"] == p["suite_revision"]:
        c.put("suite", p["id"], dict(s, state="finished", remaining=0), s["rev"])
    return _brief(c, c.put("improvement", p["id"], dict(p, state="unavailable", reason=reason), p["rev"]))


def reconcile(c, p):
    """A slice commits one running revision before releasing the writer lock."""
    s = c.get("suite", p["id"])
    if not s or p["state"] != "prepared":
        return p
    # A previous learning scan may already have written the interruption.
    delta = s["rev"] - p["suite_revision"]
    if (s["state"], delta) not in (("running", 1), ("interrupted", 2)):
        return p
    s = trials.reconcile_lease(c, s)
    if s["state"] != "interrupted":
        return p
    return c.put("improvement", p["id"], dict(p, state="unavailable", reason="unconfirmed_attempt"), p["rev"])


def _slice(c, p, automatic=False):
    import work

    require(p["state"] == "prepared", "closed")
    current = reconcile(c, p)
    if current["rev"] != p["rev"]:
        return _brief(c, current)
    s = c.need("suite", p["id"])
    require(s["state"] != "running" or s["expires"] <= now(), "busy")
    if s["rev"] != p["suite_revision"] or s["state"] != "prepared":
        return _stop(c, p, "stale_suite")
    if p["grant"]["until"] <= now() + 5:
        return _stop(c, p, "expired")
    system = c.need("system", "instance")
    require(not system["paused"], "paused")
    target = c.need("ticket", p["ticket"])
    if (
        p["policy"] != c.need("project", p["project"])["rev"]
        or p["ticket_revision"] != target["rev"]
        or p["evaluator"] != _fingerprint()
    ):
        return _stop(c, p, "environment_changed")
    if _source(c, p) != p["observation"]:
        return _stop(c, p, "observation_changed")

    def ready_work():
        rows = c.db.execute(
            """SELECT data FROM records WHERE kind='ticket' AND
             json_extract(data,'$.state') IN (SELECT value FROM json_each(?))
             AND json_extract(data,'$.authorized')=1""",
            (canonical(work.CLAIMABLE),),
        )
        return any(not work.blockers(c, json.loads(row[0])) for row in rows)

    def before_launch():
        # Each program releases the controller lock. Never carry old authority
        # into the next invocation, including the other arm of a pair.
        current = c.need("system", "instance")
        require(
            current["rev"] == system["rev"] and (not automatic or current["autonomous"]), "automation_changed"
        )
        require(c.need("project", p["project"])["rev"] == p["policy"], "environment_changed")
        require(not ready_work(), "competing_work")

    if ready_work():
        raise Error("competing_work")
    # Every slice runs a complete paired case, settles its actual reservation,
    # and releases the slot. A replacement session starts from the next case.
    cases = json.loads(c.read(p["book"]))
    random.Random(p["id"]).shuffle(cases)
    case = cases[len(p["batches"])]
    selected = c.blob(canonical([case]).encode())
    ev = trials.run(
        c, dict(s, casebook=selected, state="ready"), judge_only=True, before_launch=before_launch
    )
    current = reconcile(c, c.need("improvement", p["id"]))
    if current["rev"] != p["rev"]:
        return _brief(c, current)
    s = c.need("suite", p["id"])
    require(s.get("batch") == ev["id"], "stale_evaluation")
    p["batches"].append(ev["id"])
    p["seconds"] += ev["seconds"]
    if ev["result"]["verdict"] == "unavailable":
        p.update(state="unavailable", reason=ev["result"].get("reason", "missing_evidence"))
    elif ev["result"]["verdict"] == "regression":
        p.update(state="regression", verdict="regression", reason="protected_case")
    elif "max_extra_seconds" in case and any(
        row["new"]["seconds"] - row["old"]["seconds"] > case["max_extra_seconds"]
        for row in json.loads(c.read(ev["evidence"][0]))
    ):
        p.update(state="regression", verdict="regression", reason="control_failed")
    elif (
        p["grant"]["until"] <= now()
        or p["evaluator"] != _fingerprint()
        or c.need("system", "instance")["rev"] != system["rev"]
    ):
        p.update(state="unavailable", reason="environment_changed")
    else:
        # A failing read after an execution cannot erase its actual cost.
        try:
            if _source(c, p) != p["observation"]:
                p.update(state="unavailable", reason="observation_changed")
        except (Error, OSError, ValueError, sqlite3.Error):
            p.update(state="unavailable", reason="missing_evidence")
    complete = len(p["batches"]) == len(cases)
    state = "finished" if complete or p["state"] != "prepared" else "prepared"
    s = c.put("suite", p["id"], dict(s, state=state, casebook=p["book"]), s["rev"])
    p.update(suite_revision=s["rev"])
    if complete and p["state"] == "prepared":
        _judge(c, p, s)
    return _brief(c, c.put("improvement", p["id"], p, p["rev"]))


def _withdraw(c, p):
    if p["state"] == "pilot":
        choice = c.need("choice", p["route"])
        require(choice.get("evaluation") == p["evaluation"], "superseded")
        if choice.get("profile"):
            c.put(
                "choice",
                p["route"],
                dict(choice, profile=None, stage="reverted", reason="withdrawn"),
                choice["rev"],
            )
    else:
        require(p["state"] == "prepared", "closed")
        suite = c.need("suite", p["id"])
        require(suite["state"] != "running" or suite["expires"] <= now(), "busy")
        if suite["rev"] == p["suite_revision"]:
            c.put("suite", p["id"], dict(suite, state="finished", remaining=0), suite["rev"])
    return _brief(c, c.put("improvement", p["id"], dict(p, state="withdrawn"), p["rev"]))


def due(c):
    """At most one bounded evaluation slice per minute, only on an idle autonomous tick."""
    system = c.need("system", "instance")
    if (
        not system["autonomous"]
        or system["paused"]
        or c.get("improvement_clock", "idle", {}).get("due", 0) > now()
    ):
        return
    row = c.db.execute("""SELECT data FROM records WHERE kind='improvement'
        AND json_extract(data,'$.state')='prepared' AND json_extract(data,'$.grant.automatic')=1
        ORDER BY rowid LIMIT 1""").fetchone()
    if not row:
        return
    p = json.loads(row[0])
    # Trials commit their launch before releasing the controller lock. Preserve
    # earlier scheduler work if a precondition fails before the first launch.
    c.commit()
    try:
        c.put("improvement_clock", "idle", dict(due=now() + 60))
        return _slice(c, p, automatic=True)
    except (Error, OSError, ValueError, sqlite3.Error) as exc:
        c.db.rollback()
        c.lock()
        reason = getattr(exc, "code", "instrument_unavailable")
        c.put("improvement_clock", "idle", dict(due=now() + 60))
        current = c.need("improvement", p["id"])
        if current["rev"] == p["rev"] and reason not in ("competing_work", "busy", "paused"):
            _stop(c, current, reason)


def handle(c, op, a):
    if op == "improvement.next":
        return _next(c, a)
    require(c.role == "owner", "denied")
    if op == "improvement.plan":
        return _plan(c, a)
    require(set(a) == {"id", "expected"} and type(a["expected"]) is int, "protected_evaluation")
    p = c.need("improvement", safe(a["id"]))
    require(p["rev"] == a["expected"], "stale_revision")
    return _slice(c, p) if op == "improvement.run" else _withdraw(c, p)
