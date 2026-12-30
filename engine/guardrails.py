"""Project guardrails. Read the indexed sources and independently recorded checks only."""
from collections import Counter, defaultdict
import json
import subprocess

from core import Error, digest, require, safe
from operations import GUARDRAILS as OPS
from guardrail_history import breakages
import guardrail_inventory as inventory
import quality


# A rule proves only its own property on inputs that checker handles.
_RULES = {
    "syntax": {"py.syntax", "rb.syntax", "ui.syntax"},
    "accessibility": {"ui.icon-label"},
    "style": {"ui.raw-color"},
    "structure": {"py.mutable-default", "py.silent-exception", "ui.view-hook", "ui.nested-component",
                  "ui.native-boundary", "ui.fixture-import", "rb.direct-write"},
    "static_analysis": {"py.dynamic-shell", "py.sql-value", "rb.dynamic-send", "rb.sql-value",
                        "rb.unfiltered-params", "rb.unscoped-skip"},
    "traceability": {"ui.suppression", "py.suppression", "rb.suppression"},
}
# A repository index cannot exclude independent operational or external checks.
_EXTERNAL = {"external_review", "monitoring", "recovery"}
_RISK = {
    "money": {"tests", "effectiveness", "journeys", "recovery", "monitoring", "types"},
    "identity": {"tests", "effectiveness", "credentials", "static_analysis", "journeys"},
    "personal_data": {"credentials", "static_analysis", "tests", "recovery"},
    "public": {"journeys", "accessibility", "performance", "monitoring", "dependencies"},
    "storage": {"recovery", "tests", "effectiveness", "monitoring"},
}


def _scope(c, p):
    import delivery

    idx = c.get("index", p["id"], {})
    intake = c.get("quality_intake", p["id"], {})
    pins = idx.get("sources")
    if not pins or not idx.get("readiness"):
        return "unknown", {}, None
    try:
        if pins != intake.get("pins") or pins != delivery.heads(p):
            return "stale", {}, None
        data = json.loads(c.read(idx["readiness"]))
        records = data.get("guardrails")
        if not isinstance(records, dict) or not records:
            return "unknown", {}, None
        parser = inventory.parser()
        if any(r["schema"] != inventory.SCHEMA or r["parser"] != parser for r in records.values()):
            return "stale", {}, None
        if {n: r["revision"] for n, r in records.items()} != pins:
            return "stale", {}, None
    except (Error, KeyError, TypeError, OSError, ValueError, subprocess.TimeoutExpired):
        return "unknown", {}, None
    return ("partial" if p.get("gaps") else "current"), records, data.get("guardrail_changes")


def _controls(c, p, pins, plan):
    """Hold the same baseline, evaluator, policy, report and project scope as a quality scan."""
    try:
        baseline = c.need("quality_baseline", p["id"])
        scan = c.need("quality_scan", baseline["scan"])
        if (scan["pins"] != pins or scan["project"] != p["id"] or baseline["project"] != p["id"]
                or not plan["evaluator"] or scan["id"] != baseline["scan"]):
            return {}
        if not all(scan[k] == baseline[k] == plan[k] for k in ("policy", "evaluator")):
            return {}
        data = json.loads(c.read(scan["report"]))
        if data["controls"] != plan or set(data["proofs"]) != set(plan["packs"]):
            return {}
        return {name: dict(report=scan["report"], cases=proof["cases"], seconds=scan["seconds"].get(name))
                for name, proof in data["proofs"].items() if proof.get("passed") is True}
    except (Error, OSError, KeyError, TypeError, ValueError):
        return {}


def _quality(c, p, pins, records):
    q = p["policy"].get("quality", {})
    plan = quality.plan(p, read_only=True)
    if not plan["packs"]:
        return
    proofs = _controls(c, p, pins, plan)
    portfolio = quality.portfolio(c, p)
    same = all(portfolio[key] == plan[key] for key in ("policy", "evaluator"))
    metrics = {r["rule"]: r for r in portfolio["rules"]} if same else {}
    for rule, pack in sorted(quality._owners(q).items()):
        prop = next((k for k, rules in _RULES.items() if rule in rules), "custom")
        native = pack.startswith("native:")
        field = "native" if native else "languages"
        key = digest(q["native"][pack[7:]]) if native else pack
        applicable = sorted(repo for repo, item in records.items() if key in item[field])
        proof = proofs.get(pack, {})
        cases = [case for case in proof.get("cases", []) if case["rule"] == rule]
        passed = (len(cases) == 1 and cases[0].get("clean") is cases[0].get("detected") is True
                  and cases[0]["good"] != cases[0]["bad"])
        protected = quality._protected(rule, plan)
        level = (q["native"][pack[7:]]["cases"][rule]["severity"] if native else quality.packs.RULES[rule][0])
        blocking = protected or (level == "error" and rule not in plan["advisory"] + plan["shadow"])
        row = metrics.get(rule, {})
        usage = {k: row.get(k) for k in ("observation", "cases", "findings", "ungraded", "defects",
                                         "review_seconds", "saved_seconds", "holdout_firings", "verdict")}
        # No graded firing is not evidence of a zero error rate.
        graded = (row.get("findings") or 0) - (row.get("ungraded") or 0)
        usage["false_positives"] = row.get("false_positives") if graded else None
        yield prop, dict(stage="verification", rule=digest(rule) if native else rule,
                         tool="native" if native else pack, control="paired" if passed else "unknown",
                         report=proof.get("report"), repositories=applicable,
                         pack_seconds=proof.get("seconds"), history=usage,
                         authority="blocking" if blocking else "advisory",
                         scope="registered_inputs" if native else "all_findings" if protected else "new_findings")


def _tests(c, p, pins):
    """Prefer the latest matching independent baseline, including inconclusive controls."""
    import assurance
    import delivery_baseline
    import delivery_cases
    import intent

    checks = assurance.local_checks(p["policy"])
    if not checks:
        return
    settings = assurance.settings_of(c, p)
    baseline, measured = {}, False
    try:
        ref = delivery_cases.latest_base(c, p, pins)
        if ref:
            baseline = c.need("check_baseline", ref)
            delivery_baseline.checked(c, p, pins, ref)
            measured = True
    except (Error, KeyError, OSError, ValueError, subprocess.TimeoutExpired):
        pass
    for name, spec in sorted(checks.items()):
        authority = "blocking"
        if assurance.stored(c, p) and not settings:
            authority = "unconfirmed"
        elif (settings or {}).get("placement", {}).get(name, {}).get("mode", "blocking") != "blocking":
            authority = "deferred"
        elif intent.check_rules(spec) and spec.get("applies_to") and name not in p["policy"].get("required", []):
            authority = "conditional"
        names = spec.get("cases", [])
        match = delivery_cases.single(baseline, name)
        observed = []
        if names and match and not match.get("cached"):
            try:
                c.read(match["log_ref"])
                observed = delivery_cases.observe(baseline, dict(check=name, cases=names))
            except (Error, KeyError, OSError, ValueError):
                pass
        outcomes = Counter(row["mutation"] for row in observed)
        ok = (measured and observed and len(observed) == len(set(names)) and outcomes["detected"] == len(names)
              and all(row["state"] == "passed" for row in observed))
        result = ("paired" if ok else "missed" if outcomes["survived"] else "unknown")
        source = dict(stage="verification", tool="registered_check", rule=digest(name),
                      report=baseline.get("id"), authority=authority, control=result,
                      required=len(names), observed=dict(outcomes),
                      seconds=match.get("elapsed") if observed else None)
        yield "tests" if names else "custom", source
        if names:
            yield "effectiveness", source


def _proposal(project, prop, state, reason, signals, history):
    """Return a suggestion only. No ticket creation, policy transition or approval."""
    if history:
        priority = 3
    elif reason or signals:
        priority = 2
    elif prop in ("tests", "effectiveness") and state != "present":
        priority = 1
    else:
        return
    label = prop.replace("_", " ")
    value = ("Reproduce a recorded escape and check the previous passing release." if history else
             "Detect a wrong result that survived a planted fault." if reason == "missed_control" else
             "Show whether a drop in coverage would actually block this change." if reason == "zero_floor" else
             f"Establish which changes {label} can stop before delivery.")
    if signals:
        value += " Review the " + ", ".join(s.replace("_", " ") for s in signals) + " evidence first."
    verify = ("Reject the bad change and accept its fix. Check unrelated clean revisions. "
              "Measure execution and review time separately before choosing placement.")
    key = digest(["guardrail", project, prop])
    ticket = dict(project=project, dedup=key, title="Evaluate " + label + " on project changes",
                  value=value, acceptance=[verify], authorized=False)
    return dict(id=key, property=prop, priority=priority, signals=signals, ticket=ticket,
                reason=reason or ("recorded_escape" if history else "exposure" if signals else "missing_evidence"),
                cost=dict(implementation_seconds=None, recurring_seconds=None, cash=None), approval="required")


def summarize(project, state, records, verified, mission_hints, history, changes=None):
    current = state == "current"
    partial = not current or any(item["unresolved"] for item in records.values())
    sources = defaultdict(list)
    counts, weak, zero = Counter(), Counter(), Counter()
    hints = set(mission_hints)
    for repo, row in sorted(records.items()):
        counts.update(row["counts"])
        weak.update(row["weak"])
        zero.update(row["zero_floors"])
        hints.update(row["hints"])
        for prop, items in row["sources"].items():
            sources[prop].extend(dict(i, repository=repo) for i in items[:inventory.LIMIT - len(sources[prop])])
    attested = defaultdict(list)
    for prop, item in verified:
        attested[prop].append(item)
    changed = {r["property"]: r["change"] for r in (changes or {}).get("observations", [])}
    proposals, properties = [], {}
    for prop in sorted(set(inventory.TOOLS) | set(_RULES)):
        proof = sorted(attested[prop], key=lambda r: r["control"] != "missed")
        confirmed = [entry for entry in proof if entry["authority"] == "blocking" and entry["control"] == "paired"
                     and entry.get("repositories", True)]
        missed = any(entry["control"] == "missed" for entry in proof)
        reason = "missed_control" if missed else "zero_floor" if zero[prop] else None
        status = ("present" if confirmed and current and not reason else "weak" if counts[prop] or proof
                  else "unknown" if partial or prop in _EXTERNAL else "absent")
        properties[prop] = dict(state=status, sources=sources[prop], declarations=counts[prop],
                                controls=proof[:inventory.LIMIT], control_count=len(proof),
                                verified=len(confirmed) if current else 0,
                                exceptions=weak[prop], zero_floors=zero[prop])
        signals = sorted(k for k in hints if prop in _RISK[k])
        if current and (status != "present" or prop in history):
            suggestion = _proposal(project, prop, status, reason or changed.get(prop), signals, prop in history)
            if suggestion:
                proposals.append(suggestion)
    return dict(properties=properties, proposals=sorted(proposals, key=lambda p: (-p["priority"], p["property"])),
                risks=sorted(hints), incomplete=partial)


def report(c, p):
    state, records, changes = _scope(c, p)
    pins = {n: row["revision"] for n, row in records.items()}
    verified = []
    if state == "current":
        verified.extend(_quality(c, p, pins, records))
        verified.extend(_tests(c, p, pins))
    hints = set()
    for mission in c.all("mission"):
        if mission["project"] == p["id"] and mission["active"]:
            hints.update(inventory.hints(mission["title"]))
    history = breakages(c, p["id"])
    active = [row for row in history["escapes"] if row["state"] == "open" and row["boundary"]]
    result = summarize(p["id"], state, records, verified, hints, {"tests"} if active else set(), changes)
    for proposal in result["proposals"]:
        if proposal["property"] == "tests" and active:
            proposal["incidents"] = [row["incident"] for row in active]
    return dict(schema=1, project=p["id"], index=state, pins=pins, advisory=True,
                history=history, changes=changes, **result)


def handle(c, op, a):
    require(c.role == "owner", "denied")
    require(set(a) == {"project"}, "invalid_scope")
    return report(c, c.need("project", safe(a["project"])))
