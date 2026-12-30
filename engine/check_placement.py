"""Prospective, shadow-only decisions. No prediction is an input to check or release selection."""
import json

from core import Error, canonical, digest, now, require


def advertised(c, project, ticket):
    """Use the actual ticket's command selection, without running checks or exposing arguments."""
    import delivery

    spec = delivery.command_plan(project["policy"])
    try:
        # File contents affect document check arguments, never the control's identity.
        delivery.bind_commands(c, project, ticket, {}, spec)
    except Error as exc:
        c.event("prediction.unavailable", ticket["id"], dict(reason=exc.code))
        return []
    return sorted(cmd["id"] for cmd in spec["commands"])


def duplicate(c, cand):
    """Reject an already tested tree even under a fresh commit or different ticket."""
    existing = c.db.execute(
        "SELECT 1 FROM records a WHERE a.kind='candidate' AND json_extract(a.data,'$.project')=? "
        "AND (a.id=? OR json_extract(a.data,'$.source_tree')=? OR json_extract(a.data,'$.pins')=?) "
        "AND EXISTS (SELECT 1 FROM records b WHERE b.kind IN ('proof','check_prediction') AND b.id=a.id) LIMIT 1",
        (cand["project"], cand["id"], cand.get("source_tree"), canonical(cand["pins"]))).fetchone()
    return bool(existing or c.db.execute(
        "SELECT 1 FROM records WHERE kind='check_baseline' AND json_extract(data,'$.project')=? "
        "AND json_extract(data,'$.pins')=? LIMIT 1", (cand["project"], canonical(cand["pins"]))).fetchone())


def preview(c, cand):
    import assurance
    import delivery

    require(not duplicate(c, cand), "results_known")
    t, p, spec, manifest, _, key = delivery.preflight(c, cand, review=True)
    profile = c.need("attempt", cand["attempt"])["route"]["profile"]
    impact = "known" if assurance.changed(cand) is not None else "unknown"
    placement = spec.get("assurance", {})
    rollout = manifest.get("rollout", {})
    checks = {}
    # The live plan already covers companion acceptance, uncertainty, debt, obligations and escapes.
    # Only an earlier check can be proposed within that limit. Record every veto for evaluation.
    for cmd in [*spec["commands"], *spec.get("deferred", [])]:
        rule = cmd["id"]
        live = "blocking"
        allowed = [live]
        if rule in placement.get("deferred", []):
            live = "post_deploy" if rule in rollout.get("post_deploy", []) else "periodic"
            if impact == "known" and not spec.get("conflicts"):
                if rollout and not cmd.get("builtin") and not cmd.keys() & {"components", "compare_paths"}:
                    allowed.append("post_deploy")
                if live == "periodic":
                    allowed.append("periodic")
        reasons = placement.get("reasons", {}).get(rule, ["default_blocking"])
        checks[rule] = dict(live=live, allowed=allowed, command=digest(cmd), reasons=reasons)
    require(checks, "no_predictable_checks")
    scope = dict(project=p["id"], project_revision=p["rev"], ticket=t["id"], attempt=cand["attempt"],
                 candidate=cand["id"], pins=cand["pins"], tree=cand.get("source_tree"), key=key,
                 profile=profile, checks=checks, impact=impact, risk=t.get("risk"), tier=placement.get("tier"),
                 approval=placement.get("approval"), mode="shadow", version=1)
    return dict(scope, scope=digest(scope))


def bounded(n, maximum):
    return type(n) in (int, float) and 0 <= n <= maximum


def validate(choices, checks):
    import assurance
    require(isinstance(choices, dict) and choices.keys() == checks.keys(), "prediction_coverage")
    for item in choices.values():
        require(isinstance(item, dict) and set(item) == {"mode", "risk", "uncertainty", "seconds"}
                and item["mode"] in assurance.MODES and bounded(item["risk"], 1)
                and bounded(item["uncertainty"], 1) and bounded(item["seconds"], 86400), "invalid_prediction")


def record(c, plan, choices):
    validate(choices, plan["checks"])
    effective = {}
    for rule, item in choices.items():
        mode = item["mode"]
        effective[rule] = mode if mode in plan["checks"][rule]["allowed"] else "blocking"
    return c.put("check_prediction", plan["candidate"],
                 dict(plan, choices=choices, effective=effective, actor=c.actor, role=c.role, recorded=now()), 0)


def predict(c, a):
    """One optional preview, then one immutable proposal bound to those exact inputs."""
    require(c.role == c.actor == "owner", "denied")
    require(set(a) in ({"candidate"}, {"candidate", "scope", "choices"}), "invalid_prediction")
    cand = c.need("candidate", a["candidate"])
    previous = c.get("check_prediction", cand["id"])
    if previous:
        if "choices" in a:
            require(previous["actor"] == c.actor and previous["role"] == c.role
                    and previous["scope"] == a["scope"] and canonical(previous["choices"]) == canonical(a["choices"]),
                    "prediction_sealed")
        return previous
    plan = preview(c, cand)
    if "choices" not in a:
        return plan
    require(plan["scope"] == a["scope"], "prediction_changed")
    return record(c, plan, a["choices"])


def returned(c, cand, choices):
    """Called only after worker.return has accepted this exact lease, patch and returned tree."""
    require(c.role == "worker" and c.need("attempt", cand["attempt"])["worker"] == c.actor, "denied")
    try:
        record(c, preview(c, cand), choices)
    except Error as exc:
        # The recommendation is optional. Never lose the submitted patch on a bad forecast.
        c.event("prediction.rejected", cand["id"], dict(reason=exc.code))
        return "rejected"
    return "recorded"


def bind(c, run, old):
    """Pin the first run before the writer unlocks. A fresh retry cannot improve the score."""
    cid = run["candidate"]
    row = c.get("check_prediction", cid)
    if row and not c.get("prediction_trial", cid):
        same = not old and row["key"] == run["key"] and row["project"] == run["project"]
        c.put("prediction_trial", cid, dict(project=run["project"], scope=row["scope"],
              run=run["run"], state="matched" if same else "superseded"), 0)


def rows(c, kind, project):
    for (raw,) in c.db.execute("SELECT data FROM records WHERE kind=? AND json_extract(data,'$.project')=? "
                               "ORDER BY rowid", (kind, project)):
        yield json.loads(raw)


def measured(c, observation):
    """A reused pass, an incomplete adapter and a broken evidence reference earn no credit."""
    if observation is None:
        return "unobserved", None
    if not isinstance(observation, dict):
        return "unavailable", None
    if observation.get("cached"):
        return "cached", None
    try:
        c.read(observation["log_ref"])
    except (Error, OSError, KeyError, TypeError):
        return "unavailable", None
    state = observation.get("state")
    evidence = observation.get("evidence", observation)
    if not isinstance(evidence, dict):
        return "unavailable", None
    seconds = evidence.get("elapsed")
    if not bounded(seconds, 86400):
        seconds = None
    if (state == "passed" and type(observation.get("rc")) is int and observation["rc"] == 0
            and type(evidence.get("observed")) is int
            and evidence["observed"] > 0 and evidence.get("missing") == []):
        return "passed", seconds
    if (state == "failed" and type(observation.get("rc")) is int
            and observation["rc"] > 0 and observation["rc"] not in (125, 126, 127)):
        return "failed", seconds
    return "unavailable", None


def first(runs, rule, **identity):
    if not isinstance(runs, list):
        return {}
    for test in runs:
        if not isinstance(test, dict) or not test.get("rule"):
            return {}
        if test.get("rule") == rule:
            if any(test.get(k) != v for k, v in identity.items()):
                return {}
            return test
    return None


def observation(c, row, rule, proof, release, traces):
    live = row["checks"][rule]["live"]
    if live == "blocking":
        test = first(proof.get("tests", []), rule)
        if test and (not isinstance(proof.get("evidence"), list) or test.get("log_ref") not in proof["evidence"]):
            return {}
        return test
    if not release or not proof["passed"]:
        return None
    if live == "post_deploy":
        result = c.get("post_deploy", release["id"], {})
        if not result:
            return None
        artifact = proof["manifest"]["artifact"]
        if (result.get("id") != release["id"] or result.get("project") != row["project"]
                or result.get("artifact") != artifact):
            return {}
        return first(result.get("runs"), rule, release=release["id"], artifact=artifact)
    # Only a direct observation of these pins using this original check is comparable.
    for trace in traces:
        if (trace["check"] != rule or trace["revision"] != row["project_revision"]
                or trace["state"] == "running" or trace.get("outcome") == "superseded"):
            continue
        for test in trace["runs"]:
            if test["release"] == release["id"]:
                # The executor may have stopped before returning pins or a log.
                # A later retry can settle debt, but cannot replace this attempt.
                return test if test.get("pins") == row["pins"] else {}
    return None


def matches(c, row, trial, proof, release):
    if (trial.get("state") != "matched" or trial.get("scope") != row["scope"]
            or trial.get("project") != row["project"] or trial.get("id") != row["candidate"]
            or proof.get("id") != trial["run"]
            or proof.get("run") != trial["run"] or proof.get("key") != row["key"]
            or proof.get("verifier") != c.instance
            or any(proof.get(k) != row[k] for k in ("candidate", "ticket", "project"))):
        return False
    # A verifier can fail before assembling the artifact or executing any check.
    if not proof.get("tests") and not release:
        return True
    manifest = proof.get("manifest")
    identity = ("candidate", "project", "ticket", "pins")
    if not isinstance(manifest, dict) or any(manifest.get(k) != row[k] for k in identity):
        return False
    if release:
        signed = release["manifest"]
        return (proof.get("passed") is True and signed.get("run") == trial["run"]
                and signed.get("verifier") == c.instance and bool(manifest.get("artifact"))
                and all(signed.get(k) == manifest[k] for k in (*identity, "artifact")))
    return True


def evaluate(c, row, releases, traces, escapes):
    trial = c.get("prediction_trial", row["candidate"], {})
    run = trial.get("run")
    proof = c.get("verification", run) if run else None
    release = releases.get(run)
    reason = None
    if trial.get("state") == "superseded":
        reason = "superseded"
    elif not proof:
        reason = "unobserved"
    elif not matches(c, row, trial, proof, release):
        reason = "superseded"
    elif proof["state"] in ("interrupted", "unavailable"):
        reason = "unavailable"
    if reason:
        release = None
    for rule, item in sorted(row["choices"].items()):
        if reason:
            state, seconds = reason, None
        else:
            state, seconds = measured(c, observation(c, row, rule, proof, release, traces))
        rid = (release or {}).get("id")
        yield dict(candidate=row["candidate"], check=rule, tier=row["tier"], run=run, release=rid,
                   forecast=item, effective=row["effective"][rule], live=row["checks"][rule]["live"],
                   state=state, seconds=seconds, escape=escapes.get((rid, rule)))


def by_risk(items):
    """Reliability bins use all sealed choices in the bin as the coverage denominator."""
    result = []
    for lower, upper in ((0, .01), (.01, .1), (.1, .5), (.5, 1)):
        group = [x for x in items if lower <= x["forecast"]["risk"]
                 and (x["forecast"]["risk"] < upper or upper == 1)]
        if group:
            counts = summarize(group)
            result.append(dict(lower=lower, upper=upper, **{k: counts[k] for k in (
                "checks", "measured", "predicted_failure", "failure_rate", "brier", "proposed_misses")}))
    return result


def summarize(items):
    observed = [x for x in items if x["state"] in ("passed", "failed")]
    failures = [x for x in observed if x["state"] == "failed"]
    timed = [x for x in observed if x["seconds"] is not None]
    def mean(values):
        return sum(values) / len(values) if values else None
    def missed(x, mode):
        return mode != "blocking" and x["state"] == "failed"
    proposed = [x for x in observed if x["forecast"]["mode"] != "blocking"]
    protected = [x for x in failures if x["live"] != "blocking" and x["forecast"]["mode"] == "blocking"]
    return dict(checks=len(items), measured=len(observed), failed=len(failures),
                proposed_deferrals=len(proposed), stricter_failures=len(protected),
                unobserved=sum(x["state"] == "unobserved" for x in items),
                superseded=sum(x["state"] == "superseded" for x in items),
                unavailable=sum(x["state"] == "unavailable" for x in items),
                cached=sum(x["state"] == "cached" for x in items),
                vetoed=sum(x["effective"] != x["forecast"]["mode"] for x in items),
                proposed_misses=sum(missed(x, x["forecast"]["mode"]) for x in observed),
                eligible_misses=sum(missed(x, x["effective"]) for x in observed),
                escapes=sum(x["escape"] is not None for x in items),
                missed_escapes=sum(x["escape"] is not None and x["forecast"]["mode"] != "blocking" for x in items),
                candidates_with_misses=len({x["candidate"] for x in proposed if x["state"] == "failed"}),
                predicted_failure=mean([x["forecast"]["risk"] for x in observed]),
                uncertainty=mean([x["forecast"]["uncertainty"] for x in observed]),
                failure_rate=mean([int(x["state"] == "failed") for x in observed]),
                brier=mean([(x["forecast"]["risk"]-int(x["state"] == "failed"))**2 for x in observed]),
                timed=len(timed), estimated_seconds=mean([x["forecast"]["seconds"] for x in timed]),
                measured_seconds=mean([x["seconds"] for x in timed]), mean_absolute_seconds_error=mean([
                    abs(x["forecast"]["seconds"]-x["seconds"]) for x in timed]))


def calibration(c, a):
    require(c.role == c.actor == "owner", "denied")
    require(set(a) == {"project"}, "invalid_prediction")
    project = c.need("project", a["project"])["id"]
    predictions = list(rows(c, "check_prediction", project))
    releases = {}
    traces = []
    if predictions:
        releases = {r["manifest"]["run"]: r for r in rows(c, "release", project) if r["manifest"].get("run")}
        traces = sorted(rows(c, "assurance_trace", project), key=lambda t: t["started"])
    escapes = {(r["release"], r["check"]): r["id"] for r in rows(c, "escape", project)}
    items = [x for entry in predictions for x in evaluate(c, entry, releases, traces, escapes)]
    attempted, paired = c.db.execute(
        "SELECT count(*),count(s.id) FROM records v LEFT JOIN records s "
        "ON s.kind='prediction_trial' AND s.id=v.id "
        "WHERE v.kind='proof' AND json_extract(v.data,'$.project')=?", (project,)).fetchone()
    return dict(project=project, mode="shadow", live_changes=False, grants_execution=False,
                candidates=len(predictions),
                coverage=dict(attempted=attempted, predicted=paired, project_escapes=len(escapes)),
                summary=summarize(items), calibration=by_risk(items), checks=items, tiers={
                    tier: summarize([x for x in items if (x["tier"] or "default") == tier])
                    for tier in sorted({x["tier"] or "default" for x in items})})
