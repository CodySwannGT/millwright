"""Versioned denominators, scoped trials and reversible local interventions."""

import collections
import math
import re
import statistics

from core import Error, canonical, digest, now, require, safe, uid
from knowledge import curate
import economy_exchange
import standing
from operations import ECONOMY_LEARN as OPS


def outcome(c, o, experiment=None, *, history=False, as_of=None):
    # Trials keep their own release lifetime. Expiring a monitoring window must
    # never erase an attributed guardrail violation or a late refund.
    at = now() if as_of is None else as_of
    rolling = None if experiment or history else o.get("standing")
    end = at - o["window"]
    start = end - rolling["seconds"] if rolling else None

    # Attribute at the subject, treatment and release boundary. Keep prior
    # corrections useful even if they arrive after the attribution window.
    rows = [
        x for x in standing.rows(c, o, start)
        if x["cohort"] == o["cohort"]
        and x.get("experiment") == (experiment and experiment["id"])
        and (not experiment or (x["release"] == experiment["release"] and x["at"] >= experiment["started"]))
    ]
    if standing.numeric(o):
        import outcome_samples
        result = outcome_samples.summarize(o, rows, at)
        return standing.annotate(o, result, start, end) if rolling else result
    if rolling:
        safety = {r["hash"] for r in rows if r["kind"] in o["guardrails"] and r["at"] > start}
        rows, immediate, next_close = standing.rate_window(o, rows, start, end)

    def identity(x):
        return x["release"], x["subject"]

    eligible = {identity(r) for r in rows if r["kind"] == "eligible"}
    exposure = {}
    orphan = {identity(r) for r in rows if r["kind"] == "exposure"} - eligible
    for row in rows:
        key = identity(row)
        if row["kind"] == "exposure" and key in eligible:
            exposure[key] = min(row["at"], exposure.get(key, row["at"]))
    initial = [r for r in rows if identity(r) in exposure]
    observed = [r for r in initial if r["at"] >= exposure[identity(r)]]
    numerator = {
        identity(r) for r in observed if r["kind"] == o["metric"]
        and (not o["window"] or r["at"] <= exposure[identity(r)] + o["window"])
    } - {identity(r) for r in observed if r["kind"] == "refund"}
    capacity = [r for r in initial if r["kind"] == o["denominator"]]
    covered = {identity(r) for r in capacity}
    denom = sum(r["amount"] for r in capacity) if o.get("weighted") else len(covered)
    # Trial safety signals apply from the start, even when the matching exposure is missing.
    votes = rows if o.get("standing") else observed
    guard = immediate if rolling else {
        k: len({identity(r) for r in votes if r["kind"] == k}) for k in o["guardrails"]
    }
    danger = any(n > o["guardrails"][k] for k, n in guard.items())
    material = [x["at"] for x in observed if x["kind"] != "click"]
    healthy = bool(material) and at - max(material) <= o.get("freshness", 86400)
    if rolling:
        healthy = bool(exposure) and end - max(exposure.values()) <= o.get("freshness", 86400)
    adequate = (
        not orphan and len(exposure) >= o["min_sample"] and denom > 0 and healthy
        and set(exposure) == eligible == covered
        and all(stamp + o["window"] <= at for stamp in exposure.values())
    )
    result = dict(
        revision=o["rev"], source=o["source"], cohort=o["cohort"], events=len(rows),
        direction=o.get("direction", "maximize"), eligible=len(eligible), orphan_exposures=len(orphan),
        missing_exposure=len(eligible - exposure.keys()), missing_denominator=len(exposure.keys() - covered),
        period=[min(material), max(material)] if material else None,
        complete_after=max(exposure.values()) + o["window"] if exposure else None,
        population_digest=digest(sorted(r["hash"] for r in rows)),
        guards=guard, exposure=len(exposure), denominator=denom, numerator=len(numerator),
        estimate=len(numerator) / denom if denom else None, fresh=healthy,
        state="guardrail" if danger else ("measured" if adequate else "insufficient"),
    )
    if rolling:
        result["next_close"] = next_close
        if safety:
            result["population_digest"] = digest(sorted(safety.union(r["hash"] for r in rows)))
        return standing.annotate(o, result, start, end)
    return result


def objective_coverage(c, project):
    """Current objectives use indexed windows and exclude treatment cohorts."""
    at = now()
    results = [outcome(c, o, as_of=at) for o in c.all("objective") if o["project"] == project]
    measured = sum(r["state"] == "measured" for r in results)
    missing = sum(not r["events"] for r in results)
    return dict(defined=len(results), measured=measured, missing=missing,
                guardrail=sum(r["state"] == "guardrail" for r in results),
                stale=sum(bool(r["period"]) and not r["fresh"] for r in results),
                state="unknown" if missing == len(results) else
                      "ready" if measured == len(results) else "partial")


def gain(o, value, baseline):
    return value - baseline if o.get("direction", "maximize") == "maximize" else baseline - value


def o_valid(o):
    from economy import numeric
    if not (
        o.get("direction", "maximize") in ("maximize", "minimize")
        and all(numeric(o[k]) for k in ("baseline", "window", "min_sample"))
        and type(o["min_sample"]) is int and type(o["window"]) is int
        and numeric(o.get("freshness", 86400)) and numeric(o.get("target", 0))
        and isinstance(o["guardrails"], dict) and all(numeric(n) for n in o["guardrails"].values())
        and all(isinstance(o[k], str) and o[k].strip() for k in ("cohort", "metric", "source", "denominator"))
    ):
        return False
    if o["metric"] in ("eligible", "exposure", "refund", "click") or o["metric"] == o["denominator"]:
        return False
    g = o.get("grant")
    return not g or (
        type(g.get("trials")) is int and 0 < g["trials"] <= 256
        and type(g.get("plateau", 1)) is int and g.get("plateau", 1) > 0
        and type(g.get("until")) is int
        and all(type(g.get(k, False)) is bool for k in ("investigate", "change", "expose", "adopt", "proactive"))
        and (not g.get("expose") or "max_percent" in g and g.get("change"))
        and type(g.get("max_percent", 1)) is int
        and 0 < g.get("max_percent", 1) <= 100
        and g.get("minimum", 0.05) > 0
        and g.get("scope")
        and isinstance(g.get("parameters"), dict)
        and all(isinstance(bounds, list) and len(bounds) == 2
                and all(type(n) in (float, int) and math.isfinite(n) for n in bounds)
                and bounds[0] <= bounds[1] for bounds in g["parameters"].values())
    )


def objective(c, op, a):
    oid = safe(a["id"])
    if op == "objective.set":
        c.need("project", a["project"])
        require(
            set(
                (
                    "baseline",
                    "metric",
                    "cohort",
                    "denominator",
                    "source",
                    "window",
                    "min_sample",
                    "guardrails",
                    "privacy",
                    "stop",
                )
            )
            <= a.keys()
            and a["window"] >= 0
            and a["min_sample"] > 0,
            "incomplete_objective",
        )
        require(o_valid(a), "invalid_objective")
        prior = c.get("objective", oid)
        require(not prior or prior["project"] == a["project"], "wrong_project")
        if "standing" in a:
            standing.validate(c, a)
        standing.index(c)
        o = c.put("objective", oid, a, a.get("expected", 0))
        if o.get("standing") or (prior or {}).get("standing"):
            import readiness
            standing.watch(c, o["project"])
            readiness.reconcile(c, c.need("project", o["project"]), create=False, only={oid})
        c.put("definition", oid + "-" + str(o["rev"]), dict(o, revision=o["rev"]))
        return curate(c, "objective", o)
    o = c.need("objective", oid)
    trial = c.need("experiment", safe(a["experiment"])) if a.get("experiment") is not None else None
    if trial:
        require(trial["objective"] == oid and trial["revision"] == a.get("revision", o["rev"])
                and trial.get("release"), "wrong_experiment")
    if op == "objective.result":
        if "revision" in a and a["revision"] != o["rev"]:
            d = c.need("definition", oid + "-" + str(a["revision"]))
            o = dict(d, rev=d["revision"], id=oid)
        at = now()
        result = outcome(c, o, trial, as_of=at)
        if a.get("history") and o.get("standing") and not trial:
            result["history"] = outcome(c, o, history=True, as_of=at)
        seen = c.get("objective_reading", oid)
        if seen and seen["revision"] == o["rev"] and not trial:
            result["observation"] = {k: seen[k] for k in (
                "state", "reason", "at", "complete", "gaps", "newest_could_not_start") if k in seen}
        return result
    require(a["revision"] == o["rev"], "stale_objective")
    if a.get("observation") is not None:
        require(not trial, "measurement_schema")
        observed(c, o, a["observation"], a["events"])
    for row in a["events"]:
        require(
            set(row) <= {"id", "subject", "cohort", "kind", "at", "release", "amount", "source"}
            and row["kind"]
            in {"eligible", "exposure", "refund", "click", o["denominator"], o["metric"], *o["guardrails"]}
            and row["source"] == o["source"]
            and type(row["at"]) is int and 0 <= row["at"] <= now()
            and type(row.get("amount", 1)) in (int, float) and 0 <= row.get("amount", 1) <= 2**53,
            "measurement_schema",
        )
        safe(row["subject"])
        safe(row["release"])
        safe(row["id"])
        safe(row["cohort"])
        if trial:
            require(row["release"] == trial["release"] and row["at"] >= trial["started"]
                    and row["cohort"] == trial["cohort"],
                    "unattributed_measurement")
        key = digest([oid, o["rev"], row["source"], row["id"]])
        prior = c.get("measurement", key)
        require(not prior or (prior["hash"] == digest(row)
                and prior.get("experiment") == a.get("experiment")), "measurement_conflict")
        if not prior:
            subject = digest([c.instance, o["project"], row["subject"]])
            standing.check_event(c, o, row, a.get("experiment"), subject)
            c.put(
                "measurement",
                key,
                dict(
                    row,
                    subject=subject,
                    hash=digest(row),
                    objective=oid,
                    experiment=a.get("experiment"),
                    revision=o["rev"],
                    amount=row.get("amount", 1),
                ),
            )
    if o.get("standing") and not trial:
        import readiness
        import readiness_outcomes
        observations = readiness_outcomes.measurements(c)
        result = observations(o)
        readiness.reconcile(c, c.need("project", o["project"]), only={oid}, ingest=True, observations=observations)
        protect_exposure(c, o["project"])
    else:
        result = outcome(c, o, trial)
    if trial and trial["state"] in ("canary", "adopted"):
        if result["state"] == "guardrail":
            reverse(c, trial, "guardrail")
        elif (trial["state"] == "adopted" and result["state"] == "measured"
              and gain(o, result["estimate"], o["baseline"]) < o["grant"].get("minimum", .05)):
            reverse(c, trial, "benefit reversed")
    return result


def observed(c, o, seen, events):
    """Keep how the last reading of the source went. One that failed or missed something must not look like a quiet time."""
    fields = dict(complete=set(), gap={"after", "before"}, failed={"reason"})
    require(isinstance(seen, dict) and seen.get("state") in fields, "measurement_schema")
    needed, failed = {"state", *fields[seen["state"]]}, seen["state"] == "failed"
    require(needed <= set(seen) <= needed | (set() if failed else {"newest_could_not_start"})
            and not (failed and events), "measurement_schema")
    for name in set(seen) - {"state"}:
        safe(str(seen[name]))
    before = c.get("objective_reading", o["id"], {})
    before = before if before.get("revision") == o["rev"] else {}
    gaps = before.get("gaps", [])
    if seen["state"] == "gap":
        gaps = [*gaps, dict(after=seen["after"], before=seen["before"], at=now())][-20:]
    c.put("objective_reading", o["id"], dict(
        seen, project=o["project"], revision=o["rev"], at=now(), gaps=gaps,
        complete=now() if seen["state"] == "complete" else before.get("complete")))


def protect_exposure(c, project):
    """Withdraw affected live trials on observed breaches. Unknowns block increases."""
    deployment = c.get("deployment", project, {})
    release = c.get("release", deployment.get("pending") or deployment.get("active"), {})
    ticket = c.get("ticket", release.get("manifest", {}).get("ticket"), {})
    trial = c.get("experiment", ticket.get("experiment"), {})
    if not trial or trial.get("state") not in ("canary", "adopted") or trial.get("release") != release.get("id"):
        return
    o = c.need("objective", trial["objective"])
    if o.get("standing") and o["rev"] == trial["revision"]:
        if outcome(c, o)["state"] == "guardrail":
            reverse(c, trial, "guardrail")
        elif standing.blocked(c, o, lambda other: outcome(c, other)) in ("drift", "guardrail"):
            reverse(c, trial, "protected_objective")


def paired(c, rows, minimum=0.05):
    return _score_pairs(c, rows, minimum, held_out=True)


def replay_score(c, rows):
    """Compare previously observed outcomes without conferring holdout credit."""
    return _score_pairs(c, rows, 0.05, held_out=False)


def _score_pairs(c, rows, minimum, *, held_out):
    require(c.role == "owner" and 1 <= len(rows) <= 5000, "protected_evaluation")
    # Positive gain means less cost per successful result. Unsuccessful work counts against the arm.
    if any(not r.get("instrument") or r.get("old") is None or r.get("new") is None for r in rows):
        return dict(verdict="unavailable", n=len(rows))
    require(len(set((r["case"], r["repeat"]) for r in rows)) == len(rows), "duplicate_case")
    gains = collections.defaultdict(list)
    broken = False
    costs = [0.0, 0.0]
    ok = [0, 0]
    for r in rows:
        old, new = r["old"], r["new"]
        require(
            r["held_out"] is held_out
            and old["budget"] == new["budget"]
            and old["budget"] > 0
            and old.get("guardrails") is True
            and old["inputs"] == new["inputs"]
            and old["inputs"]
            and old["inputs"] == r["case"],
            "incomparable",
        )
        dollars = []
        for i, run in enumerate((old, new)):
            require(
                type(run["accepted"]) is bool and type(run["regression"]) is bool and run["attempts"],
                "invalid_trial",
            )
            expense = sum(run["attempts"])
            require(
                all(x >= 0 for x in run["attempts"]) and expense <= run["budget"] and math.isfinite(expense),
                "trial_budget",
            )
            costs[i] += expense
            ok[i] += int(run["accepted"])
            dollars.append(expense if run["accepted"] else run["budget"])
        broken |= bool(
            new["regression"] or not new.get("guardrails") or (old["accepted"] and not new["accepted"])
        )
        gains[r["case"]].append((dollars[0] - dollars[1]) / max(dollars[0], 1e-9))
    n = len(rows)
    # Correlated repetitions must not inflate the number of independent draws.
    independent = [statistics.mean(v) for v in gains.values()]
    delta = statistics.mean(independent)
    m = len(independent)
    margin = 2 * statistics.stdev(independent) / math.sqrt(m) if m > 1 else 1
    verdict = "regression" if broken else "inconclusive"
    if (
        not broken
        and n >= 8
        and len({r["case"] for r in rows}) >= 4
        and min(map(len, gains.values())) >= 2
    ):
        if delta - margin >= minimum and ok[1] and costs[1] / ok[1] <= costs[0] / max(1, ok[0]):
            verdict = "accepted"
        if delta + margin < -minimum:
            verdict = "regression"
    return dict(
        n=n,
        accepted=ok,
        totals=costs,
        independent_cases=m,
        relative_gain=delta,
        approx_margin=margin,
        verdict=verdict,
        cost_per_acceptance=[v / n if n else None for v, n in zip(costs, ok)],
        evidence=[c.blob(canonical(rows).encode())],
        evaluator=c.actor,
    )


def propose(c, o, parameter, value):
    g = o.get("grant", {})
    require(g.get("investigate") and g.get("until", 0) > now(), "delegation_required")
    low, high = g["parameters"].get(parameter, (1, 0))
    require(low <= value <= high and parameter not in g.get("protected", []), "protected_commitment")
    key = digest([o["id"], o["rev"], parameter, value])
    if c.get("experiment", key):
        return c.need("experiment", key)
    prior = [e for e in c.all("experiment") if e["objective"] == o["id"] and e["revision"] == o["rev"]]
    require(len(prior) < g["trials"], "trial_limit")
    if "plateau" in g:
        failures = sum(e["state"] in ("regression", "inconclusive", "withdrawn") for e in prior)
        require(failures < g["plateau"], "plateau")
    current = outcome(c, o)
    blocker = standing.experiment_blocker(c, o, current)
    require(not blocker, blocker)
    require(current["state"] != "guardrail", "guardrail")
    if "target" in o and current["state"] == "measured":
        require(gain(o, current["estimate"], o["target"]) < 0, "objective_met")
    plans = [x for x in g.get("plans", []) if x["parameter"] == parameter and x["value"] == value]
    require(len(plans) <= 1, "ambiguous_plan")
    import work
    t = work.submit(
        c,
        dict(
            project=o["project"],
            title=f"Evaluate {parameter} at {value} for {o['id']}",
            scope=g["scope"],
            acceptance=[o["metric"], "preserve " + str(o["guardrails"])],
            risk="low",
            experiment=key,
            canary=True,
            edits=plans[0]["edits"] if plans and g.get("change") else [],
            authorized=False,
            budget={"cash": 0, "experiments": 1},
        ),
        instrument="objective_observation",
    )
    return c.put(
        "experiment",
        key,
        dict(
            project=o["project"],
            objective=o["id"],
            revision=o["rev"],
            parameter=parameter,
            value=value,
            plan=digest(t["edits"]) if t["edits"] else None,
            state="proposed",
            ticket=t["id"],
            cohort=o["cohort"],
            until=g["until"],
        ),
    )


def reverse(c, e, reason):
    withdrawn = c.put("experiment", e["id"], dict(e, state="withdrawn", percent=0, reason=reason))
    if e.get("release"):
        deployment = c.need("deployment", e["project"])
        r = c.need("release", e["release"])
        if r["id"] == (deployment.get("pending") or deployment.get("active")) and r["state"] in ("canary", "paused", "active"):
            import delivery
            delivery.rollback(c, r, reason)
    return withdrawn


def grant(c, e):
    o = c.need("objective", e["objective"])
    require(e["revision"] == o["rev"] and e["until"] > now(), "stale_objective")
    return o, o["grant"]


def proof(c, e, t):
    import economy_trials
    require(e.get("evaluation") and e["ticket"] == t["id"], "protected_evaluation")
    require(e.get("plan") and e["plan"] == digest(t.get("edits")) and not t.get("checkpoint")
            and t.get("profile") == "offline" and not t.get("profiles"), "unqualified_plan")
    ev = c.need("evaluation", e["evaluation"])
    require(ev["target"] == e["ticket"] and ev["result"]["verdict"] == "accepted"
            and ev["evaluator"] == economy_trials.fingerprint(), "stale_evaluation")
    suite = c.need("suite", ev["suite"])
    require(suite["batch"] == ev["id"] and suite["until"] > now(), "stale_evaluation")
    for profile, rev in ev["profiles"].items():
        require(economy_trials.profile(c, profile)["rev"] == rev, "profile_changed")
    for obj in [ev["casebook"], *ev["evidence"]]:
        c.read(obj)


def authorize_change(c, t):
    """Check the delegation before a lease or a write, as well as when exposing."""
    e = c.need("experiment", t["experiment"])
    o, g = grant(c, e)
    blocker = standing.experiment_blocker(c, o)
    require(not blocker, blocker)
    proof(c, e, t)
    observing = (t["state"] == "observing" and e["state"] == "canary" and e.get("release")
                 and e["release"] == t.get("release"))
    require((e["state"] == "accepted" or observing) and g.get("change") and g.get("expose") and t["scope"] == g["scope"]
            and t.get("canary") and e["project"] == t["project"]
            and c.get("deployment", t["project"], {}).get("active"), "exposure_denied")
    return e, g


def bind_canary(c, r, t):
    e, g = authorize_change(c, t)
    require(r["manifest"]["ticket"] == e["ticket"] and r["manifest"].get("previous"), "exposure_denied")
    percent = min(r["exposure"], g["max_percent"])
    r["flag"]["expires"] = min(r["flag"]["expires"], e["until"])
    c.put("experiment", e["id"], dict(e, state="canary", started=now(), percent=percent, release=r["id"]))
    return c.put("release", r["id"], dict(r, exposure=percent))


def healthy(c, r, t, sample):
    e = c.need("experiment", t["experiment"])
    grant(c, e)
    proof(c, e, t)
    require(e.get("release") == r["id"] and e["state"] in ("canary", "adopted"), "stale_release")
    c.put("experiment", e["id"], dict(e, health=dict(event=sample["event"], at=now())))
    return c.put("release", r["id"], dict(r, state="canary", reason="technical checks passed"))


def experiment(c, op, a, evaluation=None):
    if op == "experiment.start":
        o = c.need("objective", a["id"])
        require(o["rev"] == a["revision"], "stale_objective")
        return propose(c, o, a["parameter"], a["value"])
    e = c.need("experiment", a["id"])
    if op == "experiment.reverse":
        return reverse(c, e, a["reason"])
    o, g = grant(c, e)
    if op == "experiment.evaluate":
        blocker = standing.experiment_blocker(c, o)
        require(not blocker, blocker)
        require(e["state"] in ("proposed", "inconclusive", "unavailable"), "closed")
        result = paired(c, a["pairs"], g.get("minimum", 0.05))
        state = result["verdict"]
        # Imported evidence is diagnostic. Only our pinned controller can confer authority.
        if state == "accepted":
            if not evaluation:
                state = "inconclusive"
            else:
                t = c.need("ticket", e["ticket"])
                if t["rev"] == 1 and t.get("edits") and g.get("change") and g.get("expose"):
                    c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes={"authorized": True}))
        return c.put("experiment", e["id"], dict(e, result=result, state=state, evaluation=evaluation))
    require(e["rev"] == a["expected"], "stale_revision")
    require(g.get("expose") and e["state"] in ("canary", "adopted")
            and a["cohort"] == o["cohort"] and type(a["percent"]) is int
            and 0 < a["percent"] <= g["max_percent"], "exposure_denied")
    t = c.need("ticket", e["ticket"])
    r = c.need("release", e["release"])
    proof(c, e, t)
    require(r["state"] == "canary" and r["flag"]["expires"] > now()
            and c.need("deployment", t["project"])["pending"] == r["id"]
            and t.get("release") == r["id"] and t["state"] == "observing", "stale_release")
    result = outcome(c, o, e)
    require(result["state"] != "guardrail", "guardrail")
    increasing = a["percent"] > e["percent"]
    if increasing:
        blocker = standing.experiment_blocker(c, o)
        require(not blocker, blocker)
        require(g.get("adopt") and e.get("health") and now() - e["health"]["at"] <= o.get("freshness", 86400)
                and result["state"] == "measured"
                and gain(o, result["estimate"], o["baseline"]) >= g.get("minimum", .05), "adoption_denied")
        import delivery
        import knowledge
        import work
        require(not work.blockers(c, t, False) and knowledge.pins(c, t) == r["manifest"]["intent"]
                and delivery.heads(c.need("project", r["project"])) == r["manifest"]["pins"]
                and delivery.production(c, r) == r["receipt"], "stale_candidate")
    c.put("release", r["id"], dict(r, exposure=a["percent"]))
    return c.put("experiment", e["id"], dict(e, percent=a["percent"], decision=result,
                 state="adopted" if increasing else e["state"], actor=c.actor,
                 health=None if increasing else e.get("health")), a["expected"])


def discover_reviews(c):
    import economy_trials

    covered_ids = {s["lesson"] for s in c.all("suite") if economy_trials.covers(c, s, now())}
    for l in c.all("lesson"):
        covered = l["id"] in covered_ids
        if l["due"] <= now() and l["active"] and not l.get("review") and not covered:
            t = c.call(
                "ticket.submit",
                dict(
                    project=l["project"],
                    title="Test removal of guidance " + l["id"],
                    source=digest([l["id"], l["rev"]]),
                    role="maintenance",
                    scope=["intelligence/**"],
                    acceptance=[l["case"]],
                    authorized=False,
                ),
            )
            c.put("lesson", l["id"], dict(l, review=t["id"]))


def review_guidance(c):
    import economy_trials
    import work

    system = c.need("system", "instance")
    if system["paused"] or not system["autonomous"]:
        return
    if any(t.get("kind") == "incident" and not work.blockers(c, t) for t in c.all("ticket")):
        return
    discover_reviews(c)
    economy_trials.due(c, guidance_only=True)


def maintain(c):
    import economy
    import economy_trials

    economy_trials.reconcile_parents(c)
    groups = {(x["profile"], x["comparable"]): x for x in c.all("reservation") if x["status"] == "settled"}
    for x in groups.values():
        economy.calibrate(c, x)
    import economy_routes
    for choice in c.all("choice"):
        economy_routes.monitor(c, choice)
    discover_reviews(c)
    for e in c.all("experiment"):
        if e.get("release") and e["state"] != "withdrawn" and c.need("release", e["release"])["state"] == "withdrawn":
            reverse(c, e, "technical rollback")
        elif e["state"] != "withdrawn" and (
            e["until"] <= now() or c.need("objective", e["objective"])["rev"] != e["revision"]
        ):
            reverse(c, e, "expired")
    for o in c.all("objective"):
        g = o.get("grant", {})
        if g.get("proactive") and g.get("until", 0) > now():
            if standing.experiment_blocker(c, o):
                continue
            for name, (low, high) in g["parameters"].items():
                for value in (low, high):
                    try:
                        propose(c, o, name, value)
                    except Error as e:
                        if e.code not in ("protected_commitment", "trial_limit", "delegation_required",
                                           "plateau", "guardrail", "objective_met", "observation_required", "protected_objective"):
                            raise

    return dict(
        lessons=len(c.all("lesson")), experiments=len(c.all("experiment")), evaluation=economy_trials.due(c)
    )


def compare(c, op, a, evaluation=None):
    from economy import _class

    t = c.need("ticket", a["ticket"])
    key = digest([_class(t), t.get("role", "implementation")])
    r = paired(c, a["pairs"])
    accepted = r["verdict"] == "accepted" and evaluation is not None
    r.update(evaluation=evaluation, protected=bool(evaluation))
    failed = r["verdict"] == "regression"
    if op == "learning.drift":
        ident = digest([a["profile"], _class(t)])
        if failed or accepted:
            p = c.need("profile", a["profile"])
            c.put("restriction", ident, dict(project=t["project"], profile=a["profile"], revision=p["rev"],
                                            tool=a["tool"], model=p.get("model"), effort=p.get("effort"),
                                            active=failed, result=r))
    elif a["kind"] == "route":
        incumbent = c.get("choice", key, {}).get("profile")
        if accepted or (failed and incumbent in (None, a["candidate"])):
            profile = c.need("profile", a["candidate"])
            stage = {}
            if accepted:
                suite = next(s for s in c.all("suite") if s.get("batch") == evaluation)
                require(suite["baseline"] != a["candidate"], "same_method")
                stage = dict(project=t["project"], baseline=suite["baseline"], comparable=_class(t),
                             pins=suite["profiles"], evaluation=evaluation, stage="pilot")
            c.put(
                "choice",
                key,
                dict(
                    profile=a["candidate"] if accepted else None,
                    revision=profile["rev"],
                    result=r,
                    until=min(now() + 7 * 86400, suite["until"]) if accepted else now(),
                    **stage,
                ),
            )
    elif a["kind"] == "guidance":
        l = c.need("lesson", a["lesson"])
        require(l["project"] == t["project"], "scope")
        revision = c.need("profile", l["profile"])["rev"]
        if evaluation:
            r["measured"] = dict(
                paired_outputs_changed=sum(row["old"]["output"] != row["new"]["output"] for row in a["pairs"]),
                bytes_saved=sum(row["old"]["context_bytes"] - row["new"]["context_bytes"] for row in a["pairs"]),
                failures_without=sum(not row["new"]["accepted"] for row in a["pairs"]),
            )
        if l.get("acknowledged_revision") != revision and r["verdict"] == "accepted":
            r["verdict"] = "unobserved"
        elif evaluation is not None:
            c.put(
                "lesson",
                l["id"],
                dict(
                    l,
                    active=False if accepted else True if failed else l["active"],
                    assessment=r,
                    decision=("retire" if accepted else "restore" if failed and not l["active"]
                              else "retain" if failed else "unchanged"),
                    decisions=l.get("decisions", 0) + 1,
                    contrary=r if failed else l.get("contrary"),
                    due=now() + 604800,
                    review=None,
                ),
            )
    else:
        raise Error("unsupported")
    return c.put(
        "trial", uid(), dict(r, ticket=t["id"], kind=a.get("kind", "drift"), candidate=a.get("candidate"))
    )


def upstream(c, op, a):
    import base64
    import subprocess

    from delivery_checks import cmd

    key = c.home / "keys" / "proposals.pem"
    if not key.exists():
        cmd("openssl", "genpkey", "-algorithm", "ed25519", "-out", str(key))
    public = cmd("openssl", "pkey", "-in", str(key), "-pubout")[1]
    if op == "learning.identity":
        return {"public": public}
    if op == "learning.trust":
        require(not c.get("publisher",digest(a["public"])), "publisher_key")
        require(
            re.fullmatch(
                "-----BEGIN PUBLIC KEY-----\n[A-Za-z0-9+/=]+\n-----END PUBLIC KEY-----\n", a["public"]
            ),
            "invalid_public",
        )
        return c.put("contributor", digest(a["public"]), dict(public=a["public"]))
    if op == "learning.sharing":
        return c.put("preference", "sharing", dict(enabled=a["enabled"] is True), a.get("expected", 0))
    cases = {
        "routing": "Shorten a synthetic tour while visiting every assigned stop",
        "pagination": "Check that a failed continuation leaves the prior cursor intact",
        "timeout": "Repeat a synthetic request after losing its receipt",
        "contradiction": "Report overlapping incompatible decision ranges",
    }
    if op == "learning.propose":
        require(
            c.get("preference", "sharing", {}).get("enabled") and set(a) == {"topic"} and a["topic"] in cases,
            "sharing_denied",
        )
        payload = dict(topic=a["topic"], case=cases[a["topic"]], schema=1)
        from tempfile import NamedTemporaryFile

        with NamedTemporaryFile() as tmp:
            tmp.write(canonical(payload).encode())
            tmp.flush()
            sig = subprocess.check_output(
                ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", tmp.name]
            )
        return dict(payload=payload, signature=base64.b64encode(sig).decode(), public=public)
    require(op == "learning.receive", "unsupported")
    p = a["proposal"]
    c.need("contributor", digest(p["public"]))
    data = p["payload"]
    require(
        data.get("topic") in cases and data == dict(topic=data["topic"], case=cases[data["topic"]], schema=1),
        "untrusted_payload",
    )
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        pub, sig, msg = [Path(tmp) / f for f in ("pub", "sig", "msg")]
        pub.write_text(p["public"])
        sig.write_bytes(base64.b64decode(p["signature"], validate=True))
        msg.write_text(canonical(data))
        rc, _ = cmd(
            "openssl",
            "pkeyutl",
            "-verify",
            "-pubin",
            "-rawin",
            "-inkey",
            str(pub),
            "-sigfile",
            str(sig),
            "-in",
            str(msg),
            check=False,
        )
        require(rc == 0, "bad_signature")
    ident = digest([data, a["project"]])
    if c.get("proposal", ident):
        return c.need("proposal", ident)
    t = c.call(
        "ticket.submit",
        dict(
            project=a["project"],
            title=data["case"],
            scope=["engine/**"],
            acceptance=["independently reproduce " + data["topic"]],
            authorized=False,
        ),
    )
    return c.put("proposal", ident, dict(ticket=t["id"], state="untrusted", payload=data, contributor=digest(p["public"])))


def handle(c, op, a):
    if op in economy_exchange.OPS:
        return economy_exchange.handle(c,op,a)
    if op in ("learning.register", "learning.run"):
        import economy_trials

        if op == "learning.register":
            return economy_trials.register(c, a)
        require(set(a) == {"id"}, "protected_evaluation")
        return economy_trials.run(c, c.need("suite", a["id"]))
    if op.startswith("objective."):
        return objective(c, op, a)
    if op.startswith("experiment."):
        return experiment(c, op, a)
    if op == "learning.add":
        import guidance

        t = c.need("ticket", a["ticket"])
        require(c.role == "owner", "denied")
        require(set(a) <= {"id", "ticket", "profile", "instruction", "case", "due", "area", "shared"},
                "invalid_lesson")
        if "shared" in a:
            catalog = guidance.shared(c)
            require("instruction" not in a and safe(a["shared"]) in catalog, "invalid_lesson")
            a = dict(a, instruction=catalog[a["shared"]])
        require(
            isinstance(a.get("instruction"), str) and a["instruction"]
            and len(a["instruction"].encode()) <= 4096
            and a.get("case")
            and type(a.get("due")) is int
            and c.get("profile", a["profile"]),
            "invalid_lesson",
        )
        record = {k: a[k] for k in ("ticket", "profile", "instruction", "case", "due", "area", "shared") if k in a}
        recurrence = digest([t["project"], a["profile"], a.get("area"), a["case"]])
        return c.put("lesson", safe(a["id"]), dict(record, project=t["project"], active=True, uses=0,
                     recurrence=recurrence, created=now(), deliveries=0, acknowledged=0, bytes=0), 0)
    if op in ("learning.compare", "learning.drift"):
        return compare(c, op, a)
    if op == "learning.scan":
        return maintain(c)
    if op == "learning.report":
        from economy_report import report

        return report(c, a)
    if op == "learning.status":
        attempts = [x for x in c.all("reservation") if x["project"] == a["project"]]
        tickets = [x for x in c.all("ticket") if x["project"] == a["project"]]
        start = now()
        incidents = [x for x in c.all("incident") if x.get("project") == a["project"]]
        escapes = {x.get("ticket") for x in incidents if x.get("ticket")}
        escapes.update(t["id"] for t in tickets if c.get("correction", t["id"]))
        schedule = [x for x in c.all("schedule") if x.get("time", 0) >= start-86400]
        environments = [x for x in c.all("environment") if x.get("project") == a["project"]]
        evaluations = [x for x in c.all("evaluation") if x.get("project") == a["project"]]
        current_policy = digest(c.need("project", a["project"])["policy"])
        baseline = [env for env in environments if env["state"] == "ready"]
        queue = [t for t in tickets if t["state"] in ("submitted", "ready", "refined", "repair", "waiting")]
        submitted = {t["id"]: t["created"] for t in tickets if t.get("created")}
        first = {}
        for r in attempts:
            first[r["ticket"]] = min(first.get(r["ticket"], r["at"]), r["at"])
        waits = [first[k] - submitted[k] for k in first.keys() & submitted.keys()]
        return dict(
            queue=dict(count=len(queue), oldest_seconds=max([start - t["updated"] for t in queue] or [0]),
                       admitted=len(waits), median_initial_wait=statistics.median(waits) if waits else None),
            environment_fidelity=dict(
                ready=len(baseline),
                attested=sum(bool(x.get("attestation")) for x in baseline),
                policy_drift=[x["id"] for x in baseline if x.get("plan", {}).get("policy") != current_policy],
                baselines=dict(collections.Counter(x.get("baseline", "unknown") for x in baseline)),
            ),
            api_equivalent_subtotal=sum(x.get("equivalent", 0) for x in attempts),
            unpriced_attempts=sum(bool(x.get("unpriced")) for x in attempts),
            unconfirmed_cash=sum(x["metered"] and "cash" not in x.get("actual", {}) for x in attempts),
            evaluation_seconds=sum(x["seconds"] for x in evaluations),
            evaluation_verdicts=dict(collections.Counter(x["result"]["verdict"] for x in evaluations)),
            evaluation_failures=[x["id"] for x in evaluations if x["result"]["verdict"] == "unavailable"],
            throughput=[dict(start=start-(day+1)*86400, end=start-day*86400,
                             completed=sum(t["state"] == "completed" and
                                           start-(day+1)*86400 < t["updated"] <= start-day*86400 for t in tickets))
                        for day in range(7)],
            escaped_tickets=sorted(escapes),
            interrupted=sum(x.get("observed", {}).get("outcome") in ("interrupted", "suspended", "cancelled") for x in attempts),
            environment_states=dict(collections.Counter(x["state"] for x in environments)),
            scheduler_last_day=dict(collections.Counter(x["stage"] for x in schedule)),
            restrictions=[x for x in c.all("restriction") if x.get("project") == a["project"] and x["active"]],
            states=dict(collections.Counter(x["state"] for x in tickets)),
            blocked=sum(x["state"] in ("waiting", "suspended") for x in tickets),
            seconds_since_oldest_submission=max(
                [now() - t["created"] for t in tickets if t["state"] == "submitted" and t.get("created")]
                or [0]
            ),
            objective_coverage=objective_coverage(c, a["project"]),
            missing_instruments=sum(x["result"]["verdict"] == "unavailable" for x in evaluations) + sum(
                x["verdict"] == "unavailable" and any(t["id"] == x["ticket"] for t in tickets)
                for x in c.all("trial")
            ),
            incidents=sum(x.get("project") == a["project"] for x in c.all("incident")),
            closed=sum(x["state"] == "completed" for x in tickets),
            attempts=len(attempts),
            retries=len(attempts) - len({x["ticket"] for x in attempts}),
            occupancy=sum(x["debit"]["seconds"] for x in attempts),
            cash=sum(x["debit"]["cash"] for x in attempts),
            corrections=sum(bool(c.get("correction", t["id"])) for t in tickets),
            usage_missing=sum(x.get("coverage") != "reported" for x in attempts),
        )
    return upstream(c, op, a)
