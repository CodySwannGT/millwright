"""Ticket-linked external work, prospective predictions and resumable evidence."""
from collections import defaultdict
from statistics import mean
import re
import json

from core import digest, require, safe
import economy
import economy_routes
from operations import FEEDBACK as OPS


def counter(row):
    require(isinstance(row, dict) and {"input", "output"} <= set(row) <= set(economy.KINDS)
            and all(type(v) is int and 0 <= v < 2**63 for v in row.values()), "invalid_counter")
    return sum(row.values())


def native_streams(c):
    return {digest(("codex/" + session).encode()) for (session,) in c.db.execute(
        """SELECT json_extract(data,'$.session') FROM records
           WHERE kind='attempt' AND json_type(data,'$.session')='text'""")}


def identity(a):
    require(re.fullmatch("[0-9a-f]{64}", safe(a["stream"])), "invalid_stream")
    require(isinstance(a["model"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", a["model"]),
            "invalid_model")


def usage(c, t, a, *, metered=False):
    require(set(a) == {"ticket", "stream", "stage", "model", "start", "end"}
            and a["stage"] in ("plan", "implement", "review", "repair"), "invalid_usage")
    identity(a)
    if not metered:
        require(not c.get("active_meter", a["stream"]) and not c.get("effort", t["id"]), "meter_managed")
    start, end = a["start"], a["end"]
    require(counter(end) > counter(start) and start.keys() == end.keys()
            and all(end[k] >= v for k, v in start.items()), "invalid_interval")
    key = digest([a["stream"], start, end])
    old = c.get("external_usage", key)
    if old:
        require(all(old[k] == v for k, v in a.items()), "interval_conflict")
        return old
    require(a["stream"] not in native_streams(c), "worker_session")
    for prior in c.all("external_usage"):
        if prior["stream"] == a["stream"]:
            require(prior["end"].keys() == start.keys() and (
                all(start[k] >= prior["end"][k] for k in start)
                or all(end[k] <= prior["start"][k] for k in start)), "interval_conflict")
    tokens = {k: end[k] - v for k, v in start.items()}
    rates = (t.get("frozen") or t["forecast"])["pricing"]
    return c.put("external_usage", key, dict(a, project=t["project"], tokens=tokens,
                 api_equivalent=economy.equivalent(tokens, a["model"], rates)), 0)


def external(c, tickets):
    rows = [r for r in c.all("external_usage") if r["ticket"] in tickets]
    workers = native_streams(c) if rows else set()
    valid = [r for r in rows if r["stream"] not in workers]
    counts = defaultdict(int)
    for row in valid:
        for k, v in row["tokens"].items():
            counts[k] += v
    values = [r["api_equivalent"] for r in valid]
    return dict(receipts=len(valid), excluded=len(rows)-len(valid), measured=dict(counts) if valid else None,
                api_equivalent=sum(values) if values and None not in values else None,
                scope="reported external intervals only", stages=sorted({r["stage"] for r in valid}))


def plan(c, t, a):
    endpoint = a.get("endpoint", "completion")
    require(endpoint == ("review" if t.get("review_target") else "completion"), "invalid_prediction")
    require(set(a) - {"expected", "endpoint"} == {"ticket", "revision", "profile", "probability", "tokens"}
            and type(a.get("expected", 0)) is int and not t["tries"] and t["state"] in ("submitted", "refined")
            and economy.numeric(a["probability"]) and a["probability"] <= 1
            and safe(a["profile"]) in economy._options(t), "invalid_prediction")
    counter(a["tokens"])
    p = c.need("profile", a["profile"])
    return c.put("prediction", t["id"], dict(project=t["project"], ticket=t["id"],
                 version=t.get("version", 0), profile=p["id"], profile_revision=p["rev"],
                 model=p.get("model"), effort=p.get("effort"), probability=a["probability"],
                 tokens=a["tokens"], **({"endpoint": endpoint} if endpoint == "review" else {})), a.get("expected", 0))


def prediction(c, t):
    row = c.get("prediction", t["id"])
    if row and row["version"] == t.get("version", 0) and not t["tries"]:
        if c.get("profile", row["profile"], {}).get("rev") == row["profile_revision"]:
            return row
    return None


def coverage(c, project, sample):
    """Most recent finished implementation tickets, including suspended and cancelled work."""
    rows = c.db.execute("""
        SELECT t.id FROM records t WHERE t.kind='ticket'
        AND json_extract(t.data,'$.project')=? AND json_extract(t.data,'$.role')='implementation'
        AND (json_extract(t.data,'$.state') IN ('completed','suspended','cancelled','rejected')
             OR json_extract(t.data,'$.review_handoff') IS NOT NULL)
        AND json_extract(t.data,'$.tries')>0 ORDER BY t.rowid DESC LIMIT ?""", (project, sample))
    selected = {r[0] for r in rows}
    if not selected:
        return dict(sample=0, requested=sample, predicted=0, measured=0, priced=0, handoff=0, external=0, confirmed=0)
    attempts = defaultdict(list)
    for r in c.all("reservation"):
        if r["ticket"] in selected:
            attempts[r["ticket"]].append(r)
    notes = {n["ticket"] for n in c.all("handoff")}
    workers = native_streams(c)
    outside = {r["ticket"] for r in c.all("external_usage") if r["stream"] not in workers}
    evidence = dict(sample=len(selected), requested=sample, predicted=0, measured=0, priced=0,
                    handoff=len(notes & selected), external=len(outside & selected), confirmed=0)
    for items in attempts.values():
        first = min(items, key=lambda r: (r["ticket_revision"], r["at"]))
        evidence["predicted"] += int(bool(first.get("prediction")))
        evidence["confirmed"] += int(all(r.get("settings", {}).get("model", {}).get("status") == "confirmed"
                                         for r in items))
        if all(r.get("coverage") == "reported" for r in items):
            evidence["measured"] += 1
            evidence["priced"] += int(not any(r.get("unpriced") for r in items))
    return evidence


def assess(row, items, ticket=None):
    first = min(items, key=lambda r: (r["ticket_revision"], r["at"]))
    plan = first.get("prediction")
    excluded = None
    review = bool(plan and plan.get("endpoint") == "review")
    handoff = ticket.get("review_handoff") if review else None
    missed = review and ticket["state"] in ("cancelled", "suspended", "rejected")
    if review and ticket.get("review_submission") and not handoff:
        excluded = "review_unobserved"
    elif row["unused"] or (row["pending"] and not (handoff or missed)):
        excluded = "pending_or_unused"
    elif not plan:
        excluded = "no_prediction"
    elif (plan["profile"], plan["profile_revision"]) != (row["profile"], row["revision"]):
        excluded = "different_route"
    elif any(first.get("settings", {}).get(k, {}).get("status") != "confirmed"
             for k in ("model", "effort") if plan.get(k)):
        excluded = "unconfirmed_settings"
    success = row["accepted"] and row["attempts"] == 1
    measured = all(r.get("coverage") == "reported" for r in items)
    score = dict(ticket=row["ticket"], first_pass=success if not row["pending"] and not row["unused"] else None,
                 repaired=row["attempts"] > 1, corrected=row["corrected"], excluded=excluded,
                 route=row["profile"], revision=row["revision"], settings=first.get("settings"),
                 recommendation=plan, attempts=row["sequence"], observed_tokens=row["tokens"] if measured else None,
                 factory_tokens=sum(first["forecast"]["tokens"].values()),
                 equivalent_usd=row["cost"] if row["known"] else None,
                 probability=None, squared_error=None, error=None, factory=None)
    if review:
        success = bool(handoff) and handoff["attempt"] == first["id"] and not row["corrected"]
        score["review_first_pass"] = None if excluded else success
    if not excluded:
        score.update(probability=plan["probability"], squared_error=(plan["probability"] - int(success)) ** 2)
        if measured:
            score.update(error=row["tokens"] - sum(plan["tokens"].values()),
                         factory=row["tokens"] - score["factory_tokens"])
    return score


def summarize(c, project, ticket=None):
    import outcome_evidence
    episodes = economy_routes.history(c, project)
    attempts = defaultdict(list)
    for r in c.all("reservation"):
        if r["project"] == project:
            attempts[r["ticket"]].append(r)
    def assessment(row):
        items = attempts[row["ticket"]]
        reviewing = any((r.get("prediction") or {}).get("endpoint") == "review" for r in items)
        return assess(row, items, c.need("ticket", row["ticket"]) if reviewing else None)

    if ticket is not None:
        require(c.need("ticket", safe(ticket))["project"] == project, "wrong_project")
        episode = next((e for e in episodes if e["ticket"] == ticket), None)
        return dict(project=project, ticket=ticket, grants_execution=False,
                    execution=assessment(episode) if episode else None,
                    external=external(c, {ticket}))
    groups = defaultdict(list)
    omitted = defaultdict(int)
    for row in episodes:
        item = assessment(row)
        if item["excluded"]:
            omitted[item["excluded"]] += 1
        else:
            groups[row["profile"], row["revision"], "review_first_pass" in item].append(item)
    results, reviews = [], []
    for (profile, rev, review), group in sorted(groups.items()):
        observed = [v for v in group if v["error"] is not None]
        scores = reviews if review else results
        endpoint = "review_first_pass" if review else "first_pass"
        scores.append(dict(profile=profile, revision=rev, scored=len(group), measured=len(observed),
            predicted=mean(v["probability"] for v in group), first_pass=mean(v[endpoint] for v in group),
            brier=mean(v["squared_error"] for v in group), repairs=sum(v["repaired"] for v in group),
            corrections=sum(v["corrected"] for v in group),
            planner_mae=mean(abs(v["error"]) for v in observed) if observed else None,
            factory_mae=mean(abs(v["factory"]) for v in observed) if observed else None,
            underestimates=sum(v["error"] > 0 for v in observed),
            worst=max(group, key=lambda v: v["squared_error"])["ticket"]))
    return dict(tickets=len(episodes), unpriced_or_missing=sum(not row["known"] for row in episodes),
                excluded=dict(omitted), forecasts=results, review_forecasts=reviews, grants_execution=False,
                independent=outcome_evidence.summary(c, project))


def shared(c, t):
    rows = c.db.execute("""
        SELECT data FROM records WHERE kind='handoff' AND json_extract(data,'$.ticket')=?
        AND json_extract(data,'$.share')=1 AND json_extract(data,'$.version')=?
        ORDER BY rowid DESC LIMIT 5""", (t["id"], t.get("version", 0)))
    notes = [json.loads(r[0]) for r in rows]
    return [{k: n[k] for k in ("kind", "summary", "evidence", "revision")} for n in reversed(notes)]


def packet(c, t):
    import knowledge

    def select(kind, fields):
        return [{k: r.get(k) for k in fields.split()} for r in c.all(kind) if r.get("ticket") == t["id"]]
    snapshot = dict(ticket=t["id"], project=t["project"], revision=t["rev"], title=t["title"],
                    outcome=t["value"], acceptance=t["acceptance"], scope=t["scope"],
                    state=t["state"], cause=t["cause"], dependencies=t["dependencies"], rules=t["rules"],
                    pins=knowledge.pins(c, t), checkpoint=t.get("checkpoint"), release=t.get("release"),
                    candidate=t.get("candidate"), version=t.get("version", 0),
                    notes=select("handoff", "kind summary evidence session revision version updated share"),
                    usage=external(c, {t["id"]}),
                    attempts=select("reservation", "id profile model effort status coverage"),
                    checks=select("verification", "id passed run"),
                    incidents=select("incident", "id state"), corrected=bool(c.get("correction", t["id"])))
    if effort := c.get("effort", t["id"]):
        snapshot["effort"] = effort
    return dict(snapshot=snapshot, digest=digest(snapshot), grants_execution=False)


def handle(c, op, a):
    require(c.role == "owner", "denied")
    if op == "feedback.report":
        require(set(a) - {"ticket"} == {"project"}, "invalid_scope")
        project = c.need("project", safe(a["project"]))["id"]
        if "ticket" in a:
            return summarize(c, project, safe(a["ticket"]))
        tickets = {t["id"] for t in c.all("ticket") if t["project"] == project}
        return dict(summarize(c, project), project=project, external=external(c, tickets),
                    recent=coverage(c, project, 20))
    t = c.need("ticket", safe(a["ticket"]))
    if op == "feedback.usage":
        return usage(c, t, a)
    if op == "handoff.packet":
        require(set(a) == {"ticket"}, "invalid_scope")
        return packet(c, t)
    require(type(a.get("revision")) is int and a["revision"] == t["rev"], "stale_revision")
    if op == "feedback.plan":
        return plan(c, t, a)
    require(set(a) - {"share"} == {"ticket", "revision", "kind", "summary", "session", "evidence"}
            and type(a.get("share", False)) is bool
            and a["kind"] in ("decision", "failed", "observation", "next", "correction")
            and isinstance(a["summary"], str) and 0 < len(a["summary"].strip()) <= 1200
            and len(a["summary"]) <= 1200 and safe(a["session"])
            and isinstance(a["evidence"], list) and 1 <= len(a["evidence"]) <= 12
            and all(safe(k) for k in a["evidence"]), "invalid_note")
    item = dict(a, project=t["project"], version=t.get("version", 0), share=a.get("share", False))
    key = digest(item)
    return c.get("handoff", key) or c.put("handoff", key, item, 0)
