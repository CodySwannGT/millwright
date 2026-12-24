"""Link acceptance to named observations. Comparisons consume receipts, never run code."""
import sys
from collections import Counter, defaultdict

import intent
from core import Error, digest, require, safe


def inventory(p, t):
    """Only names in the applicable protected configuration, never commands or private logs."""
    policy = p["policy"]
    available = {}
    for check in policy.get("checks", []):
        if intent.applicable(policy, t, check):
            names = check.get("cases")
            if (check["id"] in available or not isinstance(names, list)
                    or not all(isinstance(n, str) and n.strip() for n in names)):
                names = []
            available[check["id"]] = names
    if policy.get("product"):
        available["product"] = ["test_slot", "test_order"]
    return available


def pin(test, check, plan, policy, files):
    """For opted-in checks only, bind every input other than the declared implementation files."""
    paths = check.get("compare_paths")
    if "compare_paths" not in check:
        return
    require(isinstance(paths, list) and paths and all(
        isinstance(path, str) and "/" in path and path.partition("/")[0] in plan["pins"]
        and not set(path.split("/")).intersection({"", ".", ".."}) for path in paths
    ), "invalid_comparison_paths")
    subject = set(paths)
    selected, fixed = {}, {}
    for name, (mode, content) in files.items():
        targets = selected if name in subject else fixed
        targets[name] = [mode, digest(content)]
    test["comparison"] = dict(
        subject=digest(selected),
        context=digest([fixed, check, policy, plan["image"], plan["inputs"], plan["controls"], sys.version]),
    )


def single(run, name):
    matches = [test for test in run.get("tests", []) if test["rule"] == name]
    return matches[0] if len(matches) == 1 else {}


def selectors(test):
    """Keep only unambiguous, registered selectors within this check."""
    expected = Counter(test.get("expected", []))
    matches = {}
    for identity in test.get("case_results", {}):
        key = identity
        while key:
            if expected[key] == 1:
                matches[key] = None if key in matches else identity
            if test.get("adapter") != "unittest":
                break
            key = key.partition(".")[2]
    return matches


def observe(run, link):
    """Retain only explicitly linked observations. Never return discovered names or logs."""
    rule = link["check"]
    test = single(run, rule)
    results = test.get("case_results", {})
    passed = Counter(test.get("passed_cases", []))
    matches = selectors(test)
    counts = Counter(matches.get(name) for name in link["cases"])
    controls = defaultdict(list)
    for control in test.get("controls", []):
        controls[control["case"]].append(control)
    items = []
    for name in link["cases"]:
        case = matches.get(name)
        if counts[case] > 1:
            case = None
        state = results.get(case, "unknown")
        if state == "passed" and test.get("state") == "passed" and passed[case] != 1:
            state = "unknown"
        control = controls[case][0] if len(controls[case]) == 1 else {}
        outcome = control.get("outcome")
        if (outcome not in ("detected", "not_exercised", "survived", "runtime_error")
                or (outcome == "detected" and (type(control.get("hits")) is not int or control["hits"] < 1))):
            outcome = "unknown"
        items.append(dict(check=rule, case=name, state=state, mutation=outcome, regression="unknown"))
        if test.get("cached"):
            items[-1].update(cached=True, reused_from=test["reused_from"])
    return items


def comparable(old, new):
    if old.get("cached") or new.get("cached"):
        return "cached_observation"
    if not old.get("comparison") or not new.get("comparison"):
        return "inputs_unrecorded"
    a, b = old["comparison"], new["comparison"]
    if a["context"] != b["context"] or old.get("adapter") != new.get("adapter"):
        return "inputs_changed"
    if a["subject"] == b["subject"]:
        return "same_implementation"
    if new.get("adapter") == "unittest" and (
            not new.get("test_digest") or old.get("test_digest") != new["test_digest"]):
        return "tests_changed"
    before, after = old.get("case_results", {}), new.get("case_results", {})
    if not before or before.keys() != after.keys():
        return "cases_changed"
    if (new["state"] != "passed" or new["rc"] != 0 or set(after.values()) != {"passed"}
            or not set(before.values()) <= {"passed", "failed"}
            or (old["state"], old["rc"]) != (("failed", 1) if "failed" in before.values() else ("passed", 0))):
        return "inconclusive"
    return None


def latest_base(c, project, pins):
    """Pin the latest local measurement. Do not search older runs for a convenient failure."""
    row = c.db.execute(
        "select id from records where kind='check_baseline' and json_extract(data, '$.project')=? "
        "order by rowid desc limit 1", (project["id"],)
    ).fetchone()
    if row:
        base = c.need("check_baseline", row[0])
        if (base.get("verifier") == c.instance and base.get("pins") == pins
                and base.get("policy") == digest(project["policy"]) and base.get("revision") == project["rev"]):
            return row[0]
    return None


def change_blocker(c, project, rows):
    """Avoid assigning a claimed repair before its named failure has been measured."""
    links = [r["link"] for r in rows if r.get("must_change") and "link" in r]
    if not links:
        return None
    import delivery

    try:
        ref = latest_base(c, project, delivery.heads(project))
    except Error:
        return "change_baseline_required"
    if not ref:
        return "change_baseline_required"
    base = c.need("check_baseline", ref)
    for link in links:
        old = single(base, link["check"])
        if not old.get("comparison") or old.get("cached"):
            return "change_baseline_required"
        if (old["state"] != "failed" or old["rc"] != 1
                or not set(old.get("case_results", {}).values()) <= {"passed", "failed"}
                or any(item["state"] != "failed" for item in observe(base, link))):
            return "change_not_reproduced"
    return None


def repaired(c, run, rows):
    """Compare named observations. An explicit claim requires every listed case to improve."""
    ref = run["plan"].get("change_baseline")
    base = c.need("check_baseline", ref) if ref else None
    if base and base["updated"] > run["start"]:
        base = None
    changed = False
    for row in rows:
        required = row.get("must_change")
        cases = row.get("cases")
        if not cases or (changed and not required):
            continue
        name = cases[0]["check"]
        old = single(base, name) if base else {}
        new = single(run, name)
        problem = comparable(old, new) if base else "change_baseline_required"
        if problem:
            if required:
                row["change_problem"] = problem
            continue
        before, after = selectors(old), selectors(new)
        fixed = []
        for case in cases:
            identity = before.get(case["case"])
            if (identity and identity == after.get(case["case"]) and case["state"] == "passed"
                    and old["case_results"][identity] == "failed"):
                fixed.append(case["case"])
        if required:
            if len(fixed) != len(cases):
                row["change_problem"] = "change_not_reproduced"
                continue
            row["change"] = dict(baseline=ref, check=name, cases=fixed)
        elif fixed:
            row["change"] = dict(baseline=ref, check=name, case=fixed[0])
        changed = changed or bool(fixed)
    return changed


def reference(c, ref, p, cand, run):
    """Accept only the actual base or an earlier attempt on this same ticket and base."""
    before = c.get("check_baseline", safe(ref)) or c.get("verification", ref)
    require(before and before["project"] == p["id"], "unknown_reference")
    if before.get("verifier") != c.instance or before.get("updated", 0) > run["start"]:
        return None
    # Completion order breaks ties on controllers with second-resolution clocks.
    kind = "verification" if "candidate" in before else "check_baseline"
    if not c.db.execute(
        "select 1 from records b, records a where b.kind=? and b.id=? "
        "and a.kind='verification' and a.id=? and b.rowid<a.rowid", (kind, ref, run["run"])
    ).fetchone():
        return None
    if "candidate" in before:
        prior = c.need("candidate", before["candidate"])
        if (before["ticket"] != cand["ticket"] or prior["bases"] != cand["bases"]
                or before.get("manifest", {}).get("intent") != run["manifest"]["intent"]
                or before.get("manifest", {}).get("acceptance") != run["manifest"]["acceptance"]):
            return None
    elif before["pins"] != cand["bases"]:
        return None
    return before


def evidence(c, p, t, ref, fingerprint, pins):
    """Scope evidence to the last candidate for the current request, never a revision preview."""
    workspace = c.get("workspace", t.get("attempt") or "", {})
    cid = workspace.get("candidate") or t.get("candidate")
    if not cid:
        return None
    run = c.get("proof", cid, {})
    cand = c.get("candidate", cid, {})
    manifest = run.get("manifest", {})
    if (run.get("verifier") != c.instance or run.get("project") != p["id"]
            or cand.get("ticket") != t["id"] or run.get("ticket") != t["id"]
            or run.get("candidate") != cid or manifest.get("pins") != cand.get("pins")
            or manifest.get("acceptance") != fingerprint or manifest.get("policy") != digest(p["policy"])
            or manifest.get("intent") != pins or run.get("ticket_version") != t.get("version", 0)
            or (t.get("attempt") and cand["attempt"] != t["attempt"])
            or "criteria" not in run.get("review", {})):
        return None
    rows = run["review"]["criteria"]
    result = dict(candidate=cid, run=run["run"], state=run["state"], criteria=rows)
    if any(item.get("cases") for item in rows):
        result.update(scope="named_cases_only",
                      limits="Results cover the named examples only. Other inputs remain unverified by these cases.")
    if ref is None:
        return result
    before = reference(c, ref, p, cand, run)
    result["baseline"] = ref
    reasons = {}
    prior_cases = {}
    for row in rows:
        for item in row.get("cases", []):
            name = item["check"]
            if name not in reasons:
                previous = single(before, name) if before else {}
                reasons[name] = comparable(previous, single(run, name)) if before else "wrong_revision"
                prior_cases[name] = {key: previous["case_results"].get(full)
                                     for key, full in selectors(previous).items()}
                if not reasons[name] and not run.get("passed"):
                    reasons[name] = "inconclusive"
            if reasons[name] or item["state"] != "passed":
                item["reason"] = reasons[name] or "inconclusive"
                continue
            prior = prior_cases[name].get(item["case"])
            item["regression"] = {"failed": "fail_to_pass", "passed": "pass_to_pass"}.get(prior, "unknown")
    return result
