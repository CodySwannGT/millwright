"""Read-only mission projections. A measured objective is not a winning experiment."""

from statistics import median

from core import now
import standing
from economy_learn import gain, outcome


def measurements(c, *, as_of=None):
    """Share an observation cutoff and indexed results across this read."""
    # Live permission checks still use their own clock.
    as_of = now() if as_of is None else as_of
    cache = {}

    def observe(o, experiment=None):
        key = o["id"], o["rev"], experiment and experiment["id"]
        if key not in cache:
            cache[key] = outcome(c, o, experiment, as_of=as_of)
        return cache[key]

    return observe


def _row(state, reason, action, evidence, owner="agent"):
    return dict(state=state, reason=reason, owner=owner, next=action, evidence=evidence)


def _measurement(o, result):
    # Source, subjects, cohort and guard names are owner data, never mission text.
    data = {key: result[key] for key in (
        "state", "events", "eligible", "exposure", "missing_exposure", "orphan_exposures",
        "missing_denominator", "denominator", "numerator", "estimate", "period", "complete_after",
        "fresh", "direction", "population_digest",
    )}
    data.update(min_sample=o["min_sample"], guardrails=len(o["guardrails"]),
                breaches=sum(value > o["guardrails"][k] for k, value in result["guards"].items()))
    if "standing" in result:
        data["standing"] = result["standing"]
        data["next_close"] = result.get("next_close")
    if result["state"] == "measured":
        data["gain_from_baseline"] = gain(o, result["estimate"], o["baseline"])
        if "target" in o:
            data["target_met"] = gain(o, result["estimate"], o["target"]) >= 0
    return data


def _measurement_gap(m, data):
    if m["breaches"]:
        return _row("blocked", "guardrail_breach", "Stop exposure and investigate the breached guardrail.", data)
    if not m["events"] and m.get("next_close"):
        return _row("partial", "sample_incomplete", "Wait for the next attribution window to close.", data)
    if not m["events"]:
        return _row("unknown", "measurements_missing", "Check the event source and ingest authorized observations.", data)
    if m["missing_exposure"] or m["orphan_exposures"] or m["missing_denominator"] or not m["denominator"]:
        return _row("partial", "instrument_incomplete",
                    "Reconcile eligibility, exposure and denominator events for the same cohort.", data)
    if not m["fresh"]:
        return _row("partial", "measurements_stale", "Check ingestion health and refresh observations.", data)
    if m["state"] != "measured":
        return _row("partial", "sample_incomplete",
                    "Collect the required sample and wait for the attribution window to close.", data)


def _experiment(c, o, data, observe):
    grant = o.get("grant") or {}
    actions = ("investigate", "change", "expose", "adopt")
    data["grant"] = {key: bool(grant.get(key)) for key in actions}
    data["grant"]["until"] = grant.get("until")
    trials = [e for e in c.all("experiment") if e["project"] == o["project"]
              and e["objective"] == o["id"] and e["revision"] == o["rev"]]
    data["trials"] = len(trials)
    data["remaining"] = max(0, grant.get("trials", 0) - len(trials))
    active = [e for e in trials if e["state"] in ("canary", "adopted")]
    if grant and grant.get("until", 0) <= now():
        return _row("blocked", "grant_expired", "Renew the bounded experiment grant or end the experiment.",
                    data, "human")
    if not all(grant.get(key) for key in ("investigate", "change", "expose")):
        return _row("blocked", "experiment_delegation",
                    "Decide whether to authorize investigation, change and limited exposure.", data, "human")
    if not (set(grant["parameters"]) - set(grant.get("protected", []))):
        return _row("blocked", "parameters_protected", "Choose a parameter within delegated bounds.", data, "human")
    if any(e["state"] == "withdrawn" and e.get("reason") == "guardrail" for e in trials):
        return _row("blocked", "treatment_guardrail",
                    "Investigate the withdrawn treatment before authorizing another experiment.", data)
    if active:
        for trial in active:
            release = c.get("release", trial["release"], {})
            data["treatment"] = _measurement(o, observe(o, trial))
            if (release.get("project") != o["project"] or release.get("state") != "canary"
                    or release.get("manifest", {}).get("ticket") != trial["ticket"]
                    or (release.get("flag") or {}).get("expires", 0) <= now()
                    or c.get("deployment", o["project"], {}).get("pending") != trial["release"]):
                return _row("blocked", "exposure_unavailable",
                            "Reconcile the inactive or expired deployment before further exposure.", data)
            gap = _measurement_gap(data["treatment"], data)
            if gap:
                return gap
        return _row("ready", "experiment_observable",
                    "Compare treatment against baseline before any separate adoption decision.", data, "none")
    if data["measurement"].get("target_met"):
        return _row("ready", "objective_met", "Stop new trials while the target remains satisfied.", data, "none")
    if any(e["state"] in ("proposed", "accepted") for e in trials):
        return _row("ready", "experiment_in_progress",
                    "Qualify the proposed change on protected cases before limited exposure.", data, "none")
    if not data["remaining"]:
        return _row("blocked", "trial_limit", "Respect the trial limit and review the delegation.", data, "human")
    if "plateau" in grant and sum(e["state"] in ("regression", "inconclusive", "withdrawn")
                                  for e in trials) >= grant["plateau"]:
        return _row("blocked", "experiment_plateau", "Review the stop rule before resuming trials.", data, "human")
    return _row("ready", "experiment_ready", "Start a bounded trial and register protected cases.", data, "none")


def assess(c, project, need, observe):
    if need["kind"] == "factory":
        return _factory(stats(c, project, observe))
    o = c.get("objective", need["id"])
    if not o or o["project"] != project["id"]:
        return [_row("unknown", "objective_missing",
                     "Define the project metric, cohort, denominator, baseline and guardrails.", {})]
    m = _measurement(o, observe(o))
    data = dict(objective=o["id"], revision=o["rev"], baseline=o["baseline"], measurement=m)
    if "target" in o:
        data["target"] = o["target"]
    gap = _measurement_gap(m, data)
    if not gap and (not m["guardrails"] or not o.get("privacy") or not o.get("stop")):
        gap = _row("partial", "objective_controls_missing",
                   "Define privacy, stop conditions and measurable guardrails.", data)
    if need["kind"] == "experiment":
        if o.get("standing") and not gap and standing.blocked(c, o, observe):
            return [_row("blocked", "protected_objective", "Verify higher-priority outcomes before exposure.",
                         data, "none")]
        trial = _experiment(c, o, dict(data), observe)
        if gap:
            if o.get("standing"):
                gap["evidence"] = dict(data, baseline_gap=True)
            return [gap, trial] if trial["state"] == "blocked" and trial["reason"] != gap["reason"] else [gap]
        return [trial]
    if gap:
        return [gap]
    if o.get("standing"):
        if not m["target_met"]:
            return [_row("blocked", "objective_drift",
                         "Investigate the recent cohort, compare releases and verify recovery under the guardrails.",
                         data)]
        return [_row("ready", "objective_holding", "Continue monitoring the rolling target.", data, "none")]
    return [_row("ready", "objective_measured", "Monitor outcomes and delayed corrections.", data, "none")]


def _improvements(c, project, experiments, observe):
    # Include unsuccessful, withdrawn and unresolved attempts in the denominator.
    attempts = [e for e in experiments if e.get("evaluation") or e.get("result") or e.get("release")]
    measured = wins = 0
    for e in attempts:
        if not e.get("release"):
            continue
        o = c.get("objective", e["objective"], {})
        if o.get("project") != project or o.get("rev") != e["revision"]:
            continue
        result = observe(o, e)
        if result["state"] != "measured":
            continue
        measured += 1
        r = c.get("release", e["release"], {})
        grant = o.get("grant") or {}
        if (e["state"] == "adopted" and e["until"] > now() and grant.get("adopt")
                and r.get("project") == project and r.get("state") in ("active", "canary")
                and r.get("manifest", {}).get("ticket") == e["ticket"]
                and (r["state"] == "active" or (r.get("flag") or {}).get("expires", 0) > now())
                and gain(o, result["estimate"], o["baseline"]) >= grant.get("minimum", .05)):
            wins += 1
    return dict(attempted=len(attempts), proposals=len(experiments)-len(attempts),
                measured=measured, wins=wins, unmeasured=len(attempts)-measured,
                measured_win_fraction=wins/len(attempts) if attempts else None)


def stats(c, p, observe):
    """Project lifetime ledger, including retries. Never infer missing bills or human identity."""
    import outcome_evidence
    project = p["id"]

    def records(kind):
        return [r for r in c.all(kind) if r.get("project") == project]

    tickets = {t["id"]: t for t in records("ticket")}
    checks = {v["id"]: v for v in records("verification")}
    incidents = records("incident")
    escapes = {x["ticket"] for x in incidents if x.get("ticket") in tickets}
    escapes.update(x["id"] for x in records("correction") if x["id"] in tickets)
    delivered = set()
    for r in records("release"):
        m = r["manifest"]
        t = tickets.get(m["ticket"])
        v = checks.get(m.get("run"))
        if (r["state"] in ("active", "retired") and r.get("receipt") and t and t["state"] == "completed"
                and t.get("release") == r["id"] and v and v["passed"] and v["ticket"] == t["id"]
                and v["candidate"] == m["candidate"]):
            delivered.add(t["id"])
    delivered -= escapes
    leads = [tickets[key]["updated"] - tickets[key]["created"] for key in delivered]

    ledger = records("reservation")
    settled = [r for r in ledger if r["status"] == "settled"]
    unpriced = sum(r.get("coverage") != "reported" or bool(r.get("unpriced")) for r in ledger)
    subtotal = sum(r.get("equivalent", 0) for r in ledger)
    seconds = sum(r["debit"]["compute"] for r in settled)
    maintenance = [r for r in settled if r["role"] in ("evaluation", "maintenance", "foreman")]
    controls = [case for v in checks.values() for test in v.get("tests", []) if not test.get("cached")
                for case in test.get("controls", [])]
    caught = sum(case.get("outcome") == "detected" and case.get("hits", 0) > 0 for case in controls)
    questions = records("question")
    answered = [q for q in questions if q["state"] == "answered" and q.get("by")]
    humans = sum(q.get("respondent_kind") == "human" for q in answered)
    agents = sum(q.get("respondent_kind") == "agent" for q in answered)
    observations = outcome_evidence.summary(c, project, native=tickets)
    independent = observations["deliveries"]
    return dict(
        independent=dict(independent, truncated="delivery" in observations["truncated"],
                         incomplete_sources=observations["incomplete_sources"]),
        independent_studies=observations["studies"],
        studies_incomplete="decision" in observations["truncated"] or observations["omitted_studies"] > 0,
        native_verified_outcomes=len(delivered),
        verified_outcomes=len(delivered) + independent["additional_verified"],
        attempts=len(ledger), lead_seconds_median=median(leads) if leads else None,
        escapes=len(escapes), incidents=len(incidents),
        cost=dict(scope="native", api_equivalent_subtotal=subtotal, unknown_attempts=unpriced,
                  outcomes_per_usd=len(delivered)/subtotal if subtotal and not unpriced else None,
                  cash_committed=sum(r["debit"]["cash"] for r in ledger),
                  cash_unconfirmed=sum(r["metered"] and r.get("net_cash") is None for r in ledger)),
        human_interventions=dict(count=humans, basis="self_reported_answers", answered_questions=len(answered),
                                 agents=agents, missing_attribution=len(answered)-humans-agents,
                                 pending_questions=sum(q["state"] == "pending" for q in questions)),
        compute=dict(settled_attempts=len(settled), slot_seconds=seconds,
                     input_tokens_subtotal=sum(r.get("usage", {}).get("input", 0) for r in ledger),
                     missing_input=sum("input" not in r.get("usage", {}) for r in ledger),
                     guidance_bytes=sum(r["bytes"] for r in records("guidance_receipt"))),
        verification=dict(runs=len(checks), passed=sum(v["passed"] for v in checks.values()),
                          unavailable=sum(v["state"] == "unavailable" for v in checks.values()),
                          seconds=sum(v["seconds"] for v in checks.values()), controls=len(controls),
                          detected=caught, detection_fraction=caught/len(controls) if controls else None),
        overhead=dict(advisory_maintenance_evaluation_seconds=sum(r["debit"]["compute"] for r in maintenance),
                      attempts=len(maintenance), retries=len(ledger)-len({r["ticket"] for r in ledger})),
        improvements=_improvements(c, project, records("experiment"), observe),
    )


def _factory(data):
    rows = []
    incomplete = "partial" if data["attempts"] else "unknown"

    def gap(reason, action):
        rows.append(_row(incomplete, reason, action, {}))

    if not data["verified_outcomes"]:
        gap("delivery_evidence_missing", "Verify approved deliveries and link release receipts to passed checks.")
    if data["cost"]["unknown_attempts"] or data["cost"]["cash_unconfirmed"]:
        gap("cost_incomplete", "Reconcile attempt receipts and frozen prices before computing efficiency.")
    if not data["verification"]["controls"] or data["verification"]["unavailable"]:
        gap("verification_coverage", "Run independent fault controls and restore unavailable checks.")
    if not data["improvements"]["attempted"] or data["improvements"]["unmeasured"]:
        gap("improvement_coverage", "Connect attempted improvements to attributable, measured outcomes.")
    if data["human_interventions"]["missing_attribution"]:
        gap("intervention_attribution", "Reconcile unattributed decision answers with the operator channel.")
    if data["compute"]["missing_input"]:
        gap("context_coverage", "Capture measured worker input usage for missing attempts.")
    return [_row(incomplete if rows else "ready", "factory_observations", "", data, "none"), *rows]
