"""An approved lane names an independently governed project with its own Git and release state."""
import fcntl
import json
import re
import runpy
import subprocess
from pathlib import Path

from core import ROOT, Error, digest, require, safe
import lane_inventory


def readers(root, *, applying=None):
    """Enabling lanes raises the database floor. Both installed slots must support it."""
    if root.parent.name != "versions" and not (root / "bin/millwright").exists():
        return {"source": True}
    prefix = root.parent.parent
    # Use the running controller's verifier, never code from the fallback or a supplied path.
    updater = runpy.run_path(str(ROOT / "scripts/update_host.py"))
    try:
        if applying is not None:
            # The installer owns this lock exclusively while it switches slots.
            # Keep the verified pair fixed through the database commit, including
            # the first adoption's clone and final evidence check.
            require(applying.db.in_transaction, "unlocked")
            guard = applying.transaction_resources.enter_context((prefix / ".lock").open("rb"))
            fcntl.flock(guard, fcntl.LOCK_SH | fcntl.LOCK_NB)
        path = prefix / "install.json"
        raw = path.read_bytes()
        state = json.loads(raw)
        active, previous = state["active"], state["previous"]
        require(active != previous and active == state["healthy"] == state["validated"] == root.name
                and state.get("pinned") is False and "switch" not in state and state["desired"] == active
                and state.get("failure", {}).get("release") not in (active, previous)
                and (prefix / "current").resolve(strict=True) == root, "lane_readers")
        for version in (active, previous):
            require(isinstance(version, str) and re.fullmatch("[0-9a-f]{64}", version), "lane_readers")
            copy = prefix / "versions" / version
            require(copy.resolve(strict=True) == copy, "lane_readers")
            # A signed package may only have been staged. Require the
            # installer's completed local probe for each of the two slots.
            proof = state["validation"][version]
            require(proof["restart"] is True and proof["scheduler"] is True
                    and isinstance(proof["audit"], str) and re.fullmatch("[0-9a-f]{64}", proof["audit"]),
                    "lane_readers")
            receipt = state["attestations"][version]
            signed = updater["verify"](state, bytes.fromhex(receipt["manifest"]), bytes.fromhex(receipt["signature"]))
            require(digest(signed) == digest(state["versions"][version])
                    and signed["sha256"] == version and signed["dirty"] is False
                    and digest(state["keys"][signed["signer"]].encode()) == signed["signer"]
                    and updater["inventory"](copy) == signed["files"], "lane_readers")
            for name, marker in (("lanes", b"# millwright-lanes-v1"),
                                 ("core", b"# millwright-reader-5"),
                                 ("ops", b"# millwright-restore-6"),
                                 ("backup_snapshot", b"# millwright-archive-6")):
                source = copy / "engine" / (name + ".py")
                require(marker in source.read_bytes().splitlines(), "lane_readers")
        require(path.read_bytes() == raw and (prefix / "current").resolve(strict=True) == root, "lane_readers")
        return dict(active=active, previous=previous, recovery="Use one of these verified readers for restore")
    except (KeyError, TypeError, AttributeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError,
            updater["Held"]) as exc:
        raise Error("lane_readers", "Check active, rollback and restore support before enabling lanes") from exc


def preview(c, a, op, **scope):
    approval = digest([c.instance, op, scope])
    if "approve" not in a:
        return dict(applied=False, approve=approval, **scope)
    require(a["approve"] == approval, "approval_changed")
    return None


def expected(a, obj):
    require(type(a.get("expected")) is int and a["expected"] == obj.get("rev", 0), "stale_revision")


def names(value):
    require(isinstance(value, list) and all(isinstance(v, str) and v for v in value)
            and len(value) == len(set(value)), "invalid_lane")
    return value


def adopt(c, a):
    """Assess an optional lane-aware adoption before creating any project.

    Ordinary project.adopt retains its single-branch contract. This operation
    deliberately keeps a project on review when the supplied evidence cannot
    establish a single non-production path.
    """
    import knowledge

    require(set(a) <= {"project", "expected", "settings", "rules", "approve"}, "invalid_lane_adoption")
    name = safe(a["project"])
    expected(a, {})
    require(not c.get("project", name), "exists")
    settings = a["settings"]
    require(isinstance(settings, dict) and set(settings) <=
            {"repos", "branch", "policy", "missions", "issue_ownership", "dependencies"},
            "invalid_lane_adoption")
    settings = {"issue_ownership": "shared", **settings}
    branch = lane_inventory.branch_name(settings.get("branch", "main"))
    repos = settings.get("repos")
    require(isinstance(repos, dict) and repos and all(isinstance(v, str) for v in repos.values()),
            "invalid_lane_adoption")
    paths = {safe(k): knowledge.inspect(v, branch)["path"] for k, v in repos.items()}
    rules = a.get("rules")
    view = lane_inventory.assess(dict(id=name, branch=branch, repos=paths, mirrors=paths, gaps={}), rules)
    policy = settings.get("policy", {})
    require(isinstance(policy, dict), "invalid_lane_adoption")
    reasons = list(view["reasons"])
    if policy.get("remote_target") and "production_review" not in reasons:
        reasons.append("production_review")
    review = dict(project=name, expected=0, inventory=view, settings=digest([settings, paths]),
                  issue_ownership=settings["issue_ownership"],
                  blocked=bool(reasons), reasons=reasons, archive_schema=6, minimum_reader=5,
                  readers=readers(ROOT, applying=c if "approve" in a else None))
    if result := preview(c, a, "adopt", **review):
        return result
    mark = dict(approval=a["approve"], rules=rules, boundary=view["boundary"], observed=view["boundary"],
                reasons=reasons, blocked=bool(reasons), policy=digest(policy))
    return knowledge.adopt(c, "project.adopt", dict(settings, id=name, repos=paths), review=(mark, view))


def record_adoption(c, p, review):
    mark, view = review
    require(not p["gaps"] and lane_inventory.assess(p, mark["rules"]) == view, "lane_sources_changed")
    mark["policy"] = digest(p["policy"])
    p["lane_review"] = mark
    p["lane_branches"] = {k: v["branches"] for k, v in view["repositories"].items()}
    if c.db.execute("pragma user_version").fetchone()[0] < 5:
        c.db.execute("pragma user_version=5")


def inspect(c, p, spec, rules):
    require(set(spec) == {"project", "branch", "checks", "production", "follow"}
            and spec["branch"] == p["branch"] and type(spec["production"]) is bool, "invalid_lane")
    policy = p["policy"]
    checks = names(spec["checks"])
    defined = {s["id"] for s in policy.get("checks", []) + policy.get("remote_checks", [])}
    require(checks and set(checks) <= defined and set(checks) <= set(policy.get("required", [])),
            "lane_checks")
    require(not p.get("preserved_assets") and not p.get("migration"), "lane_review_only")
    previous = p.get("delivery_lane", p.get("lane_review"))
    if previous:
        require(not previous.get("stale") and
                previous.get("observed_rules", previous["rules"]) == rules, "lane_rules_required")
    view = lane_inventory.assess(p, rules)
    require("incomplete_sources" not in view["reasons"], "incomplete_inventory")
    if "production_review" in view["reasons"] or policy.get("remote_target"):
        require(spec["production"], "production_grant_required")
    require(not c.get("deployment", p["id"], {}).get("pending"), "pending_release")
    return dict(revision=p["rev"], policy=digest(policy), branch=p["branch"], boundary=view["boundary"],
                reasons=view["reasons"], rules=rules,
                branches={n: row["branches"] for n, row in view["repositories"].items()},
                heads={n: row["head"] for n, row in view["repositories"].items()})


def configure(c, a):
    require(set(a) <= {"project", "expected", "lanes", "rules", "approve"}, "invalid_lane")
    owner = safe(a["project"])
    current = c.get("lane", owner, {})
    expected(a, current)
    lanes = a.get("lanes")
    rules = a.get("rules", {})
    require(isinstance(lanes, dict) and 1 <= len(lanes) <= 12 and isinstance(rules, dict)
            and rules.keys() <= lanes.keys(), "invalid_lane")
    targets, inputs, branches = {}, {}, set()
    for name, spec in sorted(lanes.items()):
        safe(name)
        require(isinstance(spec, dict) and "project" in spec, "invalid_lane")
        p = c.need("project", safe(spec["project"]))
        old = p.get("delivery_lane")
        require((not old and not current) or
                (current and old and old["project"] == owner and old["lane"] == name), "lane_in_use")
        require(p["id"] not in targets and p["branch"] not in branches, "duplicate_lane")
        require(set(names(spec.get("follow"))) <= lanes.keys() - {name}, "invalid_obligation")
        inputs[name] = inspect(c, p, spec, rules.get(name))
        targets[p["id"]] = p
        branches.add(p["branch"])
    require(owner in targets, "invalid_lane_group")
    if current:
        # A policy change must never drop, rename or retarget an outstanding obligation.
        require(current["lanes"].keys() == lanes.keys() and
                all(current["lanes"][n]["project"] == s["project"] for n, s in lanes.items()), "lane_in_use")
    def source(p):
        return {k: str(Path(path).resolve()) for k, path in p["repos"].items()}
    require(all(source(p) == source(targets[owner]) for p in targets.values()), "lane_source")
    require(not any(t["project"] in targets and (t.get("attempt") or
                    t["state"] in ("integrated", "observing") or t.get("cause") == "deployment_uncertain")
                    for t in c.all("ticket")), "lane_in_flight")
    scope = dict(project=owner, expected=a["expected"], lanes=lanes, inputs=inputs,
                 minimum_reader=5, archive_schema=6,
                 readers=readers(ROOT, applying=c if "approve" in a else None))
    if result := preview(c, a, "configure", **scope):
        return result
    if c.db.execute("pragma user_version").fetchone()[0] < 5:
        c.db.execute("pragma user_version=5")
    group = c.put("lane", owner, dict(scope, approval=a["approve"]), a["expected"])
    for name, spec in lanes.items():
        p = targets[spec["project"]]
        mark = dict(project=owner, lane=name, revision=group["rev"], rules=inputs[name]["rules"])
        p.pop("lane_review", None)
        # The factory creates private work branches in each mirror. Freeze
        # the observed names until refresh, still checking candidate files.
        c.put("project", p["id"], dict(p, delivery_lane=mark, lane_branches=inputs[name]["branches"]), p["rev"])
    return dict(applied=True, project=owner, rev=group["rev"], approval=a["approve"])


def member(c, p):
    mark = p["delivery_lane"]
    group = c.need("lane", mark["project"])
    name = mark["lane"]
    spec = group["lanes"][name]
    require(spec["project"] == p["id"] and group["rev"] == mark["revision"]
            and spec["branch"] == p["branch"], "lane_changed")
    return group, name, spec


def drift(c, p):
    reasons = []
    if "delivery_lane" in p:
        group, name, _ = member(c, p)
        pins = group["inputs"][name]
        on_file = p["delivery_lane"]
    else:
        on_file = p["lane_review"]
        pins = on_file
        if on_file["blocked"]:
            reasons.append("lane_review_required")
    if digest(p["policy"]) != pins["policy"]:
        reasons.append("lane_policy_changed")
    if on_file.get("stale") or pins["rules"] != on_file.get("observed_rules", on_file.get("rules")):
        reasons.append("branch_rules_changed")
    if on_file.get("observed", pins["boundary"]) != pins["boundary"]:
        reasons.append("lane_sources_changed")
    return reasons


def check_boundary(c, p, pins):
    """An implementation must not change the terms that authorized it."""
    require(not drift(c, p), "lane_drift")
    if "delivery_lane" in p:
        group, name, _ = member(c, p)
        decision = group["inputs"][name]
    else:
        decision = p["lane_review"]
    view = lane_inventory.assess(p, decision["rules"], pins=pins)
    require(view["boundary"] == decision["boundary"], "lane_sources_changed")


def refreshed(p, args):
    if "delivery_lane" not in p and "lane_review" not in p:
        require("branch_rules" not in args, "no_lane_policy")
        return
    mark = p["delivery_lane"] if "delivery_lane" in p else p["lane_review"]
    rules = args.get("branch_rules")
    # An absent or unusable observation is never a renewal. Keep a durable
    # hold after the source advances, even if the new rule set is incomplete.
    mark.update(observed=None, observed_rules=None, stale=True)
    p.pop("lane_branches", None)
    try:
        p["lane_branches"] = {name: lane_inventory.branches(path) for name, path in p["repos"].items()}
        view = lane_inventory.assess(p, rules)
    except Error:
        return
    mark.update(observed=view["boundary"], observed_rules=rules, stale=bool(mark["rules"]) and not rules)
