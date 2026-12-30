"""Client quality policy: which checks block a release, and debt for those that do not.

The client's tier is a human-owned outcome policy, stored in its own `assurance` record so the
project policy and every digest derived from it stay exactly as an older reader computes them.
A project without that record runs every registered check before release, as before.
Readers predating assurance ignore its records. Readers with earlier placement rules may defer
a ticket that a newer version would block. Keep both installed versions in mind on rollback.
"""
import copy
import fnmatch
import json
from pathlib import Path
import re

from core import Error, digest, now, require, uid
from operations import ASSURANCE as OPS
import delivery_rollout as rollout

SEVERITY = ("none", "low", "medium", "high")
MODES = ("blocking", "periodic", "post_deploy")
# Each unresolved escape lowers trust in non-blocking placement. Two put the score below the
# floor, and every check blocks until an owner reviews the escapes in assurance.configure.
PENALTY = 0.3
FLOOR = 0.5
MAX_RUNS = 12
DEFAULT_CADENCE = 86400

# Hard-to-undo changes always block. Lowercase globs match lowercased "repo/path"; `*` crosses `/`.
# Owners can add globs or classes. Built-in globs cannot be removed. Over-matching only blocks.
CLASSES = {
    "migration": ["*migrat*", "*alembic*", "*.sql", "*/db/schema*", "*schema.prisma", "*/schema.rb",
                  "*/db/changelog*", "*changelog*.xml", "*changelog*.yaml", "*changelog*.yml"],
    "auth": ["*auth*", "*permission*", "*/rbac/*", "*/acl/*", "*/roles/*", "*login*", "*session*", "*sso*",
             "*password*", "*passwd*", "*token*", "*jwt*", "*mfa*", "*otp*", "*2fa*"],
    "payments": ["*payment*", "*billing*", "*checkout*", "*stripe*", "*invoice*", "*refund*", "*subscription*"],
    "secrets": ["*secret*", "*credential*", "*.env", "*.env.*", "*/.env*", "*.pem", "*.key", "*.p12", "*.pfx",
                "*vault*", "*/keys/*"],
    "customer_sends": ["*email*", "*mailer*", "*/mail/*", "*notif*", "*sms*", "*newsletter*", "*webhook*"],
    "deletion": ["*delete*", "*remove*", "*drop*", "*purge*", "*retention*", "*erase*", "*destroy*", "*gdpr*"],
}

# Spellings of the same policy terms in a ticket. These only add blocking requirements.
RISK_TERMS = {
    "migration": ("migrations",),
    "auth": ("authentication", "authorization", "permission", "permissions"),
    "payments": ("payment",),
    "secrets": ("secret",),
    "customer_sends": ("customer send", "customer facing send", "customer facing sends"),
    "deletion": ("deletions",),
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
EXPOSING = ("canary", "paused", "active", "retired")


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
        classes[name] = sorted(set(classes.get(name, [])) | {g.lower() for g in globs})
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
    """An obligation names a check by token, ignoring case. Punctuation such as a hyphen separates tokens."""
    return re.search(r"(?<!\w)" + re.escape(check.lower()) + r"(?!\w)", obligation.lower()) is not None


def constraints(policy, eff, check, item):
    """Why a non-blocking placement is not allowed for this check under the current policy."""
    reasons = []
    if check not in local_checks(policy):
        reasons.append("unknown_check")
    if check in policy.get("required", []):
        reasons.append("required_check")
    review = policy.get("review", {}) if isinstance(policy.get("review"), dict) else {}
    bound = {rule for rules in review.get("bindings", {}).values() if isinstance(rules, list) for rule in rules}
    contracts = policy.get("note_contracts", {}) if isinstance(policy.get("note_contracts"), dict) else {}
    noted = {rule for contract in contracts.values() if isinstance(contract, dict)
             and isinstance(contract.get("checks"), list) for rule in contract["checks"]}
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


def stored(c, p):
    return c.get("assurance", p["id"])


def settings_of(c, p):
    """Effective settings, or None when unset or unreadable. Debt is still traced either way."""
    entry = stored(c, p)
    try:
        return effective(entry["settings"])
    except (Error, KeyError, TypeError, AttributeError):
        return None


def approval_valid(p, entry):
    try:
        approval = entry["approval"]
        return (approval["settings"] == digest(entry["settings"])
                and (not rollout.enabled(p["policy"]) or approval.get("rollout") == digest(p["policy"]))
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


def classify(c, p, eff, paths, risks=()):
    """A named ticket risk adds to the path and schema evidence, even in a shared source file."""
    found = set()
    lowered = [path.lower() for path in paths]
    labels = [re.sub(r"[\W_]+", " ", text) for text in risks if isinstance(text, str)]
    for name, globs in eff["classes"].items():
        terms = (re.sub("_+", " ", name).rstrip(), *RISK_TERMS.get(name, ()))
        if any(named(label, term) for label in labels for term in terms):
            found.add(name)
        if any(fnmatch.fnmatchcase(path, glob) for path in lowered for glob in globs):
            found.add(name)
    active = c.get("deployment", p["id"], {}).get("active")
    previous = c.need("release", active)["manifest"].get("migrations", []) if active else []
    if migrations(c, p) != previous:
        found.add("migration")
    return sorted(found)


def ratchets(c, project, state="active"):
    return sorted((r for r in c.all("assurance_ratchet") if r["project"] == project
                   and (state is None or r["state"] == state)), key=lambda r: (r["created"], r["id"]))


def escapes(c, project, state=None):
    return sorted((e for e in c.all("escape") if e["project"] == project
                   and (state is None or e.get("state", "open") == state)), key=lambda e: (e["recorded"], e["id"]))


def calibration(c, project):
    unresolved = len(escapes(c, project, "open"))
    score = round(max(0.0, 1.0 - PENALTY * unresolved), 2)
    return dict(score=score, floor=FLOOR, penalty=PENALTY, unresolved_escapes=unresolved, below_floor=score < FLOOR)


def position(release):
    return (release["manifest"].get("deployment", 0), release["created"], release["id"])


def exposed(release):
    """Users saw it, including a release later withdrawn by rollback."""
    return release["state"] in EXPOSING or (
        release["state"] in ("withdrawing", "withdrawn") and bool(release.get("receipt")))


def ran(c, release):
    """Checks that passed before this release was exposed, from its own verification run."""
    run = c.get("verification", release["manifest"].get("run") or "")
    if run:
        return {t["rule"] for t in run.get("tests", []) if t.get("state") == "passed"}
    return set()


def ledger(c, p):
    """Every deferral with its effective status. Debt is outstanding or escaped exposed change."""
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
        if not release or not exposed(release):
            status = "pending" if release and release["state"] in ("installing", "withdrawing") else "unexposed"
        elif status == "escaped" and c.get("escape", row.get("escape", ""), {}).get("state") == "cleared":
            status = "cleared"
        elif status == "outstanding":
            # A blocking pass can cover a redeployment of identical source. Different pins may
            # already contain a fix for a failure users saw on the deferred release.
            for newer in later:
                if position(newer) > position(release) and newer["manifest"]["pins"] == row["pins"]:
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


def decide(c, p, t, candidate, paths, ids, required=(), companions=()):
    """Place each check for this change. Anything uncertain blocks."""
    entry = stored(c, p)
    reasons = {check: [] for check in ids}
    common = []
    eff = settings_of(c, p)
    if eff is None:
        common.append("invalid_settings")
    elif not approval_valid(p, entry):
        common.append("approval_stale")
    classes = []
    if paths is None:
        common.append("unknown_impact")
    elif eff:
        risks = [(t or {}).get("risk"), *(c.need("ticket", tid).get("risk") for tid in companions)]
        classes = classify(c, p, eff, paths, risks)
        if classes:
            common.append("hard_to_undo")
        if any(set(r["paths"]) & set(paths) or set(r["classes"]) & set(classes) for r in ratchets(c, p["id"])):
            common.append("ratchet")
    if sum(1 for names in ((candidate or {}).get("changed") or {}).values() if names) > 1:
        # Landings between the first and last repository are never released alone, so no
        # deployed pins exist to trace a failure to. Verify the batch before release instead.
        common.append("multi_landing")
    if calibration(c, p["id"])["below_floor"]:
        common.append("calibration")
    unresolved = {e["check"] for e in escapes(c, p["id"], "open")}
    rows = ledger(c, p) if eff else []
    at = now()
    deferred = []
    for check in ids:
        item = (eff or {}).get("placement", {}).get(check, {"mode": "blocking"})
        why = reasons[check]
        if item["mode"] == "blocking":
            why.append("placement")
        else:
            if rollout.enabled(p["policy"]):
                if not c.get("deployment", p["id"], {}).get("active"):
                    why.append("initial_baseline")
            elif item["mode"] == "post_deploy":
                why.append("post_deploy_unavailable")
            if item["mode"] == "post_deploy":
                command = local_checks(p["policy"]).get(check, {})
                if command.get("builtin") or command.keys() & {"components", "compare_paths"}:
                    why.append("requires_pre_deploy_input")
            why.extend(common)
            why.extend(constraints(p["policy"], eff, check, item))
            if check in required:
                why.append("acceptance")
            if check in unresolved:
                why.append("open_escape")
            why.extend(budget(eff, debt(rows, check), at)["exceeded"])
        if not why:
            deferred.append(check)
    if ids and len(deferred) == len(ids):
        # Never release with no executed check. Keep the first registered one blocking.
        deferred.remove(ids[0])
        reasons[ids[0]].append("last_blocking_check")
    return dict(tier=(eff or {}).get("tier"), approved=eff is not None and "approval_stale" not in common,
                impact="unknown" if paths is None else "known", classes=classes, deferred=deferred,
                blocking=[x for x in ids if x not in deferred], reasons={k: sorted(set(v)) for k, v in reasons.items()})


def acceptance_checks(spec):
    acceptance = spec.get("acceptance", {})
    found = set(acceptance.get("policy_checks", []))
    for row in acceptance.get("criteria", []):
        found.update(row.get("checks", []))
    return found


KEYED = ("settings", "deferred", "blocking")
PENDING = ("installing", "canary", "paused", "withdrawing")


def keyed(spec):
    """The proof key covers the placement and the settings, never the reasons behind them.

    Reasons move with time, escapes and other releases while the placement stays the same."""
    if "assurance" not in spec:
        return spec
    return dict(spec, assurance={k: spec["assurance"][k] for k in KEYED})


def recorded(c, candidate):
    """The release already created for this candidate, if its promotion is still being resumed."""
    cid = (candidate or {}).get("id")
    if not cid:
        return None
    return next((r for r in c.all("release") if r["manifest"].get("candidate") == cid and r["state"] in PENDING), None)


def apply(c, p, t, candidate, spec):
    """Split resolved commands. A project without an assurance record is returned unchanged."""
    commands = spec["commands"]
    release = recorded(c, candidate)
    if release is not None:
        # Resuming a release reuses the placement it was created with, so the proof key is stable.
        summary = release["manifest"].get("assurance")
        if summary is None:
            return spec
        spec["commands"] = [x for x in commands if x["id"] not in summary["deferred"]]
        spec["deferred"] = [x for x in commands if x["id"] in summary["deferred"]]
        spec["assurance"] = dict(settings=summary["settings"], deferred=summary["deferred"],
                                 blocking=summary["blocking"], tier=summary.get("tier"),
                                 reasons={x["id"]: ["recorded"] for x in commands}, pinned=release["id"])
        return spec
    entry = stored(c, p)
    if entry is None:
        return spec
    decision = decide(c, p, t, candidate, changed(candidate), [x["id"] for x in commands], acceptance_checks(spec))
    spec["commands"] = [x for x in commands if x["id"] not in decision["deferred"]]
    spec["deferred"] = [x for x in commands if x["id"] in decision["deferred"]]
    # The settings and approval are part of every plan, so a configure change needs fresh proof.
    spec["assurance"] = dict({k: decision[k] for k in ("tier", "approved", "impact", "classes", "deferred",
                                                        "blocking", "reasons")},
                             settings=digest(entry.get("settings")),
                             approval=(entry.get("approval") or {}).get("digest"),
                             risk=(t or {}).get("risk"))
    return spec


def widen(c, p, t, candidate, spec, reconciliation):
    """Re-place deferred checks over everything the release ships: earlier unreleased landings,
    the candidate, and surviving companions' acceptance. Only ever moves checks back to blocking."""
    summary = spec["assurance"]
    if summary.get("pinned"):
        return spec
    paths = changed(candidate)
    if paths is not None:
        paths = sorted(set(paths) | set(reconciliation.get("material", [])))
    required = acceptance_checks(spec).union(*(acceptance_checks(dict(acceptance=binding))
                                               for binding in spec.get("companions", {}).values()))
    ids = [x["id"] for x in spec["commands"]] + [x["id"] for x in spec["deferred"]]
    decision = decide(c, p, t, candidate, paths, ids, required, spec.get("companions", {}))
    back = [x for x in spec["deferred"] if x["id"] not in decision["deferred"]]
    for x in back:
        summary["reasons"][x["id"]] = decision["reasons"][x["id"]]
    spec["deferred"] = [x for x in spec["deferred"] if x["id"] in decision["deferred"]]
    spec["commands"] = spec["commands"] + back
    summary.update(deferred=[x["id"] for x in spec["deferred"]], blocking=[x["id"] for x in spec["commands"]],
                   classes=sorted(set(summary["classes"]) | set(decision["classes"])))
    return spec


def record(c, release):
    """Debt starts when a release is created, before any exposure, so any reader that later activates it
    leaves a traceable record. Releases that never reach users are not debt."""
    summary = release["manifest"].get("assurance")
    if not summary or not summary["deferred"]:
        return
    candidate = c.need("candidate", release["manifest"]["candidate"])
    ticket = c.need("ticket", release["manifest"]["ticket"])
    shipped = set(changed(candidate) or []) | set(release["manifest"].get("reconciliation", {}).get("material", []))
    p = c.need("project", release["project"])
    eff = settings_of(c, p)
    classes = summary.get("classes")
    if classes is None:
        classes = classify(c, p, eff, sorted(shipped), [ticket.get("risk")]) if eff and shipped else []
    for check in summary["deferred"]:
        key = digest([release["id"], check])[:32]
        if c.get("deferral", key):
            continue
        c.put("deferral", key, dict(
            project=release["project"], release=release["id"], check=check, pins=release["manifest"]["pins"],
            version=release["manifest"]["version"], recorded=now(), ticket=ticket["id"], risk=ticket.get("risk"),
            classes=classes, paths=sorted(shipped), state="outstanding",
            mode="post_deploy" if check in release["manifest"].get("rollout", {}).get("post_deploy", [])
            else "periodic"))


# Owner configuration ------------------------------------------------------------------------------

def scope_of(c, p, entry, settings, clear):
    """The approval binds the request, both revisions and the escape ledger. Escapes and their ratchets
    change only with a new escape or through this RPC, so these determine everything reviewed."""
    eff = None if settings is None else validate(settings, p["policy"])
    history = escapes(c, p["id"])
    scope = dict(project=p["id"], expected=(entry or {}).get("rev", 0), project_revision=p["rev"],
                 settings=settings, effective=eff,
                 placed=None if settings is None else digest(placed(p["policy"], settings)),
                 current=entry, implementation=implementation(), clears=sorted(clear),
                 ledger=digest([e["id"] for e in history]))
    if rollout.enabled(p["policy"]):
        scope["rollout"] = digest(p["policy"])
    rows = ledger(c, p)
    review = dict(
        escapes=[dict(id=e["id"], check=e["check"], release=e["release"], version=e.get("version"),
                      state=e.get("state", "open"), ticket=e.get("ticket"), incident=e.get("incident"),
                      risk=e.get("risk"), classes=e.get("classes", [])) for e in history],
        ratchets=[dict(id=r["id"], check=r["check"], release=r["release"], paths=r["paths"], classes=r["classes"])
                  for r in ratchets(c, p["id"])],
        calibration=calibration(c, p["id"]),
        debt=dict(records=len(debt(rows)), releases=len({r["release"] for r in debt(rows)}),
                  checks=sorted({r["check"] for r in debt(rows)})))
    return scope, review


def configure(c, a):
    require(set(a) <= {"project", "expected", "settings", "approve", "clear"} and "settings" in a,
            "invalid_assurance")
    p = c.need("project", a["project"])
    entry = stored(c, p)
    require(type(a.get("expected")) is int and a["expected"] == (entry or {}).get("rev", 0), "stale_revision")
    settings = a["settings"]
    if settings is not None:
        validate(settings, p["policy"])
        if any(item["mode"] == "post_deploy" for item in settings.get("placement", {}).values()):
            require(rollout.enabled(p["policy"]), "post_deploy_requires_progressive_delivery", rollout.CONTROL)
    clear = a.get("clear", [])
    open_escapes = {e["id"] for e in escapes(c, p["id"], "open")}
    require(isinstance(clear, list) and len(set(clear)) == len(clear) and set(clear) <= open_escapes,
            "invalid_clear")
    # A release being installed or exposed as a canary resumes with the settings it was created under.
    require(not any(r["project"] == p["id"] and r["state"] in PENDING for r in c.all("release")),
            "pending_release", "wait for the installing or canary release to finish")
    scope, review = scope_of(c, p, entry, settings, clear)
    if "approve" not in a:
        return dict(scope=scope, review=review, approve=digest(scope), applied=False)
    if a["approve"] != digest(scope):
        history = [e["id"] for e in escapes(c, p["id"])]
        earlier = {digest(dict(scope, ledger=digest(history[:k]))) for k in range(len(history))}
        # Escapes are append-only. An approval of an earlier ledger missed a newer escape.
        require(a["approve"] not in earlier, "superseded", "an escape was recorded after the preview")
        raise Error("approval_changed")
    for eid in clear:
        item = c.need("escape", eid)
        c.put("escape", eid, dict(item, state="cleared", cleared_by=a["approve"], cleared_at=now()))
        # Acknowledging this specific escape retires its debt without inventing a passing run.
        row = c.get("deferral", digest([item["release"], item["check"]])[:32])
        if row and row.get("escape") == eid and row["state"] == "escaped":
            c.put("deferral", row["id"], dict(row, state="cleared", cleared_at=now()))
        if ratchet := c.get("assurance_ratchet", eid):
            c.put("assurance_ratchet", eid, dict(ratchet, state="cleared", cleared_by=a["approve"],
                                                 cleared_at=now()))
    if settings is None:
        if entry:
            c.delete("assurance", p["id"])
        result = None
    else:
        result = c.put("assurance", p["id"], dict(
            project=p["id"], settings=settings,
            approval=dict(digest=a["approve"], settings=digest(settings), placed=scope["placed"],
                          project_revision=p["rev"], actor=c.actor, at=now(),
                          **({"rollout": scope["rollout"]} if "rollout" in scope else {}))), (entry or {}).get("rev", 0))
    return dict(assurance=result, applied=True, cleared=sorted(clear))


# Read-only views ----------------------------------------------------------------------------------

def view(c, a):
    require(set(a) <= {"project", "ticket"}, "invalid_assurance")
    t = c.need("ticket", a["ticket"]) if "ticket" in a else None
    p = c.need("project", a.get("project") or t["project"])
    require(not t or t["project"] == p["id"], "wrong_project")
    entry = stored(c, p)
    rows = ledger(c, p)
    out = dict(project=p["id"], configured=entry is not None, revision=(entry or {}).get("rev", 0),
               calibration=calibration(c, p["id"]), ratchets=ratchets(c, p["id"]), escapes=escapes(c, p["id"]),
               debt=dict(releases=len({r["release"] for r in debt(rows)}), records=len(debt(rows))),
               trace=running(c, p["id"]))
    if entry is None:
        return dict(out, tier=None, effective=None, placement={},
                    note="No client quality policy. Every registered check blocks release.")
    eff = settings_of(c, p)
    if eff is None:
        return dict(out, tier=None, effective=None, placement={}, invalid=True)
    at = now()
    placement = {}
    for check in local_checks(p["policy"]):
        item = eff["placement"].get(check, {"mode": "blocking"})
        shown = dict(item, severity=item.get("severity", "high") if item["mode"] != "blocking" else None)
        if item["mode"] == "periodic":
            shown["cadence_seconds"] = item.get("cadence_seconds", DEFAULT_CADENCE)
            shown["constraints"] = constraints(p["policy"], eff, check, item)
        shown["debt"] = len(debt(rows, check))
        shown["budget"] = budget(eff, debt(rows, check), at)
        placement[check] = shown
    out.update(tier=eff["tier"], effective=eff, approved=approval_valid(p, entry), approval=entry.get("approval"),
               placement=placement, progressive=rollout.enabled(p["policy"]),
               agent_placement="shadow")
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
    result = dict(project=p["id"], records=rows, outstanding=len(debt(rows)), trace=running(c, p["id"]))
    eff = settings_of(c, p)
    if eff:
        result["budget"] = {check: budget(eff, debt(rows, check), now()) for check in sorted({r["check"] for r in rows})}
    return result


# Periodic verification against deployed releases --------------------------------------------------
#
# A trace is a persisted state machine. Each step runs at most one check, under a lease with a holder
# and an expiry that is renewed per step. The scheduler takes one step per tick. A crash leaves the
# lease to expire, and the next holder resumes from the persisted state.

def unfinished(c, project=None):
    """Running traces, read without scanning finished ones."""
    rows = c.db.execute("select data from records where kind='assurance_trace' "
                        "and json_extract(data, '$.state')='running'").fetchall()
    traces = sorted((json.loads(r[0]) for r in rows), key=lambda x: (x["started"], x["id"]))
    return [x for x in traces if project is None or x["project"] == project]


def trace_revision(trace):
    # Older controllers compare the stored revision directly with the project's integer revision.
    # A structured revision makes them supersede an unfamiliar trace instead of treating a new
    # phase as bisection. Finished records and public views still expose the project revision.
    revision = trace["revision"]
    if isinstance(revision, dict):
        if revision.get("format") == 2:
            return revision.get("project")
        if revision.get("format") == 3 and trace.get("phase") in ("baseline", "bisect", "history", "predecessor"):
            return revision.get("project")
    return revision


def running(c, project):
    trace = next(iter(unfinished(c, project)), None)
    return dict(trace, revision=trace_revision(trace)) if trace else None


def owes(c, project=None):
    """Projects with outstanding or escaped deferrals, read without scanning the ledger."""
    rows = c.db.execute("select distinct json_extract(data, '$.project') from records where kind='deferral' "
                        "and json_extract(data, '$.state') in ('outstanding','escaped') "
                        "and json_extract(data, '$.mode') is not 'post_deploy'").fetchall()
    found = {r[0] for r in rows}
    return found if project is None else project in found


def lease_seconds(p):
    # Longer than one run: the command's own timeout plus packaging and readback.
    timeout = p["policy"].get("timeout", 90)
    timeout = min(timeout, 300) if isinstance(timeout, (int, float)) and timeout > 0 else 300
    return int(timeout) + 600


def leased(trace, holder):
    lease = trace.get("lease") or {}
    return lease.get("holder") not in (None, holder) and lease.get("expires", 0) > now()


def take(c, trace, holder, p):
    require(not leased(trace, holder), "busy", "another holder is tracing this project")
    return c.put("assurance_trace", trace["id"], dict(trace, lease=dict(holder=holder, expires=now() + lease_seconds(p))),
                 trace["rev"])


def start(c, p, check, holder):
    """Trace the active release first, then audit deferred pins or localize an active failure."""
    current = next((x for x in unfinished(c, p["id"]) if x["check"] == check), None)
    if current:
        return current
    active = c.need("release", c.need("deployment", p["id"])["active"])
    rows = [r for r in debt(ledger(c, p), check) if r.get("mode") != "post_deploy"]
    before = [r for r in rows if r["position"] <= list(position(active))]
    after = [r for r in rows if r["position"] > list(position(active))]  # Rolled back after exposure.
    chain = []
    for row in before:
        if row["release"] not in chain:
            chain.append(row["release"])
    if not chain or chain[-1] != active["id"]:
        chain.append(active["id"])
    # Test the actual predecessor rather than assuming this baseline still passes.
    baseline = c.need("release", chain[0])["manifest"].get("previous") if before else None
    watch = c.get("assurance_watch", p["id"], dict(checks={}))
    trace = dict(project=p["id"], check=check, state="running", active=active["id"],
                 revision=dict(project=p["rev"], format=2),
                 deferrals=[r["id"] for r in before], chain=chain, baseline=baseline, phase="active",
                 rolled_back=[r["id"] for r in after], lo=0, hi=len(chain) - 1, runs=[], started=now(),
                 cadence_mark=watch["checks"].get(check), lease=dict(holder=holder, expires=now() + lease_seconds(p)))
    c.put("assurance_watch", p["id"], dict(watch, checks=dict(watch["checks"], **{check: now()})))
    return c.put("assurance_trace", uid(), trace)


def measure(c, p, release_id, check):
    """One check against one release's deployed source pins. Never against mirror heads."""
    import delivery_baseline

    release = c.need("release", release_id)
    try:
        test, = delivery_baseline.run_at(c, p, release["manifest"]["pins"], [check])
    except Error as exc:
        if exc.code == "superseded":
            raise
        return dict(release=release_id, state="unavailable", reason=exc.code, at=now())
    state = test["state"]
    return dict(release=release_id, pins=release["manifest"]["pins"], at=now(),
                # Only an observed failure is evidence of a defect. A skipped, inconclusive or unknown
                # result says nothing about the release and must not become an escape.
                state=state if state in ("passed", "failed") else "unavailable",
                observed=state, log_ref=test.get("log_ref"), rc=test.get("rc"),
                evidence={k: test[k] for k in ("observed", "missing", "elapsed") if k in test})


def target_of(trace):
    phase = trace["phase"]
    if phase == "active":
        return trace["active"]
    if phase == "baseline":
        return trace["baseline"]
    if phase == "history":
        return trace["remaining"][0]
    if phase == "predecessor":
        return trace["previous"]
    if phase == "rolled_back":  # Resume a trace started by an older controller.
        return trace["rolled_back_releases"][0]
    return trace["chain"][(trace["lo"] + trace["hi"]) // 2]


def current_trace(c, trace):
    project = trace["project"]
    return (c.need("project", project)["rev"] == trace_revision(trace)
            and c.get("deployment", project, {}).get("active") == trace["active"])


def audit_order(c, trace, cursor):
    """Visit outstanding releases before open incidents. Rotate past a previous failed comparison."""
    rows = [c.need("deferral", key) for key in trace["deferrals"] + trace["rolled_back"]]
    ids = [r["release"] for r in rows]
    if cursor.get("after") in ids:
        offset = ids.index(cursor["after"]) + 1
        rows = rows[offset:] + rows[:offset]
    rows.sort(key=lambda r: (r["release"] != cursor.get("retry"), r["state"] == "escaped"))
    failed = trace["runs"][0]["state"] == "failed"
    return [r["release"] for r in rows if failed or r["release"] != trace["active"]]


def step(c, trace_id, holder):
    """Run at most one measurement and persist the result. Returns the trace."""
    trace = c.need("assurance_trace", trace_id)
    if trace["state"] != "running":
        return trace
    require(not leased(trace, holder), "busy", "another holder is tracing this project")
    p = c.need("project", trace["project"])
    if not current_trace(c, trace) or trace["check"] not in local_checks(p["policy"]):
        return finish(c, trace, "superseded")
    target = target_of(trace)
    # Renew the lease immediately before the run and keep it durable while the writer is released.
    trace = take(c, trace, holder, p)
    c.commit()
    result = measure(c, p, target, trace["check"])
    trace = c.need("assurance_trace", trace_id)
    if (trace.get("lease") or {}).get("holder") != holder or trace["state"] != "running":
        return trace  # Another holder took over after the lease expired. Its result stands.
    trace = dict(trace, runs=[*trace["runs"], result])
    if not current_trace(c, trace):  # The writer was released during measurement.
        return finish(c, trace, "superseded")
    state = result["state"]
    phase = trace["phase"]
    if phase == "active":
        watch = c.get("assurance_watch", p["id"], {})
        cursor = watch.get("audit", {}).get(trace["check"], {})
        # Localize the first active failure promptly. Bisecting the same failure on every
        # invocation could leave a different regression between two passing releases unseen.
        if state != "failed" or cursor.get("failed") == target:
            remaining = audit_order(c, trace, cursor)
            if not remaining and state == "unavailable":
                return finish(c, trace, "unavailable")
            return history(c, trace, remaining)
        if not trace["deferrals"]:
            return finish(c, trace, "no_debt")
        if trace["baseline"]:
            if len(trace["runs"]) >= MAX_RUNS:
                return finish(c, trace, "inconclusive")
            return save(c, dict(trace, phase="baseline"))
        trace = dict(trace, phase="bisect")
    elif phase == "baseline":
        if state == "failed":
            return finish(c, trace, "baseline_failing")
        if state != "passed":
            return finish(c, trace, "inconclusive")
        trace = dict(trace, phase="bisect")
    elif phase == "predecessor":
        return attribute(c, trace, trace["failed"])
    elif phase in ("history", "rolled_back"):
        if state != "passed":
            trace["after"] = target
        if state == "failed":
            return attribute(c, trace, target)
        remaining = trace.get("remaining", trace.get("rolled_back_releases"))
        return history(c, trace, remaining[1:])
    else:
        mid = (trace["lo"] + trace["hi"]) // 2
        if state == "passed":
            trace = dict(trace, lo=mid + 1)
        elif state == "failed":
            trace = dict(trace, hi=mid)
        else:
            return finish(c, trace, "inconclusive")
    if trace["lo"] >= trace["hi"]:
        return attribute(c, trace, trace["chain"][trace["lo"]])
    if len(trace["runs"]) >= MAX_RUNS:
        return finish(c, trace, "inconclusive")
    return save(c, dict(trace, phase="bisect"))


def history(c, trace, remaining):
    """Audit earlier and rolled-back exposures even when the active release passes."""
    if remaining and len(trace["runs"]) < MAX_RUNS:
        if remaining[0] == trace["active"]:
            # Already measured at the beginning of this trace. Check its own predecessor.
            return attribute(c, dict(trace, after=trace["active"]), trace["active"])
        return save(c, dict(trace, phase="history", remaining=remaining))
    if any(run["state"] == "unavailable" for run in trace["runs"]):
        return finish(c, trace, "inconclusive")
    if not remaining and trace["runs"][0]["state"] == "failed":
        return finish(c, trace, "no_debt")
    return finish(c, trace, "partial" if remaining else "passed")


def attribute(c, trace, failed):
    """Bisection candidates can be separated by non-deferred releases or rollbacks."""
    previous = c.need("release", failed)["manifest"].get("previous")
    if not previous:
        return finish(c, trace, "inconclusive")
    observed = {run["release"]: run["state"] for run in trace["runs"]}
    if previous not in observed and len(trace["runs"]) < MAX_RUNS:
        return save(c, dict(trace, phase="predecessor", previous=previous, failed=failed))
    if previous not in observed and MAX_RUNS >= 3:
        # The failed target used the last available measurement. Recheck it first next
        # time so its own predecessor fits in the same trace, even after a restart.
        trace["retry"] = failed
    if observed.get(previous) == "failed":
        return finish(c, trace, "baseline_failing")
    if observed.get(previous) != "passed":
        return finish(c, trace, "inconclusive")
    return finish(c, trace, "escape", responsible=failed)


def save(c, trace):
    # An older controller must supersede a sweep that began with a failing active release.
    revision = dict(project=trace_revision(trace), format=3)
    return c.put("assurance_trace", trace["id"], dict(trace, revision=revision))


def finish(c, trace, outcome, responsible=None):
    p = c.need("project", trace["project"])
    check = trace["check"]
    rows = {r["id"]: r for r in debt(ledger(c, p), check)
            if r["id"] in trace["deferrals"] or r["id"] in trace.get("rolled_back", [])}
    row = next((r for r in rows.values() if r["release"] == responsible), None)
    if outcome == "escape" and not row:
        outcome = "no_debt"
    report = dict(outcome=outcome, finished=now(), revision=trace_revision(trace))
    if outcome != "superseded":
        passed = {run["release"]: run["pins"] for run in trace["runs"] if run["state"] == "passed"}
        verified = [r for r in rows.values() if r["status"] == "outstanding"
                    and passed.get(r["release"]) == r["pins"]]
        how = "bisection" if trace["runs"][0]["state"] == "failed" and "remaining" not in trace else "periodic"
        report["verified"] = clear(c, verified, how)
    if outcome == "escape":
        report["responsible"] = responsible
        report["escape"] = escape(c, p, check, c.need("release", responsible), row, trace)
    elif outcome in ("no_debt", "baseline_failing", "inconclusive"):
        # No ratchet and no escape: the evidence cannot name a deferred change.
        report["incident"] = incident(c, p, check, trace, outcome)
    watch = c.get("assurance_watch", p["id"], dict(checks={}))
    marks = dict(watch["checks"])
    audit = dict(watch.get("audit", {}))
    if outcome != "superseded":
        # This cursor can only change measurement order. Every result still needs fresh evidence.
        cursor = {k: trace[k] for k in ("after", "retry") if k in trace}
        if trace["runs"][0]["state"] == "failed":
            cursor["failed"] = trace["active"]
        if cursor:
            audit[check] = cursor
        else:
            audit.pop(check, None)
    elif trace.get("cadence_mark") is not None:
        marks[check] = trace["cadence_mark"]
    else:
        marks.pop(check, None)
    if outcome == "partial":
        marks[check] = 0
        c.wake_by(now())
    c.put("assurance_watch", p["id"], dict(watch, checks=marks, audit=audit))
    state = "superseded" if outcome == "superseded" else "finished"
    return c.put("assurance_trace", trace["id"], dict(trace, **report, state=state, lease=None))


def clear(c, rows, how):
    verified = []
    for row in rows:
        current = c.need("deferral", row["id"])
        if current["state"] != "verified":
            c.put("deferral", row["id"], dict(current, state="verified", verified_by=how, verified_at=now()))
            verified.append(row["id"])
    return verified


def incident(c, p, check, trace, kind):
    import work

    release = c.need("release", trace["active"])
    key = digest([p["id"], check, kind, trace["active"]])
    ticket = work.submit(c, dict(
        project=p["id"], source="assurance", kind="incident", dedup=key,
        title=f"Periodic check {check} {kind.replace('_', ' ')} on release {release['manifest']['version']}",
        value=f"Restore the outcome checked by {check} in production"),
        incident=dict(id=key, provider="assurance", release=trace["active"], state=kind, at=now(), metric=check))
    return ticket["id"]


def escape(c, p, check, release, row, trace):
    """One incident per check and release. A later independent regression has its own evidence."""
    import work

    key = digest([p["id"], check, release["id"]])
    if existing := c.get("escape", key):
        return existing
    eff = settings_of(c, p)
    item = (eff or {}).get("placement", {}).get(check, {})
    ticket = work.submit(c, dict(
        project=p["id"], source="assurance", kind="incident", dedup=key,
        title=f"Deferred check {check} failed from release {release['manifest']['version']}",
        value=f"Restore the outcome checked by {check} in production"),
        incident=dict(id=key, provider="assurance", release=release["id"], state="escape", at=now(),
                      metric=check, severity=item.get("severity", "high"),
                      commit=",".join(sorted(release["manifest"]["pins"].values()))))
    paths = (row or {}).get("paths", [])
    # Record the judgment as it was made. A deferred change matched no hard-to-undo class when it was
    # placed, so every escape ratchets; the classes it matches under today's globs are recorded too.
    entry = c.put("escape", key, dict(
        project=p["id"], check=check, release=release["id"], version=release["manifest"]["version"],
        pins=release["manifest"]["pins"], ticket=(row or {}).get("ticket"), risk=(row or {}).get("risk"),
        classes=(row or {}).get("classes", []),
        classes_now=classify(c, p, eff, paths, [(row or {}).get("risk")]) if eff and paths else [],
        paths=paths, incident=ticket["id"], runs=trace["runs"], trace=trace["id"], recorded=now(), state="open"))
    if row:
        current_row = c.need("deferral", row["id"])
        c.put("deferral", row["id"], dict(current_row, state="escaped", escape=key))
    c.put("assurance_ratchet", key, dict(
        project=p["id"], escape=key, check=check, release=release["id"], paths=paths,
        classes=sorted(set(entry["classes"]) | set(entry["classes_now"])), state="active", created=now()))
    return entry


def periodic(c, a):
    """Owner RPC: resume or start traces and run them to completion, respecting another holder's lease."""
    require(c.role == c.actor == "owner", "denied")
    require(set(a) <= {"project", "check"}, "invalid_assurance")
    p = c.need("project", a["project"])
    require(c.get("deployment", p["id"], {}).get("active"), "no_active_release")
    holder = "rpc:" + (c.request or uid())
    if "check" in a:
        require(a["check"] in local_checks(p["policy"]), "unknown_check")
        selected = [a["check"]]
    else:
        selected = sorted({r["check"] for r in debt(ledger(c, p)) if r.get("mode") != "post_deploy"}
                          & set(local_checks(p["policy"])))
    results = []
    for current in unfinished(c, p["id"]):
        require(not leased(current, holder), "busy", "another holder is tracing this project")
        results.append(complete(c, current["id"], holder))
        selected = [x for x in selected if x != current["check"]]
    for check in selected:
        results.append(complete(c, start(c, p, check, holder)["id"], holder))
    return dict(project=p["id"], release=c.need("deployment", p["id"])["active"],
                results=[dict(t, revision=trace_revision(t)) for t in results])


def complete(c, trace_id, holder):
    trace = c.need("assurance_trace", trace_id)
    try:
        # The first step may take over an expired lease. If the writer changed hands
        # during our measurement, return its state without trying to acquire it again.
        while trace["state"] == "running":
            trace = step(c, trace_id, holder)
            c.commit()
            if (trace.get("lease") or {}).get("holder") != holder:
                break
    except BaseException:
        release(c, trace_id, holder)
        raise
    return trace


def release(c, trace_id, holder):
    """Drop an interrupted step and hand the lease back, so the next holder resumes at once."""
    c.db.rollback()
    c.lock()
    trace = c.get("assurance_trace", trace_id)
    if trace and (trace.get("lease") or {}).get("holder") == holder:
        c.put("assurance_trace", trace_id, dict(trace, lease=None))
    c.commit()


def due(c, p):
    """The most overdue check with debt, by cadence since its last trace or its oldest deferral."""
    eff = settings_of(c, p)
    watch = c.get("assurance_watch", p["id"], {}).get("checks", {})
    rows = [r for r in debt(ledger(c, p)) if r.get("mode") != "post_deploy"]
    best = None
    for check in sorted({r["check"] for r in rows} & set(local_checks(p["policy"]))):
        cadence = (eff or {}).get("placement", {}).get(check, {}).get("cadence_seconds", DEFAULT_CADENCE)
        since = watch.get(check)
        if since is None:
            since = min(r["recorded"] for r in rows if r["check"] == check)
        when = now() if since == 0 else since + cadence
        if best is None or when < best[0]:
            best = (when, check)
    return best


def schedule(c):
    """One measurement per tick, for at most one project. A failure never holds up dispatch."""
    if c.need("system", "instance")["paused"]:  # Dispatch may have released the writer.
        return
    traces = unfinished(c)
    indebted = owes(c)
    if not traces and not indebted:
        return  # No debt and nothing to resume: no ledger scan.
    holder = "tick:" + uid()
    chosen = None
    c.db.execute("SAVEPOINT assurance_watch")
    try:
        items = []
        for project in sorted(indebted | {x["project"] for x in traces}):
            if not c.get("deployment", project, {}).get("active"):
                continue
            open_traces = [x for x in traces if x["project"] == project]
            if open_traces:
                # Resume before starting anything new for this project.
                free = [x for x in open_traces if not leased(x, holder)]
                if free:
                    items.append((0, project, free[0]["id"], None))
                else:
                    c.wake_by(min(x["lease"]["expires"] for x in open_traces))
            elif found := due(c, c.need("project", project)):
                items.append((found[0], project, None, found[1]))
        if items:
            chosen = min(items, key=lambda x: (x[0], x[1]))
            c.wake_by(chosen[0])
            if chosen[0] > now():
                chosen = None
        if chosen and any(x["state"] == "running" and x["updated"] + 600 > now() for x in c.all("proof")):
            # Candidate verification has the verifier first.
            c.wake_by(now() + 300)
            chosen = None
        if chosen and chosen[2] is None:
            chosen = (*chosen[:2], start(c, c.need("project", chosen[1]), chosen[3], holder)["id"], chosen[3])
    except (Error, OSError, ValueError, TypeError, KeyError) as exc:
        c.db.execute("ROLLBACK TO assurance_watch")
        c.event("assurance.deferred", "schedule",
                dict(reason=exc.code if isinstance(exc, Error) else type(exc).__name__))
        chosen = None
    finally:
        c.db.execute("RELEASE assurance_watch")
    if not chosen:
        return
    project, trace_id = chosen[1], chosen[2]
    # Running a check releases the writer, so the lease is committed first. A failure rolls back
    # only this step and hands the lease back.
    c.commit()
    try:
        trace = step(c, trace_id, holder)
        if trace["state"] == "running" and (trace.get("lease") or {}).get("holder") == holder:
            # The tick holds the lease for one step only. The next tick continues at once.
            c.put("assurance_trace", trace_id, dict(trace, lease=None))
            c.wake_by(now())
    except (Error, OSError, ValueError, TypeError, KeyError) as exc:
        release(c, trace_id, holder)
        c.event("assurance.deferred", project,
                dict(trace=trace_id, reason=exc.code if isinstance(exc, Error) else type(exc).__name__))


def handle(c, op, a):
    if op in ("check.predict", "check.calibration"):
        import check_placement
        return (check_placement.predict if op == "check.predict" else check_placement.calibration)(c, a)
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
