"""Bounded, owner-approved comparisons. A recommendation never changes live routing."""
import secrets
import time

import economy_learn
import execution
from core import Error, digest, now, require, safe


def confirmed(result, check):
    cases = check.get("cases")
    return (cases and len(cases) == len(set(cases)) and result.get("state") == "passed"
            and result.get("rc") == 0 and not result.get("missing")
            and result.get("case_results") == dict.fromkeys(cases, "passed")
            and result.get("rule") == check["id"] and result.get("execution", {}).get("clean") is True
            and not result.get("cached"))


def inspect(c, a):
    require(set(a) <= {"verification", "check", "challenger", "seconds", "approve"}
            and type(a.get("seconds")) is int and 4 <= a["seconds"] <= 300, "invalid_trial")
    run = c.need("verification", safe(a.get("verification")))
    check = safe(a.get("check"))
    spec = run["plan"]
    choice = spec.get("execution")
    require(choice and run["verifier"] == c.instance and run["passed"] is True
            and run["state"] == "passed" and not run.get("reason"), "unconfirmed_baseline")
    project, ticket = execution.current(c, choice)
    observed = [r for r in run["tests"] if r["rule"] == check]
    commands = [s for s in spec["commands"] if s["id"] == check]
    require(len(observed) == len(commands) == 1 and confirmed(observed[0], commands[0]), "unconfirmed_baseline")
    cmd, prior = commands[0], observed[0]
    receipt = prior["execution"]
    baseline = choice["selected"]
    challenger = a.get("challenger")
    require(challenger != baseline and challenger in choice["eligible"], "incomparable")
    artifact = receipt["artifact"]
    require(artifact in run["evidence"] and artifact == prior.get("artifact", run["manifest"]["artifact"])
            and receipt["provider"] == baseline and receipt["decision"] == digest(choice)
            and run["project"] == project["id"] and ticket["id"] == run["ticket"]
            and not ticket.get("hold") and ticket["state"] not in ("cancelled", "rejected"), "incomparable")
    # One source tree gets one vote. Independent tickets or changed release metadata
    # on the same tree cannot inflate the sample size.
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(c.read(artifact)), mode="r:") as tar:
        source = {m.name: [m.mode, digest(tar.extractfile(m).read())] for m in tar
                  if m.name != "MILLWRIGHT-RELEASE.json" and m.isfile()}
    case = digest(source)
    arms = [baseline, challenger]
    seconds = min(choice["seconds"], a["seconds"] // 4)
    group = digest([c.instance, project["id"], project["rev"], choice["policy"], choice["requires"],
                    choice["worker"], choice["registration"], arms, cmd, seconds, spec["inputs"],
                    execution.implementation()])
    scope = dict(project=project["id"], verification=run["id"], check=check, group=group, case=case,
                 artifact=artifact, decision=digest(choice), providers=arms, seconds=a["seconds"],
                 per_command=seconds, pairs=2, shadow=True)
    return scope, choice, project, cmd, prior


def idle(c):
    require(not c.need("system", "instance")["paused"]
            and not execution.busy(c), "busy")


def compare(c, a):
    scope, choice, p, cmd, prior = inspect(c, a)
    key = digest([scope["group"], scope["case"]])
    if "approve" not in a:
        return dict(scope=scope, approve=digest(scope), existing=c.get("execution_trial", key), executed=False)
    require(a["approve"] == digest(scope), "approval_changed")
    idle(c)
    require(not c.get("execution_trial", key), "duplicate_case")
    entries = [r for r in c.all("execution_trial") if r["group"] == scope["group"]]
    require(len(entries) < 64 and all(r["state"] == "complete" for r in entries), "study_closed")
    start = time.monotonic()
    deadline = start + scope["seconds"]
    record = dict(scope, state="running", started=now(), observations=[])
    saved = c.put("execution_trial", key, record, 0)
    # Complete or interrupted, the request consumes this case. Never replay an uncertain dispatch.
    c.commit()
    first = secrets.randbelow(2)
    rows = []
    boots = set()
    try:
        for repeat in range(2):
            row = dict(case=scope["case"], repeat=repeat, instrument="offline_execution", held_out=False)
            for side in (first ^ repeat, 1 ^ first ^ repeat):
                idle(c)
                execution.current(c, choice)
                provider = scope["providers"][side]
                limit = scope["per_command"]
                require(time.monotonic() < deadline, "budget_exhausted")
                path = c.home / "artifacts" / scope["artifact"]
                c.unlock()
                try:
                    test = execution.run(c, {"execution": choice}, path, p["policy"], cmd,
                                         study=dict(provider=provider, deadline=min(deadline, time.monotonic() + limit)))
                finally:
                    c.lock()
                seen = test["execution"]
                record["observations"].append(dict(seen, state=test["state"], repeat=repeat))
                require(confirmed(test, cmd) and seen["artifact"] == scope["artifact"]
                        and prior["adapter"] == test["adapter"] and prior["test_digest"] == test["test_digest"]
                        and test["controls"] == prior["controls"], "regression")
                if "guest" in seen:
                    for field in ("boot", "daemon"):
                        ident = seen["guest"][field]
                        require(ident not in boots, "unclean_guest")
                        boots.add(ident)
                row[("old", "new")[side]] = dict(accepted=True, regression=False, guardrails=True,
                    inputs=scope["case"], budget=limit, attempts=[seen["elapsed"]])
            rows.append(row)
        idle(c)
        require(inspect(c, a)[0] == scope and time.monotonic() <= deadline, "superseded")
        record.update(state="complete", rows=rows)
    except (Error, OSError, ValueError) as exc:
        record.update(state="stopped", reason=getattr(exc, "code", "unconfirmed"))
    record["elapsed"] = time.monotonic()-start
    result = c.put("execution_trial", key, record, saved["rev"])
    shadow = c.put("execution_study", scope["group"], rank(c, scope["group"]))
    return dict(trial=result, shadow=shadow)


def rank(c, group):
    cases = [r for r in c.all("execution_trial") if r["group"] == group]
    require(cases, "missing")
    verdict = dict(group=group, live=False, held_out=False, preferred=None, metric="worker_seconds_per_accepted_check")
    if any(r["state"] != "complete" for r in cases):
        return dict(verdict, verdict="blocked")
    rows = [row for case in cases for row in case["rows"]]
    score = economy_learn.replay_score(c, rows)
    if score["verdict"] == "accepted":
        verdict["preferred"] = cases[0]["providers"][1]
    return dict(verdict, **score)
