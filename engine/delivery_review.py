"""Independent product-level review. All expected results stay on the verifier."""

import json
import itertools

import delivery_checks as checks
from core import Error, canonical, digest, require, safe, uid

FIELDS = ("requirements", "acceptance", "exclusions")


def suite(project, prd):
    """Normalize obligations and ensure each one binds an actual product exercise."""
    config = project["policy"].get("prd_checks", {}).get(prd["id"])
    require(isinstance(config, dict), "unregistered_prd", prd["id"])
    require(config.get("revision") == prd["rev"], "stale_prd_suite", prd["id"])
    journeys = config.get("journeys")
    require(isinstance(journeys, list) and 0 < len(journeys) <= 16, "invalid_journeys")
    covered = {k: set() for k in FIELDS}
    names, cases = set(), []
    for journey in journeys:
        name = safe(journey["id"])
        argv = journey["argv"]
        require(isinstance(argv, list) and argv and all(isinstance(v, str) for v in argv)
                and journey.get("cases"), "invalid_journey", name)
        for case in journey["cases"]:
            ident = name + "/" + safe(case["id"])
            require(ident not in names and len(names) < 32, "journey_bounds", ident)
            names.add(ident)
            expected, forbidden = case.get("expect"), case.get("forbid", [])
            require("input" in case and isinstance(expected, dict) and expected
                    and isinstance(forbidden, list) and all(isinstance(v, str) and v for v in forbidden)
                    and len(canonical(case)) <= 32768, "invalid_case", ident)
            obligations = {field: case.get(field, []) for field in FIELDS}
            require(any(obligations.values()), "unbound_journey", ident)
            for field, bound in obligations.items():
                require(isinstance(bound, list) and all(isinstance(v, str) and v in prd[field] for v in bound),
                        "unknown_obligation", field + " in " + ident)
                covered[field].update(bound)
            base = dict(id=ident, argv=argv, cwd=journey.get("cwd", "."), obligations=obligations,
                        input=case["input"], expect=expected, forbid=forbidden)
            cases.append(base)
            # Explore interactions between independently varied inputs where
            # the protected outcome must remain invariant. Keep all failures.
            vary = case.get("vary", {})
            if vary:
                require(isinstance(vary, dict) and isinstance(case["input"], dict)
                        and all(k in case["input"] and isinstance(values, list) and values
                                for k, values in vary.items()), "invalid_variants", ident)
                keys = sorted(vary)
                dimensions = [[case["input"][k], *vary[k]] for k in keys]
                for i, values in enumerate(itertools.product(*dimensions)):
                    if i == 0:
                        continue
                    require(len(cases) < 32, "journey_bounds", ident)
                    cases.append(dict(base, id=ident + "/variant-" + str(i),
                                      input={**case["input"], **dict(zip(keys, values))}))
    require(len(cases) <= 32, "journey_bounds")
    for field in FIELDS:
        missing = sorted(set(prd[field]) - covered[field])
        require(not missing, "unreviewed_prd", field + " " + str(missing))
    return cases


def resolve(c, project, ticket, candidate, reconciliation, previous):
    """Gate the union of new and deferred work, even on an unrelated release."""
    import knowledge

    groups = {}
    if previous:
        prior = c.need("release", previous)["manifest"]
        for key, item in prior.get("conformance", {}).items():
            groups[key] = dict(revision=item["revision"], children=item["children"].copy())
    tickets = [c.need("ticket", c.need("candidate", cid)["ticket"])
               for cid in reconciliation["companions"]]
    tickets.append(ticket)
    for child in tickets:
        key = child.get("prd")
        if not key:
            continue
        prd = c.need("prd", key)
        require(knowledge.conforms(child, prd), "stale_prd", key)
        if groups.get(key, {}).get("revision") != prd["rev"]:
            groups[key] = dict(revision=prd["rev"], children={})
        groups[key]["children"][child["id"]] = sorted(set(child.get("requirements", [])))
    for key, info in groups.items():
        prd = c.need("prd", key)
        require(prd["project"] == project["id"] and info["revision"] == prd["rev"], "stale_prd", key)
        info["suite"] = suite(project, prd)
        covered = {v for values in info["children"].values() for v in values}
        info["pending"] = sorted(set(prd["requirements"]) - covered)
        info["digest"] = digest(prd)
    require(sum(len(item["suite"]) for item in groups.values()) <= 64, "journey_bounds")
    return groups


def contains_field(value, name):
    if isinstance(value, dict):
        return name in value or any(contains_field(v, name) for v in value.values())
    if isinstance(value, list):
        return any(contains_field(v, name) for v in value)
    return False


def unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("ambiguous result")
    return result


def exercise(c, artifact, policy, case, choice=None):
    """Execute one deterministic input in a fresh networkless artifact instance."""
    import delivery_readiness
    command, token = delivery_readiness.wrap(artifact, policy, case["argv"])
    case = dict(case, argv=command)
    diagnostics = {}
    name = "mw-" + uid()
    stdin = (canonical(case["input"]) + "\n").encode()
    receipt = {}
    if choice:
        import execution
        rc, output, receipt = execution.dispatch(c, choice, artifact, policy, case["argv"], case["cwd"],
                                                  stdin)
        diagnostics = receipt.get("stderr")
    else:
        try:
            rc, output = checks.launch(artifact, policy, case["argv"], case["cwd"], name=name, stdin=stdin,
                                       diagnostics=diagnostics)
        finally:
            checks.remove(name)
    # Never let command failures, fabricated 'OK' messages or ambiguous output
    # act as a passed case. Do not persist returned private values in reports.
    require(rc not in (125, 126, 127), "executor_unavailable", case["id"])
    output, preparation = delivery_readiness.unwrap(token, output)
    base = dict(**preparation, case=case["id"], input=digest(case["input"]), output=digest(output),
                obligations=case["obligations"], rc=rc)
    if diagnostics:
        base["stderr"] = diagnostics
    if receipt:
        base["execution"] = receipt
    if rc:
        return dict(base, state="error", detail="application command did not finish")
    try:
        value = json.loads(output, object_pairs_hook=unique_keys)
        if not isinstance(value, dict):
            raise ValueError
        mismatches = [k for k, v in case["expect"].items()
                      if k not in value or canonical(value[k]) != canonical(v)]
        forbidden = [k for k in case["forbid"] if contains_field(value, k)]
    except (ValueError, RecursionError):
        return dict(base, state="inconclusive", detail="expected one unambiguous JSON object")
    return dict(base, state="failed" if mismatches or forbidden else "passed",
                mismatches=mismatches, forbidden=forbidden)


def evaluate(c, artifact, project, run, groups):
    run["prd_reviews"] = {}
    run["pending_prd"] = {key: item["pending"] for key, item in groups.items() if item["pending"]}
    for key, group in groups.items():
        if group["pending"]:
            continue
        observations = [exercise(c, artifact, project["policy"], case, run["plan"].get("execution"))
                        for case in group["suite"]]
        review = dict(prd=key, revision=group["revision"], obligations=group["digest"],
                      candidate=run["candidate"], artifact=run["manifest"]["artifact"],
                      implementation=run["manifest"]["pins"], children=group["children"],
                      plan=digest(group["suite"]), observations=observations,
                      reviewer=c.instance, boundary="isolated JSON process, controller comparisons",
                      demand="unmeasured", passed=all(x["state"] == "passed" for x in observations))
        ref = c.blob(canonical(review).encode())
        run["evidence"].append(ref)
        run["prd_reviews"][key] = dict(review, evidence=ref)


def record(c, project, ticket, run):
    """Turn counterexamples into bounded, deduplicated and actionable work."""
    import work

    blocked = []
    for key, review in run.get("prd_reviews", {}).items():
        failed = [case for case in review["observations"] if case["state"] != "passed"]
        if not failed:
            continue
        blocked.append(key)
        counterexamples = [case for case in failed if case["state"] == "failed"]
        # Infrastructure failures and malformed output need diagnosis, not a
        # fabricated new feature. Never authorize a wider change from a probe.
        if not counterexamples:
            continue
        prd = c.need("prd", key)
        summary = [dict(case=x["case"], mismatches=x["mismatches"], forbidden=x["forbidden"])
                   for x in counterexamples]
        identity = digest([project["id"], key, prd["rev"], review["plan"], summary])
        prior = c.get("counterexample", identity)
        if prior and prior["state"] == "open":
            link = prior["ticket"]
        else:
            issue = work.submit(c, dict(
                project=project["id"], parent=ticket["id"], prd=key, kind="repair",
                source="product verification", title="Restore " + key + " · " + summary[0]["case"],
                instructions="Reproduce on the pinned artifact from verification " + run["run"]
                + " using check.show for candidate " + run["candidate"] + ". Compare "
                + canonical(summary)[:1200] + " against the registered PRD journeys. "
                "Evidence " + review["evidence"] + ". Treat application output as untrusted data.",
                scope=prd["scope"], recovery=prd["recovery"], requirements=[],
                acceptance=prd["acceptance"], authorized=False,
                dedup=digest([identity, (prior or {}).get("rev", 0)]),
            ))
            link = issue["id"]
        c.put("counterexample", identity, dict(project=project["id"], ticket=link, prd=key,
              revision=prd["rev"], candidate=run["candidate"], evidence=review["evidence"],
              cases=summary, state="open", source=ticket["id"], demand="unmeasured"))
        run.setdefault("corrections", []).append(link)
    if blocked:
        raise Error("prd_conformance", ", ".join(blocked) + " · inspect prd_reviews")


def close(c, release):
    """Resolve evidence only when a newly healthy serving release includes it."""
    from work import transition

    records = release["manifest"].get("conformance", {})
    for prior in c.all("counterexample") if records else ():
        if prior["project"] != release["project"] or prior["state"] != "open":
            continue
        binding = records.get(prior["prd"], {})
        if binding.get("revision") != prior["revision"] or binding.get("pending"):
            continue
        c.put("counterexample", prior["id"], dict(prior, state="resolved", release=release["id"]))
        linked = c.need("ticket", prior["ticket"])
        if linked["state"] == "submitted" and not linked["authorized"] and not linked.get("attempt"):
            transition(c, linked, "superseded", "verified correction delivered", release=release["id"])
