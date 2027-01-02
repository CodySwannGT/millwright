"""Advisory scheduler observations. No admission, policy or routing authority."""

import json
from collections import Counter, defaultdict

from core import digest, now, require, safe
from operations import FRICTION as OPS

QUEUE = {"submitted", "ready", "repair", "refined"}
HISTORY = 16
TICKETS = 512
SAMPLES = 64

# Never put ticket-supplied fragments or unrecognized strings in telemetry.
CATEGORIES = {
    "authorization": {"authorization", "scope_denied", "profile_denied", "controller_advice_only",
                      "start_waiting", "start_outside", "start_not_chosen", "start_ready_is_default", "start_budget",
                      "start_risk", "start_chain", "prepare_not_approved"},
    "hold": {"held", "on_hold"},
    "inventory": {"incomplete_inventory"},
    "tracker": {"tracker_incomplete", "reconciliation", "start_unread"},
    "requirements": {"missing_value", "missing_scope", "missing_acceptance", "missing_risk",
                     "unverified_acceptance", "source_changed", "invalid_scope", "missing_recovery", "missing_budget", "prd_revision", "prd_coverage"},
    "attempt_limit": {"attempt_limit"},
    "worker": {"revoked", "commission_required", "no_agent", "agent_stuck", "agent_uncapped"},
    "capacity": {"capacity", "worker_busy", "machine_busy", "start_day", "agent_limit"},
    "verification": {"ci_backpressure"},
}
STATIC = {r: category for category, reasons in CATEGORIES.items() for r in reasons}


def category(reason):
    if reason.endswith((":unknown dependency", ":declined dependency", ":not integrated", ":absent from target")):
        return "dependency"
    if reason.startswith(("decision:", "question:")):
        return "decision"
    if reason.startswith("conflict:"):
        return "conflict"
    return STATIC.get(reason, "other")


def advance(row, categories, ticket_rev, generation, at, outcome):
    """Update only on edges. One category can continue through another category's resolution."""
    opened = row["open"]
    changed = row.get("ticket_rev") != ticket_rev or row.get("generation") != generation
    if not changed and categories == opened.keys():
        return False
    for code in sorted(opened.keys() - categories):
        item = opened.pop(code)
        totals = row["counts"][code]
        totals[outcome] += 1
        elapsed = at - item["started"]
        if elapsed < 0 or item["generation"] != generation:
            elapsed = None
            totals["unmeasured"] += 1
        else:
            totals["delay_seconds"] += elapsed
            totals["delayed"] += int(elapsed > 0)
        row["history"].append(dict(item, ended=at, outcome=outcome, seconds=elapsed))
    row["history"] = row["history"][-HISTORY:]
    for code in sorted(categories - opened.keys()):
        totals = row["counts"].setdefault(
            code, dict(episodes=0, cleared=0, cancelled=0, departed=0, delay_seconds=0,
                       delayed=0, unmeasured=0, necessary=0, avoidable=0)
        )
        totals["episodes"] += 1
        row["sequence"] += 1
        opened[code] = dict(category=code, episode=row["sequence"], started=at, generation=generation)
    row.update(ticket_rev=ticket_rev, generation=generation)
    return True


def observe(c, t, reasons):
    """Sample the scheduler's own eligibility check, never a status or explain request."""
    active = t["state"] in QUEUE and not t.get("attempt") and not t.get("external_closed")
    key = digest([c.instance, t["project"], t["id"]])
    row = c.get("friction", key)
    if not active and not (row and row["open"]):
        return
    system = c.need("system", "instance")
    if not system["autonomous"] or system["paused"]:
        return
    if row is None:
        row = dict(project=t["project"], ticket=t["id"], open={}, history=[], counts={}, sequence=0)
    categories = {category(reason) for reason in reasons} if active else set()
    cancelled = t["state"] in ("cancelled", "rejected") or t.get("external_closed")
    outcome = "cleared" if active else ("cancelled" if cancelled else "departed")
    stamp = now()
    if cancelled:
        stamp = min(stamp, t["updated"])
    if advance(row, categories, t["rev"], system["rev"], stamp, outcome):
        c.put("friction", key, row, row.get("rev", 0))


def report(c, project):
    """Bound materialization and response size. Surface incomplete coverage explicitly."""
    safe(project)
    system = c.need("system", "instance")
    mode = "paused" if system["paused"] else ("autonomous" if system["autonomous"] else "manual")
    rows = c.db.execute(
        "SELECT data FROM records WHERE kind='friction' AND json_extract(data,'$.project')=? "
        "ORDER BY rowid DESC LIMIT ?", (project, TICKETS + 1)
    ).fetchall()
    groups = defaultdict(Counter)
    current = historical = affected = repeated = pending = total = 0
    samples = []
    at = now()
    for record in rows[:TICKETS]:
        row = json.loads(record[0])
        observed = mode == "autonomous" and row["generation"] == system["rev"]
        if row["open"] and observed:
            observed = c.get("ticket", row["ticket"], {}).get("rev") == row["ticket_rev"]
        current += int(bool(row["open"]) and observed)
        pending += int(bool(row["open"]) and not observed)
        affected += bool(row["counts"])
        historical += bool(row["history"])
        repeated += any(v["episodes"] > 1 for v in row["counts"].values())
        for code, counts in row["counts"].items():
            group = groups[code]
            group.update(counts)
            group["affected_tickets"] += 1
            group["repeated_tickets"] += int(counts["episodes"] > 1)
            group["repeat_episodes"] += counts["episodes"] - 1
            group["current_tickets"] += int(code in row["open"] and observed)
            group["unreviewed"] += counts["episodes"] - counts["necessary"] - counts["avoidable"]
            if code in row["open"] and observed:
                opened = row["open"][code]
                if at >= opened["started"] and opened["generation"] == system["rev"]:
                    group["open_age_seconds"] += at - opened["started"]
                else:
                    group["age_unknown"] += 1
            group["unconfirmed_tickets"] += int(code in row["open"] and not observed)
            group["historical_tickets"] += int(counts["episodes"] > int(code in row["open"]))
            total += counts["episodes"]
        for item in (*row["open"].values(), *reversed(row["history"])):
            if len(samples) >= SAMPLES:
                break
            outcome = item.get("outcome", "open" if observed else "unconfirmed")
            measurable = item["generation"] == system["rev"] and at >= item["started"]
            age = at - item["started"] if outcome == "open" and measurable else None
            samples.append(dict(
                id=row["id"], rev=row["rev"], category=item["category"], episode=item["episode"],
                started=item["started"], ended=item.get("ended"), outcome=outcome,
                seconds=item.get("seconds"), open_age_seconds=age, classification=item.get("classification")
            ))
    return dict(
        advisory=True, mode=mode, coverage="observed" if mode == "autonomous" and rows else "unobserved",
        sampled_tickets=min(len(rows), TICKETS), truncated=len(rows) > TICKETS,
        affected_tickets=affected, current_tickets=current, unconfirmed_tickets=pending,
        historical_tickets=historical, repeated_tickets=repeated, by_category=dict(groups),
        episodes=samples, omitted_episodes=total - len(samples),
    )


def handle(c, op, a):
    require(c.role == "owner", "denied")
    require(op == "friction.review" and set(a) == {
        "project", "id", "episode", "expected", "classification", "evidence"
    }, "invalid_review")
    label, evidence = a["classification"], a["evidence"]
    require(label in ("avoidable", "necessary") and type(a["episode"]) is int
            and type(a["expected"]) is int and isinstance(evidence, str)
            and evidence.strip() and len(evidence.encode()) <= 2048, "invalid_review")
    row = c.get("friction", safe(a["id"]))
    require(row and row["project"] == safe(a["project"]), "scope")
    require(row["rev"] == a["expected"], "stale_revision")
    item = next((i for i in (*row["open"].values(), *row["history"]) if i["episode"] == a["episode"]), None)
    require(item, "unknown_episode")
    totals = row["counts"][item["category"]]
    if item.get("classification"):
        totals[item["classification"]] -= 1
    totals[label] += 1
    item.update(classification=label, evidence=digest(evidence.strip().encode()))
    saved = c.put("friction", row["id"], row, a["expected"])
    return dict(id=row["id"], rev=saved["rev"], episode=item["episode"], classification=label,
                evidence_sha256=item["evidence"], advisory=True)
