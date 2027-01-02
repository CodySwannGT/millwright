"""Project-owned quality controls, pinned baselines and evidence-bound retirement."""

from collections import Counter
import json
import re
import shutil
from pathlib import Path
import sys
import time

from core import Error, canonical, digest, require
import project_extend
import quality_git
import quality_learning as learning
import quality_packs as packs
import quality_native as native
from operations import QUALITY as OPS


def evaluator(active):
    here = Path(__file__).parent
    sources = {f.name: digest(f.read_bytes()) for f in here.glob("quality*.*") if f.is_file()}
    for pack, binary in (("react", "node"), ("ruby", "ruby")):
        if pack in active:
            path = shutil.which(binary)
            require(path, "pack_unavailable", binary)
            stat = Path(path).stat()
            sources[binary] = (str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns)
    if "react" in active:
        babel = here.parent / "node_modules/@babel/parser/lib/index.js"
        require(babel.is_file(), "pack_unavailable", "Babel parser")
        sources["babel"] = digest(babel.read_bytes())
    return digest([sources, sys.version])


def _owners(q):
    """Enumerate only configured rules without starting any analyzer."""
    prefixes = {"python": "py.", "react": "ui.", "ruby": "rb."}
    owners = {rule: pack for pack in q.get("packs", []) for rule in packs.RULES
              if rule.startswith(prefixes[pack])}
    for name, adapter in q.get("native", {}).items():
        owners.update({rule: "native:" + name for rule in adapter["cases"]})
    return owners


def _protected(rule, controls):
    return rule.endswith(".syntax") or rule in controls.get("protected", [])


def validate(policy):
    import guidance_delivery
    import ticket_investigation

    import worker_policy
    worker_policy.validate(policy)
    ticket_investigation.validate(policy)
    guidance_delivery.settings(policy)
    entries = policy.get("non_client_entries", {})
    require(isinstance(entries, dict), "invalid_client_inventory")
    for key, review in entries.items():
        require(isinstance(key, str) and key.isprintable() and key.count("/") >= 2
                and all(part not in ("", ".", "..") for part in key.split("/"))
                and key.lower().endswith("/index.html") and isinstance(review, dict)
                and set(review) == {"tree", "reason"} and isinstance(review["tree"], str)
                and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", review["tree"])
                and isinstance(review["reason"], str) and review["reason"].isprintable()
                and review["reason"].strip() and len(review["reason"]) <= 500, "invalid_client_inventory")
    q = policy.get("quality", {})
    require(isinstance(q, dict) and "quality_retired" not in policy, "invalid_quality_policy")
    require(set(q) <= {"packs", "protected", "advisory", "trials", "native", "auto_retire"}, "unknown_quality_option")
    for k in ("packs", "protected", "advisory", "auto_retire"):
        v = q.get(k, [])
        require(
            isinstance(v, list) and all(isinstance(i, str) for i in v) and len(set(v)) == len(v),
            "invalid_quality_policy",
        )
    require(set(q.get("packs", [])) <= set(packs.PACKS), "unsupported_pack")
    require(not set(q.get("protected", [])).intersection(q.get("advisory", [])), "protected_rule")
    require(not any(rule.endswith(".syntax") for rule in q.get("advisory", [])), "protected_rule")
    native.validate(q.get("native", {}), packs.RULES)
    approved = q.get("auto_retire", [])
    require(all(not _protected(rule, q) for rule in approved), "protected_rule")
    require(set(approved) <= _owners(q).keys() and "*" not in approved, "unknown_rule")
    trials = q.get("trials", {})
    require(
        isinstance(trials, dict)
        and set(trials) <= {"required_cases", "min_holdout", "min_review_seconds", "max_loss_upper"},
        "invalid_trial_policy",
    )


def plan(p, *, read_only=False):
    q = p["policy"].get("quality", {})
    active = q.get("packs", []) + ["native:" + n for n in sorted(q.get("native", {}))]
    controls = dict(packs=active, mode="greenfield" if p["managed"] else "brownfield")
    if not active:
        return controls
    policy = digest(
        [{k: v for k, v in p["policy"].items() if k != "quality_retired"}, p.get("quality_revision", 1)]
    )
    try:
        engine = evaluator(active)
    except (Error, OSError) as exc:
        if not read_only or (isinstance(exc, Error) and exc.code != "pack_unavailable"):
            raise
        engine = None
    retired = [
        rule
        for rule, item in p["policy"].get("quality_retired", {}).items()
        if engine and not _protected(rule, q) and (item["policy"], item["evaluator"]) == (policy, engine)
    ]
    return dict(
        controls,
        policy=policy,
        evaluator=engine,
        shadow=sorted(retired),
        protected=q.get("protected", []),
        advisory=q.get("advisory", []),
    )


def ingest(c, p, pins=None, reports=None):
    """Record declarations and design evidence separately from execution authority."""
    from delivery import heads

    pins = pins or heads(p)
    if reports is None:
        reports = {k: quality_git.inspect(root, pins[k], preserved=p.get("preserved_assets", {}).get(k))
                   for k, root in p["mirrors"].items()}
    require({name: item["revision"] for name, item in reports.items()} == pins, "inventory_changed")
    blob = c.blob(canonical(reports).encode())
    summary = {
        k: dict(
            v["summary"],
            design_sources=list(v["design_sources"])[:10],
            agent_sources=dict(list(v["agent_sources"].items())[:12]),
            skipped=len(v["skipped"]),
            guidance=v["guidance"]["summary"],
        )
        for k, v in reports.items()
    }
    controls = plan(p)
    c.put(
        "quality_intake",
        p["id"],
        dict(
            project=p["id"],
            pins=pins,
            report=blob,
            summary=summary,
            controls=controls,
            gaps=project_extend.unread(p),
        ),
    )
    if controls["packs"]:
        # Inventory can describe opaque Git names, but a partial sample
        # cannot establish allowances, scan coverage or learning evidence.
        # Preserve any previous baseline until refresh has a complete tree.
        if any(row["path"] is None for report in reports.values() for row in report["skipped"]):
            return
        from delivery import source

        prior = c.get("quality_baseline", p["id"])
        same = prior and all(prior[k] == controls[k] for k in ("policy", "evaluator"))
        result = scan(c, p, source(p, pins), pins, pins, intake=not same)
        allowances = {} if p["managed"] else result["allowances"]
        if same:
            # A repository that came later brings its own debt, as it would have at the first look: what it had when it
            # joined, or what is there now if it was part of the project all along and could not be read before.
            new = pins.keys() - c.need("quality_scan", prior["scan"])["pins"].keys()
            then = dict(pins, **{name: row["head"] for name, row in p.get("joined", {}).items() if name in new})
            first = result if then == pins else scan(c, p, source(p, then), then, then, intake=True)
            found = json.loads(c.read(first["report"]))["findings"] if new else ()
            brought = Counter(f["fingerprint"] for f in found if f["path"].partition("/")[0] in new)
            allowances = dict((Counter(prior["allowances"]) + brought) & Counter(allowances))
        c.put(
            "quality_baseline",
            p["id"],
            dict(
                project=p["id"],
                scan=result["id"],
                policy=controls["policy"],
                evaluator=controls["evaluator"],
                allowances=allowances,
            ),
        )


def adjudicate(body, findings, controls, prior):
    """Match by multiset, so moving a line preserves its debt and copying it does not."""
    allowances = Counter()
    lines_by_path = {}
    for f in findings:
        if f["path"] not in lines_by_path:
            lines_by_path[f["path"]] = body[f["path"]].splitlines()
        lines = lines_by_path[f["path"]]
        i = f["line"] - 1
        context = lines[i].strip() if 0 <= i < len(lines) else b""
        key = digest([f["path"], f["rule"], f["message"], digest(context)])
        inherited = prior[key] > 0 and f["rule"] not in controls["protected"]
        if f["rule"].endswith(".syntax"):
            inherited = False
        if inherited:
            prior[key] -= 1
        allowances[key] += 1
        f.update(fingerprint=key, inherited=inherited, rerun="quality.scan")
        if _protected(f["rule"], controls):
            f["state"] = "blocking"
        elif f["rule"] in controls["shadow"]:
            f["state"] = "shadow"
        elif inherited:
            f["state"] = "debt"
        elif f["rule"] in controls["advisory"] or f["severity"] == "warning":
            f["state"] = "advisory"
        else:
            f["state"] = "blocking"
    return dict(allowances)


def execute(body, controls, adapters):
    findings, times = [], {}
    for pack in controls["packs"]:
        start = time.perf_counter()
        batch = native.analyze(adapters[pack], body) if pack in adapters else packs.run(pack, body)
        times[pack] = time.perf_counter() - start
        findings.extend(dict(f, pack=pack) for f in batch)
    return findings, times


def scan(c, p, files, pins, bases, *, phase="history", candidate=None, edit=False, intake=False):
    from delivery import source

    controls = plan(p)
    require(controls["packs"], "no_packs")
    require(phase in ("history", "holdout"), "invalid_phase")
    adapters = {"native:" + name: spec for name, spec in p["policy"]["quality"].get("native", {}).items()}
    if edit:
        controls["packs"] = [x for x in controls["packs"] if x not in adapters]
    body = {k: v for k, (_, v) in files.items()}
    prior = Counter()
    if not p["managed"]:
        if intake:
            prior = None
        else:
            baseline = c.need("quality_baseline", p["id"])
            require(all(baseline[k] == controls[k] for k in ("policy", "evaluator")), "refresh_baseline")
            prior = Counter(baseline["allowances"])
            if pins != bases:
                base = {k: b for k, (_, b) in source(p, bases).items()}
                old, _ = execute(base, controls, adapters)
                prior &= Counter(adjudicate(base, old, controls, Counter()))
    findings, times = execute(body, controls, adapters)
    if prior is None:
        prior = Counter(adjudicate(body, findings, controls, Counter()))
    counts = adjudicate(body, findings, controls, prior)
    blocking = [f for f in findings if f["state"] == "blocking"]
    if edit:
        return dict(findings=findings, blocking=blocking, seconds=times, pending=list(adapters))
    proofs = {
        name: native.prove(adapters[name]) if name in adapters else packs.prove(name)
        for name in controls["packs"]
    }
    require(all(r.get("passed") and r["cases"] for r in proofs.values()), "pack_unavailable")
    owners = {ex["rule"]: name for name, test in proofs.items() for ex in test["cases"]}
    require(set(controls["protected"] + controls["advisory"]) <= set(owners), "unknown_rule")
    require(all(owners.get(f["rule"]) == f["pack"] for f in findings), "unproved_rule")
    revision = digest({path: digest(b) for path, b in body.items()})
    case = digest([p["id"], controls["policy"], controls["evaluator"], revision])
    report = c.blob(canonical(dict(findings=findings, proofs=proofs, controls=controls)).encode())
    item = dict(
        project=p["id"],
        revision=revision,
        policy=controls["policy"],
        evaluator=controls["evaluator"],
        candidate=candidate,
        case=case,
        phase=phase,
        seconds=times,
        owners=owners,
        report=report,
        pins=pins,
        blocking=blocking[:40],
        counts=dict(Counter(f["state"] for f in findings)),
    )
    result = c.put("quality_scan", digest([case, c.request, p["id"], candidate, pins]), item, 0)
    seen = {}
    for rule, name in owners.items():
        key = digest([case, rule])
        # Rechecking identical input cannot add samples, move phases or erase labels.
        existing = c.get("quality_case", key)
        if existing:
            seen[rule] = dict(id=key, phase=existing["row"]["phase"], rev=existing["rev"])
            continue
        phase_for_rule = "live" if rule in controls["shadow"] else phase
        row = dict(
            case=case,
            revision=revision,
            policy=controls["policy"],
            evaluator=controls["evaluator"],
            phase=phase_for_rule,
            findings=[f for f in findings if f["rule"] == rule],
            seconds=times[name],
            full_seconds=sum(times.values()),
            defects=None,
        )
        c.put("quality_case", key, dict(project=p["id"], rule=rule, scan=result["id"], row=row), 0)
        seen[rule] = dict(id=key, phase=phase_for_rule, rev=1)
    result["cases"] = seen
    result["allowances"] = counts
    return result


def trial(p, rule, controls=None):
    if controls is None:
        controls = plan(p)
        require(rule in _owners(p["policy"].get("quality", {})), "unknown_rule")
    return dict(
        p["policy"]["quality"].get("trials", {}),
        rule=rule,
        policy=controls["policy"],
        evaluator=controls["evaluator"],
        revision=p.get("quality_revision", 1),
        protected=_protected(rule, controls),
    )


def _groups(c, p, binding, rule=None):
    groups = {}
    for case in c.all("quality_case"):
        if case["project"] != p["id"] or (rule is not None and case["rule"] != rule):
            continue
        row = case["row"]
        if any(row[k] != binding[k] for k in ("policy", "evaluator")):
            continue
        if row.get("covered"):
            other = c.get("quality_case", digest([row["case"], case["covered_by"]]))
            verified = other["row"]["defects"] if other else None
            row = dict(row, covered=sorted(set(row["covered"]) & set(verified or [])))
        groups.setdefault(case["rule"], []).append(row)
    return groups


def samples(c, p, spec):
    rule = spec["rule"]
    return _groups(c, p, spec, rule).get(rule, [])


def _paused(c, p, policy):
    # A restore cancels standing permission for that rule in this policy revision.
    return {x["rule"] for x in c.all("quality_change") if x["project"] == p["id"]
            and x["state"] == "active" and x.get("policy") == policy}


def portfolio(c, p):
    """Project-level read model. Never scan, grade, or activate rules here."""
    q = p["policy"].get("quality", {})
    controls = plan(p, read_only=True)
    policy = controls.get("policy")
    groups = _groups(c, p, controls) if controls.get("evaluator") else {}
    paused = _paused(c, p, policy) if q.get("auto_retire") else set()
    rules = []
    for rule, pack in sorted(_owners(q).items()):
        spec = trial(p, rule, controls)
        rows = groups.get(rule, [])
        result = learning.evaluate(spec, rows)
        if not controls["evaluator"]:
            result = dict(verdict="inconclusive", reason="evaluator_unavailable", metrics={})
        metrics = result["metrics"]
        shadow = rule in controls["shadow"]
        observation = ("unobserved" if not rows or not metrics else "never_fired" if not metrics["findings"]
                       else "ungraded" if metrics["ungraded"] else "graded")
        item = dict(rule=rule, pack=pack, protected=spec["protected"],
                    auto_retire=rule in q.get("auto_retire", []), paused=rule in paused,
                    state="shadow" if shadow else "active", observation=observation,
                    verdict=result["verdict"], reason=result["reason"], proof=result.get("proof"),
                    holdout_firings=metrics.get("holdout", {}).get("firing_cases"),
                    holdout_loss_upper=metrics.get("holdout", {}).get("loss_upper_95"))
        for key in ("cases", "findings", "firing_cases", "ungraded", "defects", "false_positives",
                    "unique_defects", "review_seconds", "saved_seconds"):
            item[key] = metrics.get(key)
        if shadow:
            decision = p["policy"]["quality_retired"][rule]["decision"]
            status = learning.monitor(spec, decision, rows, snapshot=True)
            item.update(decision_proof=decision["proof"], monitor=status["verdict"],
                        monitor_reason=status["reason"])
        rules.append(item)
    summary = dict(rules=len(rules), protected=sum(x["protected"] for x in rules),
                   shadow=sum(x["state"] == "shadow" for x in rules),
                   eligible=sum(x["verdict"] == "retire" and x["state"] == "active" for x in rules),
                   observations=dict(Counter(x["observation"] for x in rules)))
    return dict(project=p["id"], packs=controls["packs"], policy=policy, evaluator=controls.get("evaluator"),
                rules=rules, summary=summary)


def change(c, p, rule, expected, reason, decision=None, *, automatic=False):
    policy = p["policy"].copy()
    retired = dict(policy.get("quality_retired", {}))
    if decision:
        require(rule not in retired, "already_retired")
        require(not _protected(rule, policy["quality"]), "protected_rule")
        retired[rule] = decision
    else:
        require(rule in retired, "not_retired")
        del retired[rule]
    if retired:
        policy["quality_retired"] = retired
    else:
        policy.pop("quality_retired", None)
    updated = c.put("project", p["id"], dict(p, policy=policy), expected)
    intake = c.need("quality_intake", p["id"])
    controls = plan(updated)
    if decision:
        require(rule in controls["shadow"], "stale_scan")
    c.put("quality_intake", p["id"], dict(intake, controls=controls))
    return c.put(
        "quality_change",
        digest([p["id"], rule, c.request]),
        dict(
            project=p["id"],
            rule=rule,
            reason=reason,
            project_revision=updated["rev"],
            policy=controls["policy"],
            automatic=automatic,
            state="shadow" if decision else "active",
            decision=decision["decision"] if decision else None,
        ),
        0,
    )


def _retire(c, p, rule, proof, expected, *, automatic=False):
    """Check the current binding and complete evidence inside the grading transaction."""
    require(c.role == "owner", "denied")
    spec = trial(p, rule)
    result = learning.evaluate(spec, samples(c, p, spec))
    require(result["verdict"] == "retire" and result["proof"] == proof, "insufficient_evidence")
    for key in result["evidence"]:
        case = c.need("quality_case", digest([key, rule]))
        scan = c.need("quality_scan", case["scan"])
        require(scan["case"] == key and scan["project"] == p["id"], "wrong_scan")
        c.read(scan["report"])
    bound = dict(policy=spec["policy"], evaluator=spec["evaluator"], decision=result)
    return change(c, p, rule, expected, result["reason"], bound, automatic=automatic)


def review(c, p, spec, a):
    report = c.need("quality_scan", a["scan"])
    rule = spec["rule"]
    require(report["project"] == p["id"] and rule in report["owners"], "wrong_scan")
    require(all(report[k] == spec[k] for k in ("policy", "evaluator")), "stale_scan")
    case = c.need("quality_case", digest([report["case"], rule]))
    require(isinstance(a.get("reference"), str) and a["reference"].strip(), "missing_reference")
    labels = {k: a[k] for k in ("covered", "escapes", "review_seconds", "without_seconds") if k in a}
    labels.setdefault("covered", [])
    labels.setdefault("escapes", [])
    labels.setdefault("review_seconds", None)
    labels.setdefault("without_seconds", None)
    if labels.get("covered"):
        other = c.need("quality_case", digest([report["case"], a["covered_by"]]))
        require(
            other["rule"] in plan(p)["protected"]
            and other["rule"] != rule
            and set(labels["covered"]) <= set(other["row"]["defects"] or []),
            "unverified_coverage",
        )
    observed = learning.observe(spec, dict(case["row"], defects=a["defects"], **labels))
    observed["reference"] = digest([c.actor, a["reference"], a.get("covered_by")])
    row = c.put(
        "quality_case",
        case["id"],
        dict(case, row=observed, reference=a["reference"], covered_by=a.get("covered_by"), reviewer=c.actor),
        a["expected"],
    )
    for name, active in p["policy"].get("quality_retired", {}).items():
        bound = trial(p, name)
        check = learning.monitor(bound, active["decision"], samples(c, p, bound), snapshot=True)
        if check["verdict"] == "rollback":
            row["restored"] = change(c, p, name, p["rev"], check["reason"])
            p = c.need("project", p["id"])
    if (observed["defects"] is not None and not spec["protected"]
            and rule in p["policy"]["quality"].get("auto_retire", [])
            and rule not in p["policy"].get("quality_retired", {})
            and rule not in _paused(c, p, spec["policy"])):
        decision = learning.evaluate(spec, samples(c, p, spec))
        if decision["verdict"] == "retire":
            row["retired"] = _retire(c, p, rule, decision["proof"], p["rev"], automatic=True)
    return row


def handle(c, op, a):
    require(c.role == "owner", "denied")
    if op == "guidance.selection":
        import guidance_delivery
        return guidance_delivery.inspect(c, a)
    if op == "guidance.audit":
        import guidance
        return guidance.audit(c, a)
    if op == "quality.packs":
        return dict(packs=packs.PACKS, rules=packs.RULES)
    if op == "quality.prove":
        return packs.prove(a["pack"])
    if op == "quality.inventory":
        if "path" in a:
            return quality_git.inspect(a["path"], a.get("ref", "HEAD"))
        return json.loads(c.read(c.need("quality_intake", a["project"])["report"]))
    p = c.need("project", a["project"])
    if op == "quality.scan":
        from delivery import heads, source

        bases = heads(p)
        pins = a.get("pins", bases)
        require(
            set(pins) == set(bases)
            and all(re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha) for sha in pins.values()),
            "invalid_pins",
        )
        return scan(c, p, source(p, pins), pins, bases, phase=a.get("phase", "history"))
    rule = a["rule"]
    if op == "quality.restore":
        return change(c, p, rule, a["expected"], "manual")
    spec = trial(p, rule)
    if op == "quality.review":
        return review(c, p, spec, a)
    if op == "quality.retire":
        return _retire(c, p, rule, a["proof"], a["expected"])
    return learning.evaluate(spec, samples(c, p, spec))
