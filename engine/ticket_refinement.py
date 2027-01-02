"""Resolve what would disprove a ticket's claims. Never execute ticket-supplied commands."""

import re
from collections import Counter
from subprocess import TimeoutExpired

import delivery_cases
import scopes
import ticket_investigation
from core import Error, canonical, digest, require

RELEASE = "Verify the pinned sources and read back the signed release"


def validate(t):
    """Reject ambiguous shapes. Leave missing project evidence open for refinement."""
    bindings = t.get("verification", {})
    require(isinstance(bindings, dict) and bindings.keys() <= set(t["acceptance"])
            and len(canonical(bindings)) <= 65536, "invalid_verification")
    for binding in bindings.values():
        if isinstance(binding, list):
            require(binding and all(isinstance(v, str) and v.strip() for v in binding)
                    and len(set(binding)) == len(binding), "invalid_verification")
            continue
        if isinstance(binding, dict) and "must_change" in binding:
            require(binding["must_change"] is True and not any(
                t.get(key) for key in ("release_request", "instrument", "consultation")), "invalid_verification")
            binding = {key: value for key, value in binding.items() if key != "must_change"}
        if isinstance(binding, dict) and set(binding) == {"check", "cases"}:
            names = binding["cases"]
            require(isinstance(binding["check"], str) and binding["check"].strip()
                    and isinstance(names, list) and names and all(isinstance(name, str) and name.strip()
                    for name in names) and len(set(names)) == len(names), "invalid_verification")
            continue
        require(isinstance(binding, dict) and len(binding) == 2 and isinstance(binding.get("path"), str),
                "invalid_verification")
        path = binding["path"]
        require("/" in path and not set(path.split("/")).intersection(("", ".", ".."))
                and "\\" not in path and path.isprintable(), "invalid_verification_path")
        op = next(k for k in binding if k != "path")
        v = binding[op]
        require((op == "exists" and v is True)
                or (isinstance(v, str) and (op == "equals" or (op in ("contains", "lacks") and v.strip())
                    or (op == "sha256" and re.fullmatch("[0-9a-f]{64}", v)))), "invalid_verification")


def checks(p, t, inventory):
    policy = p["policy"]
    ids = list(inventory)
    ids.extend(row["id"] for row in policy.get("remote_checks", []))
    if policy.get("product"):
        ids.extend(["product", "browser"])
        if t.get("scenario", "basic") in ("basic", "waitlist", "checkout"):
            ids.append(t.get("scenario", "basic"))
    return set(ids)


def plan(c, p, t, inventory=None):
    """One resolution for admission, agent context, proof cache and final verification."""
    review = p["policy"].get("review", {})
    required = review.get("bindings", {})
    if inventory is None:
        inventory = delivery_cases.inventory(p, t)
    ids = checks(p, t, inventory)
    names = {}
    unresolved, rows = [], []
    if "embedded_refresh" in t:
        import readiness_inventory
        if reason := readiness_inventory.refresh_problem(c, p, t):
            unresolved.append(dict(field="embedded_refresh", reason=reason))
    if p["policy"].get("product") and t.get("scenario", "basic") not in ("basic", "checkout", "waitlist"):
        unresolved.append(dict(field="scenario", reason="unknown_scenario"))
    obligations = []
    for field in ("requirements", "exclusions"):
        for index, claim in enumerate(t.get(field, [])):
            policy = required.get(claim) if isinstance(claim, str) else None
            if policy is None and not review.get("require_bindings"):
                continue
            if not isinstance(policy, list) or not policy:
                unresolved.append(dict(field=field, index=index, reason="policy_binding_required"))
            elif any(not isinstance(rule, str) or rule not in ids for rule in policy):
                unresolved.append(dict(field=field, index=index, reason="check_unavailable"))
            else:
                obligations.extend(policy)
    for index, claim in enumerate(t["acceptance"]):
        row = dict(index=index, checks=[])
        explicit = t.get("verification", {}).get(claim)
        policy = required.get(claim)
        if isinstance(explicit, dict) and explicit.get("must_change"):
            row["must_change"] = True
        if isinstance(policy, list):
            row["checks"].extend(policy)
        if isinstance(explicit, list):
            row["checks"].extend(explicit)
        elif isinstance(explicit, dict) and "cases" in explicit:
            row["checks"].append(explicit["check"])
            row["link"] = explicit
            if explicit["check"] not in names:
                names[explicit["check"]] = Counter(inventory.get(explicit["check"], []))
        elif isinstance(explicit, dict):
            row.update(path=explicit["path"], assertion=digest(explicit),
                       operator=next(k for k in explicit if k not in ("path", "must_change")))
        if policy is None and explicit is None:
            if claim in ids:
                row["checks"].append(claim)
            elif t.get("release_request") and claim == RELEASE:
                row["instrument"] = "pinned_release"
            elif t.get("consultation") and t["role"] == "foreman":
                row["instrument"] = "scoped_advice"
            elif t.get("instrument"):
                row["instrument"] = t["instrument"]
            elif t.get("prd"):
                prd = c.need("prd", t["prd"])
                suite = p["policy"].get("prd_checks", {}).get(t["prd"], {})
                if (claim in prd["acceptance"] and suite.get("revision") == prd["rev"]
                        and any(claim in case.get("acceptance", []) for journey in suite.get("journeys", [])
                                for case in journey.get("cases", []))):
                    row["prd"] = t["prd"]
        repo, _, path = row.get("path", "").partition("/")
        if row["checks"]:
            row["coverage"] = "case" if "link" in row else "check"
        if not claim.strip():
            problem = "empty_criterion"
        elif review.get("require_bindings") and not policy:
            problem = "policy_binding_required"
        elif policy is not None and (not isinstance(policy, list) or not policy):
            problem = "invalid_policy_binding"
        elif any(not isinstance(rule, str) or rule not in ids for rule in row["checks"]):
            problem = "check_unavailable"
        elif "link" in row and any(names[explicit["check"]][name] != 1 for name in explicit["cases"]):
            problem = "case_unavailable"
        elif "link" in row and row.get("must_change") and not any(
                check["id"] == explicit["check"] and check.get("compare_paths")
                for check in p["policy"].get("checks", [])):
            problem = "comparison_required"
        elif "path" in row and row["path"] in p["policy"].get("omit_private", {}):
            problem = "private_input"
        elif "path" in row and path in p.get("preserved_assets", {}).get(repo, {}):
            problem = "preserved_asset"
        elif "path" in row and (repo not in p["mirrors"] or not scopes.matches(row["path"], t["scope"])):
            problem = "assertion_outside_scope"
        elif row.get("operator") == "exists" and not row["checks"]:
            problem = "presence_only"
        elif not row["checks"] and not any(k in row for k in ("path", "instrument", "prd")):
            problem = "no_verifier"
        else:
            problem = None
        if problem:
            unresolved.append(dict(index=index, reason=problem))
        rows.append(row)
    return dict(criteria=rows, unresolved=unresolved, policy_checks=sorted(set(obligations)))


def fingerprint(t):
    fields = ("title", "tracker_body_hash", "scope", "acceptance", "verification", "requirements",
              "prd_revision", "rules", "instrument")
    if "embedded_refresh" in t:
        fields += ("embedded_refresh",)
    return digest({k: t.get(k) for k in fields})


def matches(files, spec):
    entry = files.get(spec["path"])
    if not entry:
        return False
    data = entry[1]
    return (spec.get("exists") is True or ("equals" in spec and data == spec["equals"].encode())
            or ("contains" in spec and spec["contains"].encode() in data)
            or ("lacks" in spec and spec["lacks"].encode() not in data)
            or ("sha256" in spec and digest(data) == spec["sha256"]))


def nothing_new(c, project, ticket):
    """Whether no work could ever count as a change: every text that should show it is true of today's source, or one that must."""
    import delivery
    import delivery_inputs

    rows = plan(c, project, ticket)["criteria"]
    told = [(r, ticket["verification"][ticket["acceptance"][r["index"]]]) for r in rows if "path" in r]
    if not told:
        return False
    try:
        files = delivery_inputs.source(project, delivery.heads(project), delivery.git, include={spec["path"] for _, spec in told})
    except (Error, OSError, TimeoutExpired, ValueError):
        return False  # It is looked at again when the change is checked.
    true = [r for r, spec in told if matches(files, spec)]
    # A linked example can fail before and pass afterwards. That does not help a text that has to show a change of its own.
    return any(r.get("must_change") for r in true) or len(true) == len(told) and not any("link" in r for r in rows)


def change_blocker(c, project, ticket, rows):
    """Check the pinned base only after the ticket passes authorization and scope."""
    required = [row for row in rows if row.get("must_change")]
    if not required:
        return None

    import delivery
    import delivery_inputs

    links = [r["link"] for r in required if "link" in r]
    specs = [ticket["verification"][ticket["acceptance"][r["index"]]] for r in required if "path" in r]
    try:
        pins = delivery.heads(project)
        if links and (problem := delivery_cases.change_blocker(c, project, pins, links)):
            return problem
        if specs:
            files = delivery_inputs.source(project, pins, delivery.git, include={s["path"] for s in specs})
            if any(matches(files, spec) for spec in specs):
                return "change_already_matched"
    except (Error, OSError, TimeoutExpired, ValueError):
        return "change_source_unavailable"
    return None


def receipts(run, files, ticket, binding, observed):
    """Check the pinned candidate. Store receipts without duplicating file contents."""
    require(not binding["unresolved"], "unverified_acceptance")
    evidence = []
    for row in binding["criteria"]:
        idx = row["index"]
        item = dict(index=idx, checks=row["checks"])
        if not set(item["checks"]) <= set(observed):
            item["missing"] = sorted(set(item["checks"]) - set(observed))
        if "coverage" in row:
            item["coverage"] = row["coverage"]
        if "link" in row:
            item["cases"] = delivery_cases.observe(run, row["link"])
            if any(observation["state"] != "passed" for observation in item["cases"]):
                item["missing"] = sorted(set(item.get("missing", [])) | {row["link"]["check"]})
        if "path" in row:
            spec = ticket["verification"][ticket["acceptance"][idx]]
            require(digest(spec) == row["assertion"], "stale_acceptance")
            item.update(path=row["path"], operator=row["operator"], assertion=row["assertion"],
                        matched=matches(files, spec))
        if "prd" in row:
            group = run.get("prd_reviews", {}).get(row["prd"])
            if group and group["passed"]:
                item["journey"] = group["evidence"]
            elif row["prd"] in run.get("pending_prd", {}):
                item["pending_prd"] = row["prd"]
            else:
                item["missing"] = ["prd_conformance"]
        if "instrument" in row:
            item["instrument"] = row["instrument"]
        evidence.append(item)
    return evidence


def review(c, run, files, ticket, observed, before, authored):
    spec, summary = run["plan"], run["review"]
    summary["criteria"] = receipts(run, files, ticket, spec["acceptance"], observed)
    for item in summary["criteria"]:
        if spec["acceptance"]["criteria"][item["index"]].get("must_change"):
            item["must_change"] = True
        if "path" in item:
            claim = ticket["acceptance"][item["index"]]
            assertion = ticket["verification"][claim]
            # Generated release metadata must never satisfy an unmet source contract.
            item["matched"] = item["matched"] and matches(authored, assertion)
            if before is not None:
                item["matched_before"] = matches(before, assertion)
            if item.get("must_change") and item.get("matched_before") is not False:
                item["change_problem"] = "already_matched" if before is not None else "missing_base"
    summary["companions"] = {}
    for tid, binding in spec["companions"].items():
        summary["companions"][tid] = receipts(run, files, c.need("ticket", tid), binding, observed)
        summary["unverified"] = sorted(set(summary["unverified"]) | (set(binding["policy_checks"]) - set(observed)))
    if all(r["state"] == "passed" for r in run["tests"]):
        require(not summary["unverified"], "incomplete_coverage")
        for evidence in (summary["criteria"], *summary["companions"].values()):
            require(not any(item.get("missing") for item in evidence), "incomplete_coverage")
            require(not any(item.get("matched") is False for item in evidence), "acceptance_mismatch")
        # A surviving companion is a preservation check. Only the primary
        # assignment must demonstrate a new result on this candidate.
        rows = summary["criteria"]
        needs_change = before is not None and not any(row.get("matched_before") is False for row in rows)
        if needs_change or any(row.get("must_change") and "cases" in row for row in rows):
            changed = delivery_cases.repaired(c, run, rows)
            require(changed or not needs_change, "acceptance_unchanged")
        require(not any(row.get("change_problem") for row in rows), "acceptance_unchanged")


def feedback(c, t):
    """Brief the retry with the last failed observation, never the protected values."""
    if not t.get("candidate"):
        return None
    proof = c.get("proof", t["candidate"])
    if not proof or proof["passed"] or proof["state"] == "running":
        return None
    if proof["state"] == "interrupted":
        # Older controllers retained just the interruption on the candidate.
        return dict(candidate=t["candidate"], run=proof["run"],
                    reason=proof.get("reason", "interrupted"), failures=[])
    run = c.need("verification", proof["run"])
    review = run.get("review", {})
    failures = []
    specific = any(row.get("change_problem") for row in review.get("criteria", []))
    for tid, rows in [(t["id"], review.get("criteria", [])), *review.get("companions", {}).items()]:
        for row in rows:
            if row.get("matched") is False or row.get("missing") or (
                    proof.get("reason") == "acceptance_unchanged" and
                    (row.get("change_problem") if specific else row.get("matched_before"))):
                keys = ("index", "path", "operator", "matched", "matched_before", "missing", "change_problem")
                failures.append(dict(ticket=tid, **{k: row[k] for k in keys if k in row}))
                if len(failures) == 8:
                    break
        if len(failures) == 8:
            break
    return dict(candidate=t["candidate"], run=proof["run"], reason=proof.get("reason"), failures=failures)


def inspect(c, a):
    """Spend the lookup work only when an agent requests refinement."""
    import knowledge
    import work

    require(set(a) <= {"ticket", "project", "changes", "baseline"}, "invalid_refinement")
    t = c.need("ticket", a["ticket"])
    require(a.get("project", t["project"]) == t["project"], "scope")
    p = c.need("project", t["project"])
    changes = a.get("changes", {})
    require(isinstance(changes, dict) and set(changes) <= {"value", "scope", "rules", "acceptance", "verification",
                                                           "dependencies", "risk", "recovery", "instructions",
                                                           "embedded_refresh"},
            "invalid_refinement")
    if changes:
        t = dict(t)
        amend(c, t, changes)
    inventory = delivery_cases.inventory(p, t)
    result = plan(c, p, t, inventory)
    pins = knowledge.pins(c, t)
    admission = work.explain(c, t, preview=True)
    reasons = admission["reasons"]
    investigation = ticket_investigation.current(c, p, t)
    sources = knowledge.search(c, dict(project=p["id"], query=ticket_investigation.query(t, investigation), limit=5))
    history = [dict(id=r["id"], revision=r["rev"], prd=r["prd"], state=r["state"])
               for r in c.all("counterexample") if r["project"] == p["id"]
               and (not t.get("prd") or r["prd"] == t["prd"])][-5:]
    return dict(project=p["id"], ticket=t["id"], revision=t["rev"], source=t["source"],
                external=t.get("external"), tracker_revision=t.get("tracker_revision"),
                investigation=investigation, implementation=dict(ready=admission["eligible"], blockers=reasons,
                    missing_inputs=ticket_investigation.missing_inputs(c, t) if "missing_outcome_input" in reasons else [],
                    preview=bool(changes), worker="local"),
                value=t["value"], dependencies=t["dependencies"], rules=t["rules"], risk=t["risk"],
                budget=t["budget"], recovery=t["recovery"], instructions=t.get("instructions"),
                title=t["title"], acceptance=t["acceptance"], scope=t["scope"], **result, blockers=reasons,
                prior_failure=feedback(c, t), requirements=t.get("requirements", []), exclusions=t.get("exclusions", []),
                applicable_checks=sorted(checks(p, t, inventory)), decision_revisions=pins,
                available_cases=inventory,
                evidence=None if changes else delivery_cases.evidence(c, p, t, a.get("baseline"), fingerprint(t), pins),
                references=[{k: s.get(k) for k in ("repo", "path", "line", "revision")} for s in (*sources["documents"], *sources["sources"])],
                counterexamples=history, grants_execution=False,
                next="ticket.revise" if changes else "refine" if result["unresolved"] or
                any(b.startswith("missing_") or b == "source_changed" for b in reasons) else "explain")


def amend(c, t, changes):
    require(not t["attempt"] and t["state"] not in ("completed", "cancelled", "rejected"), "active_or_complete")
    if t.get("instrument") or t.get("consultation"):
        require(set(changes) <= {"authorized", "priority", "budget"}, "protected")
    if t["state"] in ("integrated", "observing"):
        legacy = t["state"] == "integrated" and "acceptance" not in c.need("proof", t["candidate"])["manifest"]
        require(legacy and set(changes) == {"verification"}, "protected")
    if t.get("release_request"):
        require("scope" not in changes, "protected")
    for key in ("scope", "dependencies", "rules", "acceptance", "profiles"):
        if key in changes:
            require(isinstance(changes[key], list) and all(isinstance(v, str) and v for v in changes[key]),
                    "invalid_" + key)
    if t.get("prd") and "scope" in changes:
        require(scopes.within(changes["scope"], c.need("prd", t["prd"])["scope"]), "scope_creep")
    if "embedded_refresh" in changes:
        # Only a previously proposed refresh may be rebound. Its old authorization
        # cannot travel to a different checkout or a changed renderer.
        target = changes["embedded_refresh"]
        require("embedded_refresh" in t and isinstance(target, dict) and set(target) == {"repository", "binding"}
                and target["repository"] == t["embedded_refresh"]["repository"]
                and isinstance(target["binding"], str) and re.fullmatch("[a-f0-9]{64}", target["binding"]),
                "invalid_embedded_refresh")
        if target != t["embedded_refresh"]:
            require(not changes.get("authorized"), "review_required")
            t["authorized"] = False
    if "acceptance" in changes:
        if "verification" in t:
            t["verification"] = {name: v for name, v in t["verification"].items()
                                 if name in changes["acceptance"] and not t.get("source_changed")}
        t.pop("source_changed", None)
    require(not t.get("review_submission"), "protected")
    if "review_target" in changes or (t.get("review_target") and "scope" in changes):
        from publication import review_target

        proposed = dict(t, **changes)
        review_target(c, proposed, proposed["review_target"])
        if t["tries"]:
            require(proposed["review_target"]["remote"] == t["review_target"]["remote"], "protected")
    t.update(changes)
    if "budget" in changes:
        import economy

        t.update(usual={}, budget=economy.whole(t["budget"]))  # From now on somebody chose it.
    validate(t)
