"""Client quality policy: which checks block a release, and debt for those that do not.

The client's tier is a human-owned outcome policy. A project without `policy.assurance`
runs every registered check before release, exactly as before this module existed.
Older readers ignore the key and the record kinds below, which only makes them stricter.
"""
import copy
import fnmatch
from pathlib import Path
import re

from core import Error, digest, now, require, uid
from operations import ASSURANCE as OPS

SEVERITY = ("none", "low", "medium", "high")
MODES = ("blocking", "periodic", "post_deploy")
RISKS_JUDGED_LOW = ("routine", "low")
# Unresolved escapes from changes judged low-risk lower trust in non-blocking placement.
# Two of them put the score below the floor, and every check blocks until an owner
# reviews the escapes in assurance.configure.
PENALTY = 0.3
FLOOR = 0.5
MAX_RUNS = 12
DEFAULT_CADENCE = 86400

# Hard-to-undo changes always block. Globs match "repo/path", lowercased; `*` crosses `/`.
# Owners can add globs or classes. Built-in globs cannot be removed.
CLASSES = {
    "migration": ["*/migrations/*", "*/migrate/*", "*/alembic/*", "*.sql", "*/db/schema*", "*schema.prisma",
                  "*/schema.rb"],
    "auth": ["*auth*", "*permission*", "*/rbac/*", "*/acl/*", "*/roles/*", "*login*", "*session*", "*sso*"],
    "payments": ["*payment*", "*billing*", "*checkout*", "*stripe*", "*invoice*", "*refund*", "*subscription*"],
    "secrets": ["*secret*", "*credential*", "*.env", "*.env.*", "*/.env*", "*.pem", "*.key", "*vault*", "*/keys/*"],
    "customer_sends": ["*email*", "*mailer*", "*/mail/*", "*notif*", "*sms*", "*newsletter*", "*webhook*"],
    "deletion": ["*delete*", "*purge*", "*retention*", "*erase*", "*destroy*", "*gdpr*"],
}

PRESETS = {
    "prototype": dict(max_unverified_severity="medium", rollback_objective_seconds=3600,
                      first_exposure_percent=100, obligations=[], deferral=dict(days=14, deploys=50)),
    "standard": dict(max_unverified_severity="low", rollback_objective_seconds=900,
                     first_exposure_percent=25, obligations=[], deferral=dict(days=7, deploys=20)),
    "regulated": dict(max_unverified_severity="none", rollback_objective_seconds=300,
                      first_exposure_percent=5, obligations=[], deferral=dict(days=0, deploys=0)),
}
FIELDS = {"tier", "max_unverified_severity", "rollback_objective_seconds", "first_exposure_percent",
          "obligations", "deferral", "placement", "classes"}
DEPLOYED = ("canary", "paused", "active", "retired")


def implementation():
    return digest(Path(__file__).read_bytes())


def local_checks(policy):
    found = {x["id"]: x for x in policy.get("checks", []) if isinstance(x, dict) and "id" in x}
    if policy.get("product"):
        found.setdefault("product", {"id": "product", "builtin": True})
    return found


def _text(value, limit=200):
    return isinstance(value, str) and value.strip() and value.isprintable() and len(value) <= limit


def effective(settings):
    """Preset defaults overridden by explicit fields. Presets are defaults, not rules."""
    _shape(settings)
    tier = settings.get("tier", "standard")
    out = copy.deepcopy(PRESETS[tier])
    out["tier"] = tier
    for key in ("max_unverified_severity", "rollback_objective_seconds", "first_exposure_percent", "obligations"):
        if key in settings:
            out[key] = copy.deepcopy(settings[key])
    out["deferral"] = dict(out["deferral"], **settings.get("deferral", {}))
    out["placement"] = copy.deepcopy(settings.get("placement", {}))
    classes = {name: list(globs) for name, globs in CLASSES.items()}
    for name, globs in settings.get("classes", {}).items():
        classes[name] = sorted(set(classes.get(name, [])) | set(globs))
    out["classes"] = classes
    return out


def _shape(settings):
    require(isinstance(settings, dict) and set(settings) <= FIELDS, "invalid_assurance", "unknown field")
    require(settings.get("tier", "standard") in PRESETS, "invalid_assurance", "tier")
    require(settings.get("max_unverified_severity", "none") in SEVERITY, "invalid_assurance", "max_unverified_severity")
    for key, low, high in (("rollback_objective_seconds", 1, 7 * 86400), ("first_exposure_percent", 1, 100)):
        if key in settings:
            require(type(settings[key]) is int and low <= settings[key] <= high, "invalid_assurance", key)
    obligations = settings.get("obligations", [])
    require(isinstance(obligations, list) and len(obligations) <= 32 and all(_text(x) for x in obligations)
            and len(set(obligations)) == len(obligations), "invalid_assurance", "obligations")
    deferral = settings.get("deferral", {})
    require(isinstance(deferral, dict) and set(deferral) <= {"days", "deploys"}
            and all(type(v) is int for v in deferral.values())
            and 0 <= deferral.get("days", 0) <= 90 and 0 <= deferral.get("deploys", 0) <= 1000,
            "invalid_assurance", "deferral")
    placement = settings.get("placement", {})
    require(isinstance(placement, dict) and len(placement) <= 256, "invalid_assurance", "placement")
    for check, item in placement.items():
        require(_text(check, 100) and isinstance(item, dict) and item.get("mode") in MODES
                and set(item) <= {"mode", "cadence_seconds", "severity"}
                and item.get("severity", "high") in SEVERITY[1:], "invalid_assurance", "placement " + str(check)[:100])
        if "cadence_seconds" in item:
            require(item["mode"] == "periodic" and type(item["cadence_seconds"]) is int
                    and 300 <= item["cadence_seconds"] <= 30 * 86400, "invalid_assurance", "cadence_seconds")
    classes = settings.get("classes", {})
    require(isinstance(classes, dict) and len(classes) <= 32 and all(
        isinstance(name, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", name)
        and isinstance(globs, list) and 0 < len(globs) <= 64 and all(_text(g) for g in globs)
        for name, globs in classes.items()), "invalid_assurance", "classes")


def named(obligation, check):
    return re.search(r"(?<![\w.-])" + re.escape(check) + r"(?![\w.-])", obligation) is not None


def constraints(policy, eff, check, item):
    """Why a non-blocking placement is not allowed for this check under the current policy."""
    reasons = []
    if check not in local_checks(policy):
        reasons.append("unknown_check")
    review = policy.get("review", {}) if isinstance(policy.get("review"), dict) else {}
    bound = {rule for rules in review.get("bindings", {}).values() if isinstance(rules, list) for rule in rules}
    contracts = policy.get("note_contracts", {}) if isinstance(policy.get("note_contracts"), dict) else {}
    noted = {rule for contract in contracts.values() if isinstance(contract, dict)
             for rule in contract.get("checks", []) if isinstance(contract.get("checks"), list)}
    if check in bound or check in noted:
        # Verification would fail with unverified_note or incomplete_coverage.
        reasons.append("bound_check")
    if any(named(text, check) for text in eff["obligations"]):
        reasons.append("obligation_check")
    if SEVERITY.index(item.get("severity", "high")) > SEVERITY.index(eff["max_unverified_severity"]):
        reasons.append("unverified_severity")
    return reasons


def validate(settings, policy):
    eff = effective(settings)
    for check, item in sorted(eff["placement"].items()):
        if item["mode"] == "blocking":
            require(check in local_checks(policy), "unknown_check", check)
            continue
        reasons = constraints(policy, eff, check, item)
        if reasons:
            raise Error(reasons[0], check + ": a " + item["mode"] + " placement is not allowed")
    return eff


def placed(policy, settings):
    checks = local_checks(policy)
    return {check: checks.get(check) for check in sorted(settings.get("placement", {}))}


def stored(p):
    return p["policy"].get("assurance")


def approval_valid(p):
    entry = stored(p)
    try:
        approval = entry["approval"]
        return (approval["settings"] == digest(entry["settings"])
                and approval["placed"] == digest(placed(p["policy"], entry["settings"])))
    except (KeyError, TypeError, AttributeError):
        return False


def changed(candidate):
    """Changed paths as repo/path, or None when the impact is unknown."""
    names = (candidate or {}).get("changed")
    if not isinstance(names, dict) or not any(names.values()):
        return None
    return sorted(repo + "/" + path for repo, paths in names.items() for path in paths)


def migrations(c, p):
    return [dict(id=m["id"], phase=m["phase"], revision=m["rev"], read=m["read"])
            for m in c.all("schema") if m["project"] == p["id"]]


def classify(c, p, eff, paths):
    found = set()
    for name, globs in eff["classes"].items():
        if any(fnmatch.fnmatchcase(path.lower(), glob.lower()) for path in paths for glob in globs):
            found.add(name)
    active = c.get("deployment", p["id"], {}).get("active")
    previous = c.need("release", active)["manifest"].get("migrations", []) if active else []
    if migrations(c, p) != previous:
        found.add("migration")
    return sorted(found)


def ratchets(c, project, state="active"):
    return sorted((r for r in c.all("assurance_ratchet") if r["project"] == project
                   and (state is None or r["state"] == state)), key=lambda r: (r["created"], r["id"]))


def calibration(c, project):
    unresolved = len(ratchets(c, project))
    score = round(max(0.0, 1.0 - PENALTY * unresolved), 2)
    return dict(score=score, floor=FLOOR, penalty=PENALTY, unresolved_escapes=unresolved, below_floor=score < FLOOR)


def escapes(c, project):
    return sorted((e for e in c.all("escape") if e["project"] == project), key=lambda e: (e["recorded"], e["id"]))


def position(release):
    return (release["manifest"].get("deployment", 0), release["created"], release["id"])


def ran(c, release):
    """Checks that passed before this release was exposed, from its own verification run."""
    run = c.get("verification", release["manifest"].get("run") or "")
    if run:
        return {t["rule"] for t in run.get("tests", []) if t.get("state") == "passed"}
    return set(release["manifest"].get("assurance", {}).get("blocking", []))


def ledger(c, p):
    """Every deferral with its effective status. Debt is outstanding or escaped deployed change."""
    stored_rows = [row for row in c.all("deferral") if row["project"] == p["id"]]
    if not stored_rows:
        return []
    releases = {r["id"]: r for r in c.all("release") if r["project"] == p["id"]}
    later = sorted((r for r in releases.values() if r["state"] in ("active", "retired")), key=position)
    passed = {}
    rows = []
    for row in stored_rows:
        release = releases.get(row["release"])
        status = row["state"]
        if not release or release["state"] not in DEPLOYED:
            status = "withdrawn" if release and release["state"] == "withdrawn" else "pending"
        elif status in ("outstanding", "escaped"):
            # A later release that passed this check before exposure verified everything up to it,
            # whichever reader verified it.
            for newer in later:
                if position(newer) > position(release):
                    if newer["id"] not in passed:
                        passed[newer["id"]] = ran(c, newer)
                    if row["check"] in passed[newer["id"]]:
                        status = "verified"
                        break
        rows.append(dict(row, status=status, position=list(position(release)) if release else None))
    return sorted(rows, key=lambda r: (r["position"] or [0, 0, ""], r["check"]))


def debt(rows, check=None):
    return [r for r in rows if r["status"] in ("outstanding", "escaped") and (check is None or r["check"] == check)]


def budget(eff, rows, at):
    """Whether one more deferral fits. Days and deploys count since full verification."""
    limits = eff["deferral"]
    releases = {r["release"] for r in rows}
    oldest = min((r["recorded"] for r in rows), default=at)
    reasons = []
    if len(releases) + 1 > limits["deploys"]:
        reasons.append("deferral_budget_deploys")
    if limits["days"] == 0 or at - oldest >= limits["days"] * 86400:
        reasons.append("deferral_budget_days")
    return dict(outstanding_releases=len(releases), oldest=oldest if rows else None, limits=limits,
                exceeded=reasons)


def decide(c, p, t, candidate, ids, required=()):
    """Place each check for this change. Anything uncertain blocks."""
    entry = stored(p)
    reasons = {check: [] for check in ids}
    common = []
    try:
        eff = effective(entry["settings"])
    except (Error, KeyError, TypeError, AttributeError):
        eff = None
        common.append("invalid_settings")
    if eff and not approval_valid(p):
        common.append("approval_stale")
    paths = changed(candidate)
    classes = []
    if paths is None:
        common.append("unknown_impact")
    elif eff:
        classes = classify(c, p, eff, paths)
        if classes:
            common.append("hard_to_undo")
        covered = [r["id"] for r in ratchets(c, p["id"])
                   if set(r["paths"]) & set(paths) or set(r["classes"]) & set(classes)]
        if covered:
            common.append("ratchet")
    score = calibration(c, p["id"])
    if score["below_floor"]:
        common.append("calibration")
    rows = ledger(c, p) if eff else []
    at = now()
    deferred = []
    for check in ids:
        item = (eff or {}).get("placement", {}).get(check, {"mode": "blocking"})
        why = reasons[check]
        if item["mode"] == "blocking":
            why.append("placement")
        elif item["mode"] == "post_deploy":
            why.append("post_deploy_unavailable")
        else:
            why.extend(common)
            why.extend(constraints(p["policy"], eff, check, item))
            if check in required:
                why.append("acceptance")
            why.extend(budget(eff, debt(rows, check), at)["exceeded"])
        if not why:
            deferred.append(check)
    return dict(tier=(eff or {}).get("tier"), approved="approval_stale" not in common and eff is not None,
                impact="unknown" if paths is None else "known", classes=classes, deferred=deferred,
                blocking=[x for x in ids if x not in deferred], reasons={k: sorted(set(v)) for k, v in reasons.items()},
                paths=paths)


def acceptance_checks(spec):
    acceptance = spec.get("acceptance", {})
    found = set(acceptance.get("policy_checks", []))
    for row in acceptance.get("criteria", []):
        found.update(row.get("checks", []))
    return found


def apply(c, p, t, candidate, spec):
    """Split resolved commands. A project without assurance is returned unchanged."""
    if stored(p) is None:
        return spec
    commands = spec["commands"]
    decision = decide(c, p, t, candidate, [x["id"] for x in commands], acceptance_checks(spec))
    spec["commands"] = [x for x in commands if x["id"] not in decision["deferred"]]
    spec["deferred"] = [x for x in commands if x["id"] in decision["deferred"]]
    spec["assurance"] = dict({k: decision[k] for k in ("tier", "approved", "impact", "classes", "deferred",
                                                        "blocking", "reasons")},
                             approval=(stored(p).get("approval") or {}).get("digest"),
                             risk=(t or {}).get("risk"))
    return spec


def restore(spec, ids, reason):
    """Require deferred checks that another binding (such as a companion) depends on."""
    if "assurance" not in spec:
        return spec
    back = [x for x in spec["deferred"] if x["id"] in ids]
    if back:
        summary = spec["assurance"]
        spec["deferred"] = [x for x in spec["deferred"] if x["id"] not in ids]
        spec["commands"] = spec["commands"] + back
        for x in back:
            summary["reasons"][x["id"]] = sorted(set(summary["reasons"][x["id"]]) | {reason})
        summary["deferred"] = [x["id"] for x in spec["deferred"]]
        summary["blocking"] = [x for x in summary["blocking"]] + [x["id"] for x in back]
    return spec


def record(c, release):
    """Debt starts when a release is created, before any exposure, so any reader that later activates it
    leaves a traceable record. Releases that never reach users are not debt."""
    summary = release["manifest"].get("assurance")
    if not summary or not summary["deferred"]:
        return
    candidate = c.need("candidate", release["manifest"]["candidate"])
    ticket = c.need("ticket", release["manifest"]["ticket"])
    for check in summary["deferred"]:
        key = digest([release["id"], check])[:32]
        if c.get("deferral", key):
            continue
        c.put("deferral", key, dict(
            project=release["project"], release=release["id"], check=check, pins=release["manifest"]["pins"],
            version=release["manifest"]["version"], recorded=now(), ticket=ticket["id"], risk=ticket.get("risk"),
            classes=summary["classes"], paths=changed(candidate) or [], state="outstanding"))


# Owner configuration ------------------------------------------------------------------------------

def scope_of(c, p, settings, clear):
    """The approval binds the request, the project revision and the escape ledger. Ratchets change only
    with a new escape or through this RPC, so the ledger and revision determine everything reviewed."""
    eff = None if settings is None else validate(settings, p["policy"])
    history = escapes(c, p["id"])
    scope = dict(project=p["id"], expected=p["rev"], settings=settings, effective=eff,
                 placed=None if settings is None else digest(placed(p["policy"], settings)),
                 current=stored(p), implementation=implementation(), clears=sorted(clear),
                 ledger=digest([e["id"] for e in history]))
    review = dict(
        ratchets=[dict(id=r["id"], check=r["check"], release=r["release"], paths=r["paths"],
                       classes=r["classes"], escape=r["escape"]) for r in ratchets(c, p["id"])],
        escapes=[dict(id=e["id"], check=e["check"], release=e["release"], version=e.get("version"),
                      ticket=e.get("ticket"), incident=e.get("incident"), risk=e.get("risk"),
                      classes=e.get("classes", []), ratchet=e.get("ratchet")) for e in history],
        calibration=calibration(c, p["id"]))
    return scope, review


def configure(c, a):
    require(set(a) <= {"project", "expected", "settings", "approve", "clear"} and "settings" in a,
            "invalid_assurance")
    p = c.need("project", a["project"])
    require(type(a.get("expected")) is int and a["expected"] == p["rev"], "stale_revision")
    settings = a["settings"]
    if settings is not None:
        validate(settings, p["policy"])
        require(not any(item["mode"] == "post_deploy" for item in settings.get("placement", {}).values()),
                "post_deploy_requires_progressive_delivery", "see issue #124")
    clear = a.get("clear", [])
    active = {r["id"] for r in ratchets(c, p["id"])}
    require(isinstance(clear, list) and len(set(clear)) == len(clear) and set(clear) <= active, "invalid_clear")
    # A pending canary's readback compares the whole policy digest. Never change it underneath one.
    require(not c.get("deployment", p["id"], {}).get("pending"), "pending_deployment")
    scope, review = scope_of(c, p, settings, clear)
    if "approve" not in a:
        return dict(scope=scope, review=review, approve=digest(scope), applied=False)
    if a["approve"] != digest(scope):
        history = [e["id"] for e in escapes(c, p["id"])]
        earlier = {digest(dict(scope, ledger=digest(history[:k]))) for k in range(len(history))}
        # Escapes are append-only. An approval of an earlier ledger missed a newer escape.
        require(a["approve"] not in earlier, "superseded", "an escape was recorded after the preview")
        raise Error("approval_changed")
    policy = dict(p["policy"])
    if settings is None:
        policy.pop("assurance", None)
    else:
        policy["assurance"] = dict(settings=settings, approval=dict(
            digest=a["approve"], settings=digest(settings), placed=scope["placed"], actor=c.actor, at=now()))
    for rid in clear:
        ratchet = c.need("assurance_ratchet", rid)
        c.put("assurance_ratchet", rid, dict(ratchet, state="cleared", cleared_by=a["approve"], cleared_at=now()))
    new = c.put("project", p["id"], dict(p, policy=policy), p["rev"])
    return dict(project=new, applied=True, cleared=sorted(clear))


# Read-only views ----------------------------------------------------------------------------------

def view(c, a):
    require(set(a) <= {"project", "ticket"}, "invalid_assurance")
    t = c.need("ticket", a["ticket"]) if "ticket" in a else None
    p = c.need("project", a.get("project") or t["project"])
    require(not t or t["project"] == p["id"], "wrong_project")
    entry = stored(p)
    out = dict(project=p["id"], configured=entry is not None, calibration=calibration(c, p["id"]),
               ratchets=ratchets(c, p["id"]), escapes=escapes(c, p["id"]))
    if entry is None:
        return dict(out, tier=None, effective=None, placement={},
                    note="No client quality policy. Every registered check blocks release.")
    try:
        eff = effective(entry["settings"])
    except (Error, KeyError, TypeError, AttributeError) as exc:
        return dict(out, tier=None, effective=None, placement={}, invalid=getattr(exc, "code", "invalid_settings"))
    rows = ledger(c, p)
    at = now()
    ids = list(local_checks(p["policy"]))
    placement = {}
    for check in ids:
        item = eff["placement"].get(check, {"mode": "blocking"})
        entry_view = dict(item, severity=item.get("severity", "high") if item["mode"] != "blocking" else None)
        if item["mode"] == "periodic":
            entry_view["cadence_seconds"] = item.get("cadence_seconds", DEFAULT_CADENCE)
            entry_view["constraints"] = constraints(p["policy"], eff, check, item)
        entry_view["debt"] = len(debt(rows, check))
        entry_view["budget"] = budget(eff, debt(rows, check), at)
        placement[check] = entry_view
    out.update(tier=eff["tier"], effective=eff, approved=approval_valid(p), approval=entry.get("approval"),
               placement=placement, debt=dict(releases=len({r["release"] for r in debt(rows)}),
                                              records=len(debt(rows))),
               not_built=dict(post_deploy="progressive delivery, issue #124",
                              agent_placement="agent-chosen placement, issue #125",
                              rollback_objective_seconds="recorded, not enforced until #124",
                              first_exposure_percent="recorded, not enforced until #124"))
    if t:
        import delivery

        workspace = c.get("workspace", t.get("attempt") or "", {})
        cid = workspace.get("candidate") or t.get("candidate")
        candidate = c.get("candidate", cid) if cid else None
        spec = delivery.resolved_plan(c, p, t, candidate)
        out["ticket"] = dict(id=t["id"], candidate=cid, paths=changed(candidate), **spec["assurance"])
    return out


def debt_view(c, a):
    require(set(a) == {"project"}, "invalid_assurance")
    p = c.need("project", a["project"])
    rows = ledger(c, p)
    entry = stored(p)
    result = dict(project=p["id"], records=rows, outstanding=len(debt(rows)))
    if entry:
        try:
            eff = effective(entry["settings"])
            result["budget"] = {check: budget(eff, debt(rows, check), now())
                                for check in sorted({r["check"] for r in rows})}
        except (Error, KeyError, TypeError, AttributeError):
            result["budget"] = None
    return result


# Periodic verification against deployed releases --------------------------------------------------

def measure(c, p, release, check):
    """One check against one release's deployed pins. Never against mirror heads."""
    import delivery_baseline

    try:
        test, = delivery_baseline.run_at(c, p, release["manifest"]["pins"], [check])
    except Error as exc:
        if exc.code == "superseded":
            raise
        return dict(release=release["id"], state="unavailable", reason=exc.code)
    state = test["state"]
    return dict(release=release["id"], pins=release["manifest"]["pins"],
                state="passed" if state == "passed" else "unavailable" if state == "unavailable" else "failed",
                observed=state, log_ref=test.get("log_ref"), rc=test.get("rc"))


def periodic(c, a):
    require(c.role == c.actor == "owner", "denied")
    require(set(a) <= {"project", "check"}, "invalid_assurance")
    p = c.need("project", a["project"])
    require(stored(p) is not None, "assurance_not_configured")
    deployment = c.get("deployment", p["id"], {})
    require(deployment.get("active"), "no_active_release")
    rows = ledger(c, p)
    if "check" in a:
        require(a["check"] in local_checks(p["policy"]), "unknown_check")
        selected = [a["check"]]
    else:
        selected = sorted({r["check"] for r in debt(rows)} & set(local_checks(p["policy"])))
    guard = c.get("assurance_run", p["id"], {})
    require(guard.get("state") != "running" or guard["updated"] + 600 < now(), "busy")
    c.put("assurance_run", p["id"], dict(state="running", checks=selected))
    c.commit()
    results = []
    try:
        for check in selected:
            results.append(trace(c, p, check))
    except BaseException:
        # Keep nothing from an interrupted trace except that it is no longer running.
        c.db.rollback()
        c.lock()
        c.put("assurance_run", p["id"], dict(state="idle", checks=selected, interrupted=True))
        c.commit()
        raise
    c.put("assurance_run", p["id"], dict(state="idle", checks=selected))
    return dict(project=p["id"], release=deployment["active"], results=results)


def trace(c, p, check):
    """Run at the active release. On failure, bisect over deferred releases to the first failing one."""
    deployment = c.need("deployment", p["id"])
    active = c.need("release", deployment["active"])
    rows = [r for r in debt(ledger(c, p), check) if r["position"] <= list(position(active))]
    runs = [measure(c, p, active, check)]
    report = dict(project=p["id"], check=check, release=active["id"], pins=active["manifest"]["pins"],
                  runs=runs, at=now())
    if runs[0]["state"] != "failed":
        if runs[0]["state"] == "passed":
            verified = clear(c, rows, "periodic")
            report.update(outcome="passed", verified=verified)
        else:
            report.update(outcome="unavailable")
        return c.put("check_periodic", uid(), report)
    chain = [c.need("release", r["release"]) for r in rows]
    if not chain or chain[-1]["id"] != active["id"]:
        chain.append(active)
    lo, hi, bounded = 0, len(chain) - 1, False
    while lo < hi:
        if len(runs) >= MAX_RUNS:
            bounded = True
            break
        mid = (lo + hi) // 2
        result = measure(c, p, chain[mid], check)
        runs.append(result)
        if result["state"] == "passed":
            lo = mid + 1
        elif result["state"] == "failed":
            hi = mid
        else:
            bounded = True
            break
    responsible = chain[hi] if bounded else chain[lo]
    current = c.need("project", p["id"])
    require(current["rev"] == p["rev"] and c.need("deployment", p["id"])["active"] == active["id"], "superseded")
    passed_before = [r for r in rows if r["position"] < list(position(responsible))] if not bounded else []
    report.update(outcome="failed", responsible=responsible["id"], bounded=bounded,
                  verified=clear(c, passed_before, "bisection"))
    deferred = next((r for r in rows if r["release"] == responsible["id"]), None)
    if deferred:
        report["escape"] = escape(c, p, check, responsible, deferred, runs)
    else:
        report["note"] = "the responsible release ran this check before exposure"
    return c.put("check_periodic", uid(), report)


def clear(c, rows, how):
    verified = []
    for row in rows:
        stored_row = c.need("deferral", row["id"])
        if stored_row["state"] != "verified":
            c.put("deferral", row["id"], dict(stored_row, state="verified", verified_by=how, verified_at=now()))
            verified.append(row["id"])
    return verified


def escape(c, p, check, release, row, runs):
    import work

    key = digest([p["id"], check, release["id"]])
    existing = c.get("escape", key)
    if existing:
        return existing
    item = stored(p)["settings"].get("placement", {}).get(check, {})
    ticket = work.submit(c, dict(
        project=p["id"], source="assurance", kind="incident", dedup=key,
        title=f"Deferred check {check} failed from release {release['manifest']['version']}",
        value=f"Restore the outcome checked by {check} in production"),
        incident=dict(id=key, provider="assurance", release=release["id"], state="failed", at=now(),
                      metric=check, severity=item.get("severity", "high"),
                      commit=",".join(sorted(release["manifest"]["pins"].values()))))
    judged_low = row.get("risk") in RISKS_JUDGED_LOW or not row.get("classes")
    entry = c.put("escape", key, dict(
        project=p["id"], check=check, release=release["id"], version=release["manifest"]["version"],
        pins=release["manifest"]["pins"], ticket=row["ticket"], risk=row.get("risk"), classes=row.get("classes", []),
        paths=row.get("paths", []), incident=ticket["id"], runs=runs, recorded=now(), ratchet=judged_low))
    stored_row = c.need("deferral", row["id"])
    c.put("deferral", row["id"], dict(stored_row, state="escaped", escape=key))
    if judged_low:
        c.put("assurance_ratchet", key, dict(
            project=p["id"], escape=key, check=check, release=release["id"], paths=row.get("paths", []),
            classes=row.get("classes", []), state="active", created=now()))
    return entry


def due(c, p):
    """The most overdue check with debt, by its cadence since the last run or the oldest deferral."""
    entry = stored(p)
    try:
        eff = effective(entry["settings"])
    except (Error, KeyError, TypeError, AttributeError):
        return None
    watch = c.get("assurance_watch", p["id"], {}).get("checks", {})
    best = None
    rows = debt(ledger(c, p))
    for check in sorted({r["check"] for r in rows} & set(local_checks(p["policy"]))):
        cadence = eff["placement"].get(check, {}).get("cadence_seconds", DEFAULT_CADENCE)
        since = watch.get(check) or min(r["recorded"] for r in rows if r["check"] == check)
        if best is None or since + cadence < best[0]:
            best = (since + cadence, check)
    return best


def schedule(c):
    """At most one project and one check per tick. A failure never holds up dispatch."""
    c.db.execute("SAVEPOINT assurance_watch")
    try:
        items = []
        for p in c.all("project"):
            if stored(p) is not None and c.get("deployment", p["id"], {}).get("active"):
                found = due(c, p)
                if found:
                    items.append((found[0], p["id"], found[1]))
        chosen = min(items) if items else None
        if chosen:
            c.wake_by(chosen[0])
        if chosen and chosen[0] > now():
            chosen = None
        if chosen and any(x["state"] == "running" and x["updated"] + 600 > now() for x in c.all("proof")):
            # Candidate verification has the verifier first.
            c.wake_by(now() + 300)
            chosen = None
        if chosen:
            watch = c.get("assurance_watch", chosen[1], dict(checks={}))
            c.put("assurance_watch", chosen[1], dict(watch, checks=dict(watch["checks"], **{chosen[2]: now()})))
    except (Error, OSError, ValueError, TypeError, KeyError) as exc:
        c.db.execute("ROLLBACK TO assurance_watch")
        c.event("assurance.deferred", "schedule", dict(reason=exc.code if isinstance(exc, Error) else type(exc).__name__))
        chosen = None
    finally:
        c.db.execute("RELEASE assurance_watch")
    if not chosen:
        return
    _, project, check = chosen
    # Running a check releases the writer, so the due mark is committed first. A failure rolls
    # back only the run and leaves the next attempt one cadence away.
    c.commit()
    try:
        periodic(c, dict(project=project, check=check))
    except (Error, OSError, ValueError, TypeError, KeyError) as exc:
        c.db.rollback()
        c.lock()
        c.event("assurance.deferred", project,
                dict(check=check, reason=exc.code if isinstance(exc, Error) else type(exc).__name__))


def handle(c, op, a):
    if op == "assurance.plan":
        return view(c, a)
    if op == "check.debt":
        return debt_view(c, a)
    if op == "assurance.configure":
        require(c.role == c.actor == "owner", "denied")
        return configure(c, a)
    if op == "check.periodic":
        return periodic(c, a)
    raise Error("unknown_operation")
