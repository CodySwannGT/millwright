"""Derived results. A missing denominator or incomplete period cannot earn a win."""

from collections import defaultdict
from decimal import Decimal
import re

from core import canonical, digest, now, require, safe
import metric_store as store

SCORE_METRICS = (
    "ticket.started",
    "ticket.completed",
    "ticket.rejected",
    "ticket.cancelled",
    "ticket.stage_seconds",
    "attempt.started",
    "attempt.slot_seconds",
    "delivery.verified",
    "delivery.escape",
    "cost.cash_usd",
    "outcome.accepted",
)

OPS = {
    "metrics.stops": "Installation pauses and declared emergencies per hundred starts {since?,until?}",
    "metrics.timeline": "Observe one CI run {project,repository,run_id,attempt,offset?,limit?}",
    "metrics.score": "Verified work per slot-hour {project,window,since?,until?,risk?,role?,basis?,scope?}",
    "metrics.allocate": "Divide a documented fixed bill across occupied and idle slot time",
    "metrics.reconcile": "Resolve provider totals {project,provider,period}",
    "metrics.deployment": "Record an evidenced production rollout and incident clocks",
    "metrics.intervals": "Union wait and observed worker intervals for a ticket {project,ticket,slot,id,wait,idle,reused}",
    "metrics.history": "Read compact local totals for expired detail {project,metric}",
}


def rollout(c, project, a):
    import metrics

    require(
        set(a)
        <= {
            "project",
            "service",
            "deployment",
            "environment",
            "committed",
            "deployed",
            "failed",
            "rework",
            "incident",
            "restored",
            "proof",
            "revision",
            "previous",
        },
        "invalid_rollout",
    )
    require(
        a.get("environment") == "production"
        and type(a.get("failed")) is bool
        and type(a.get("rework")) is bool,
        "production_required",
    )
    service, deployment = safe(a["service"]), safe(a["deployment"])
    commit, at = a["committed"], a["deployed"]
    incident, restored = a.get("incident"), a.get("restored")
    require(type(commit) == type(at) == int and 0 < commit <= at <= now(), "invalid_rollout")
    require(
        (not a["failed"] and incident is None and restored is None)
        or (
            a["failed"]
            and type(incident) == int
            and at <= incident <= now()
            and (restored is None or type(restored) == int and incident <= restored <= now())
        ),
        "invalid_incident",
    )
    require(isinstance(a.get("proof"), str) and re.fullmatch("[a-f0-9]{64}", a["proof"]), "invalid_receipt")
    values = dict(deployment=1, lead_seconds=at - commit, failed=int(a["failed"]), rework=int(a["rework"]))
    if incident is not None:
        values["recovery_seconds"] = None if restored is None else restored - incident
    # Link the same deployment to a later restoration. Earlier updates remain auditable.
    key = digest([project, service, deployment])
    old = c.get("metric_rollout", key, {})
    if old.get("input") == a:
        return old["result"]
    revision = a.get("revision", 1)
    require(revision == old.get("rev", 0) + 1 and a.get("previous") == old.get("proof"), "stale_revision")
    require(
        not old
        or old["input"]["deployed"] == at
        and old["input"]["committed"] == commit
        and (not old["input"]["failed"] or a["failed"]),
        "deployment_changed",
    )
    events, hashes = [], {}
    for name, amount in values.items():
        event = dict(
            project=project,
            metric="service." + name,
            id=key,
            at=at,
            amount=amount,
            tags=dict(service=service, deployment=deployment, proof=a["proof"]),
        )
        hashes[name] = digest({k: v for k, v in event.items() if k != "project"})
        if name in old.get("hashes", {}):
            require(old["proof"] != a["proof"], "new_proof_required")
            event.update(revision=old["versions"][name] + 1, supersedes=old["hashes"][name])
        events.append(event)
    response = metrics.record(c, dict(project=project, source="production", feed=service, events=events))
    versions = {name: old.get("versions", {}).get(name, 0) + 1 for name in values}
    c.put(
        "metric_rollout",
        key,
        dict(input=a, result=response, hashes=hashes, versions=versions, proof=a["proof"]),
        revision - 1,
    )
    return response


def merged(pairs):
    require(isinstance(pairs, list) and len(pairs) <= 256, "invalid_intervals")
    spans = []
    for pair in pairs:
        require(
            isinstance(pair, list)
            and len(pair) == 2
            and all(type(n) == int for n in pair)
            and 0 < pair[0] < pair[1] <= now(),
            "invalid_intervals",
        )
    for start, end in sorted(pairs):
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    return spans


def overlap(a, b):
    return sum(max(0, min(y, v) - max(x, u)) for x, y in a for u, v in b)


def intervals(c, p, a):
    import metrics

    require(set(a) == {"project", "ticket", "slot", "id", "wait", "idle", "reused"}, "invalid_intervals")
    ticket = c.need("ticket", safe(a["ticket"]))
    require(ticket["project"] == p, "metric_scope")
    wait, idle, other = (merged(a[k]) for k in ("wait", "idle", "reused"))
    require(wait and overlap(idle, other) == 0, "conflicting_intervals")
    wall = sum(y - x for x, y in wait)
    unused, reused = overlap(wait, idle), overlap(wait, other)
    tags = dict(ticket=ticket["id"], slot=safe(a["slot"]))
    ident = digest([tags, safe(a["id"])])
    values = {
        "ticket.external_seconds": wall,
        "worker.blocked_seconds": unused if idle else None,
        "worker.reuse_seconds": reused if other else None,
        "worker.unassigned_seconds": wall - unused - reused,
    }
    result = metrics.record(
        c,
        dict(
            project=p,
            source="operator",
            events=[
                dict(project=p, metric=name, id=ident, at=wait[-1][1], amount=value, tags=tags)
                for name, value in values.items()
            ],
        ),
    )
    return dict(result, intervals=values)


def allocate(c, project, a):
    """One closed, dedicated host period. Unobserved capacity stays unattributed."""
    import metrics

    require(
        set(a)
        == {"project", "provider", "period", "host", "proof", "at", "fixed_usd", "capacity", "usage", "idle"}
        and isinstance(a["proof"], str)
        and re.fullmatch("[a-f0-9]{64}", a["proof"]),
        "invalid_receipt",
    )
    tags = {k: safe(a[k]) for k in ("provider", "period", "host", "proof")}
    tags["allocation"] = "slot_seconds"
    usage = a["usage"]
    require(
        isinstance(usage, dict)
        and len(usage) <= 498
        and all(type(v) == int and 0 <= v <= 10**12 for v in [a["idle"], a["capacity"], *usage.values()])
        and a["capacity"] > 0
        and type(a["fixed_usd"]) in (int, float)
        and 0 <= a["fixed_usd"] <= 10**12,
        "invalid_allocation",
    )
    remaining = a["capacity"] - sum(usage.values()) - a["idle"]
    require(remaining >= 0, "invalid_allocation")
    base = [project, tags["provider"], tags["period"], tags["host"]]
    key = digest(base)
    old = c.get("metric_allocation", key, {})
    if old:
        require(old["input"] == digest(a), "allocation_conflict")
        return old["result"]
    amount = Decimal(str(a["fixed_usd"]))
    allocated = Decimal(0)
    events = []
    for ticket, seconds in sorted(usage.items()):
        require(c.need("ticket", safe(ticket))["project"] == project, "metric_scope")
        share = (amount * seconds / a["capacity"]).quantize(Decimal("0.00000001"), rounding="ROUND_DOWN")
        allocated += share
        events.append(
            dict(
                project=project,
                metric="billing.allocated_usd",
                id=digest([base, ticket]),
                amount=float(share),
                at=a["at"],
                tags=dict(tags, ticket=ticket),
            )
        )
    # Idle and unmeasured periods consume the remainder exactly once.
    events.append(
        dict(
            project=project,
            metric="billing.unassigned_usd",
            id=key,
            at=a["at"],
            amount=float(amount - allocated),
            tags=tags,
        )
    )
    receipt = metrics.record(c, dict(project=project, source="billing", feed=key, events=events))
    result = dict(
        receipt,
        occupied_seconds=sum(usage.values()),
        idle_seconds=a["idle"],
        unknown_seconds=remaining,
        allocated_usd=float(allocated),
        unassigned_usd=float(amount - allocated),
    )
    c.put("metric_allocation", key, dict(input=digest(a), result=result), 0)
    return result


def balance(rows, provider, period):
    matches = [r for r in rows if r["tags"].get("provider") == provider and r["tags"].get("period") == period]
    values = defaultdict(list)
    for r in matches:
        if r["amount"] is not None:
            values[r["metric"]].append(Decimal(str(r["amount"])))
    totals = values["billing.total_usd"]
    direct, allocated, unassigned = (
        sum(values["billing." + k + "_usd"], Decimal("0")) for k in ("direct", "allocated", "unassigned")
    )
    delta = totals[0] - direct - allocated - unassigned if len(totals) == 1 else None
    complete = delta == 0 and sum(map(len, values.values())) == len(matches)
    return dict(
        provider=provider,
        period=period,
        receipts=len(matches),
        complete=complete,
        direct_usd=float(direct),
        allocated_usd=float(allocated),
        unassigned_usd=float(unassigned),
        fully_attributed=complete and unassigned == 0,
        difference_usd=None if delta is None else float(delta),
    )


def cohort(rows, a, stamp):
    require(
        set(a) <= {"project", "since", "until", "role", "risk", "window", "basis", "cohort", "scope"}
        and a.get("scope", "local") in ("local", "client"),
        "invalid_metric_window",
    )
    duration = a.get("window")
    start, end = a.get("since", stamp - store.DETAIL), a.get("until", stamp + 1)
    require(
        type(duration) == int
        and 0 < duration < store.DETAIL
        and type(start) == type(end) == int
        and stamp - store.DETAIL <= start < end <= stamp + 1,
        "invalid_metric_window",
    )
    basis = a.get("basis", "verified")
    require(basis in ("verified", "review", "production", "product"), "invalid_outcome")
    filters = {k: safe(a[k]) for k in ("role", "risk", "cohort") if k in a}
    started = {
        r["tags"]["ticket"]
        for r in rows
        if r["metric"] == "ticket.started"
        and start <= r["at"] < end
        and all(r["tags"].get(k) == v for k, v in filters.items())
    }
    grouped = defaultdict(list)
    for r in rows:
        if r["tags"].get("ticket") in started:
            grouped[r["metric"]].append(r)
    attempts = {r["tags"]["attempt"] for r in grouped["attempt.started"]}
    slots = grouped["attempt.slot_seconds"]
    seconds = sum(r["amount"] or 0 for r in slots)
    settled = {r["tags"]["attempt"] for r in slots if r["amount"] is not None}
    verified = {r["tags"]["ticket"]: r["at"] for r in grouped["delivery.verified"] if r["amount"] == 1}
    escaped = {r["tags"]["ticket"] for r in grouped["delivery.escape"]}
    stages = {
        r["tags"]["ticket"]: r["tags"]["outcome"]
        for r in sorted(grouped["ticket.stage_seconds"], key=lambda x: x["revision"])
    }
    if basis != "verified":
        current = {
            r["tags"]["ticket"]: r["tags"]["attempt"]
            for r in sorted(grouped["attempt.started"], key=lambda r: r["revision"])
        }
        dispositions = [
            r
            for r in grouped["outcome.accepted"]
            if r["tags"]["class"] == basis
            and current.get(r["tags"]["ticket"]) == r["tags"].get("attempt")
            and (
                r["amount"] != 1
                or stages.get(r["tags"]["ticket"])
                not in ("submitted", "ready", "repair", "refined", "suspended", "cancelled", "rejected")
            )
        ]
        verified = {r["tags"]["ticket"]: r["at"] for r in dispositions if r["amount"] == 1}
        if any(r["amount"] is None for r in dispositions):
            return dict(
                complete=False,
                basis=basis,
                gaps=["missing_disposition"],
                outcomes_per_slot_hour=None,
                acceptance_per_start=None,
                authorized_starts=len(started),
            )
    durable = {t for t, at in verified.items() if at + duration <= stamp and t not in escaped}
    closed = {
        r["tags"]["ticket"]
        for k in ("ticket.completed", "ticket.cancelled", "ticket.rejected")
        for r in grouped[k]
    }
    closed = {t for t in closed if stages.get(t) in ("completed", "cancelled", "rejected")}
    if basis != "verified":
        closed = {r["tags"]["ticket"] for r in dispositions}
    pending = set(verified) - durable - escaped
    gaps = []
    if not started:
        gaps.append("no_starts")
    if not attempts or attempts != settled or not seconds:
        gaps.append("occupancy_incomplete")
    if pending:
        gaps.append("observation_pending")
    if started - closed:
        gaps.append("unfinished")
    ages = [stamp - r["at"] for r in grouped["ticket.started"] if r["tags"]["ticket"] not in closed]
    charges = {r["tags"]["attempt"]: r["amount"] for r in grouped["cost.cash_usd"]}
    priced = attempts == set(charges) and all(v is not None for v in charges.values())
    return dict(
        since=start,
        until=end,
        observed_at=stamp,
        window=duration,
        filters=filters,
        basis=basis,
        oldest_open_seconds=max(ages, default=None),
        confirmed_attempt_cash_per_outcome=sum(charges.values()) / len(durable)
        if priced and durable and not gaps
        else None,
        authorized_starts=len(started),
        unfinished=len(started - closed),
        escaped=len(escaped),
        observation_pending=len(pending),
        durable_verified=len(durable),
        attempts=len(attempts),
        slot_seconds=seconds,
        gaps=gaps,
        complete=not gaps,
        outcomes_per_slot_hour=3600 * len(durable) / seconds if not gaps else None,
        acceptance_per_start=len(durable) / len(started) if not gaps else None,
    )


def stops(db, state, a):
    """Count interruptions independently from affected tickets and days of operation."""
    start, end = a.get("since", state["detail_since"]), a.get("until", now() + 1)
    require(
        set(a) <= {"since", "until"}
        and type(start) == type(end) == int
        and state["detail_since"] <= start < end <= now() + 1,
        "invalid_metric_window",
    )
    starts = db.execute(
        """SELECT count(*) FROM facts WHERE origin='' AND metric='ticket.started'
                      AND at>=? AND at<?""",
        (start, end),
    ).fetchone()[0]
    breakdown = {}
    for row in db.execute(
        """SELECT json_extract(tags,'$.reason') AS cause,
              sum(metric='factory.pause') AS pauses,
              sum(CASE WHEN metric='factory.pause_seconds' THEN amount ELSE 0 END) AS elapsed,
              sum(amount IS NULL) AS unknown
              FROM facts WHERE origin='' AND project='' AND metric IN ('factory.pause','factory.pause_seconds')
                   AND at>=? AND at<? GROUP BY cause""",
        (start, end),
    ):
        breakdown[row["cause"]] = dict(
            pauses=row["pauses"], closed_seconds=None if row["unknown"] else row["elapsed"]
        )
    emergencies = breakdown.get("emergency", {}).get("pauses", 0)
    unknown = breakdown.get("unknown", {}).get("pauses", 0)
    known = starts and not unknown and (not state["truncated"] or "since" in a)
    return dict(
        since=start,
        until=end,
        authorized_starts=starts,
        by_reason=breakdown,
        unclassified=unknown,
        declared_emergencies=emergencies,
        emergencies_per_100_starts=100 * emergencies / starts if known else None,
    )


def handle(c, op, a):
    import metrics

    if op == "metrics.stops":
        with store.opened(c, metrics.definition()) as (db, state):
            require(state["complete"], "metrics_catching_up")
            return stops(db, state, a)
    p = metrics.project_scope(c, a)
    require(p, "metric_scope")
    if op == "metrics.deployment":
        return rollout(c, p, a)
    if op == "metrics.allocate":
        return allocate(c, p, a)
    if op == "metrics.intervals":
        return intervals(c, p, a)
    with store.opened(c, metrics.definition()) as (db, state):
        require(state["complete"], "metrics_catching_up")
        if op == "metrics.timeline":
            result = timeline(db, p, a)
            result["gaps"] = metrics.feed_gaps(c, p, "ci.job")
            if result["missing"] or result["span_seconds"] is None:
                result["gaps"].append("incomplete_timing")
            result["complete"] = not result["gaps"]
            return result
        if op == "metrics.history":
            require(set(a) == {"project", "metric"} and a["metric"] in metrics.catalog(), "invalid_measure")
            buckets = [
                dict(r)
                for r in db.execute(
                    """SELECT day,source,n,total,missing FROM daily
                WHERE project=? AND metric=? ORDER BY day DESC""",
                    (p, a["metric"]),
                )
            ]
            valid = [r for r in buckets if r["n"] >= 0]
            return dict(
                project=p,
                metric=a["metric"],
                precision="local_expired_totals",
                rows=valid,
                invalid_days=[r["day"] for r in buckets if r["n"] < 0],
                complete=len(valid) == len(buckets),
            )
        billing = op == "metrics.reconcile"
        if state["truncated"]:
            require(
                not billing and type(a.get("since")) is int and a["since"] >= state["detail_since"],
                "outside_detail_window",
            )
        peers = {}
        participant_gaps = []
        scope = a.get("scope", "local")
        stamp = now()
        if billing:
            require(set(a) == {"project", "provider", "period"}, "metric_scope")
            source = db.execute(
                """SELECT * FROM facts WHERE project=? AND origin='' AND source='billing'
                      AND json_extract(tags,'$.provider')=? AND json_extract(tags,'$.period')=? LIMIT 10001""",
                (p, safe(a["provider"]), safe(a["period"])),
            )
        else:
            # Select starts first. Follow retries and corrections after the
            # cohort closes, without reading unrelated work into the sample.
            window = cohort([], a, stamp)
            if scope == "client":
                peers = metrics.participants(c, p, "ticket.started")
                if not peers:
                    participant_gaps.append("no_participants")
                eligible = {
                    pin["peer"]
                    for pin in c.all("metric_peer")
                    if pin["project"] == p
                    and pin["enabled"]
                    and set(SCORE_METRICS) <= set(pin.get("metrics", []))
                }
                if set(peers) - eligible or any(not peer["current"] for peer in peers.values()):
                    participant_gaps.append("participant_incomplete")
            origins = canonical(["", *peers])
            source = db.execute(
                """WITH starts AS (
                SELECT origin,json_extract(tags,'$.ticket') FROM facts WHERE project=?
                  AND origin IN (SELECT value FROM json_each(?)) AND metric='ticket.started'
                  AND at>=? AND at<? AND NOT EXISTS (
                     SELECT 1 FROM json_each(?) AS f WHERE json_extract(tags,'$.'||f.key) IS NOT f.value))
                SELECT * FROM facts WHERE project=? AND metric IN (SELECT value FROM json_each(?))
                    AND (origin,json_extract(tags,'$.ticket')) IN starts LIMIT 10001""",
                (
                    p,
                    origins,
                    window["since"],
                    window["until"],
                    canonical(window["filters"]),
                    p,
                    canonical(SCORE_METRICS),
                ),
            )
        rows = [store.decode(r) for r in source]
        require(len(rows) <= 10000, "narrow_window")
        if billing:
            result = balance(rows, safe(a["provider"]), safe(a["period"]))
            result["gaps"] = metrics.feed_gaps(c, p, "billing.total_usd")
            if result["gaps"]:
                result.update(complete=False, fully_attributed=False)
            return dict(project=p, **result)
        # Bind both ticket and attempt IDs to their actual controller origin.
        if peers:
            for row in rows:
                for key in ("ticket", "attempt"):
                    if key in row["tags"]:
                        row["tags"][key] = digest([row["origin"], row["tags"][key]])
        score = cohort(rows, a, stamp)
        score["gaps"].extend(participant_gaps)
        if score["basis"] != "verified" and metrics.feed_gaps(c, p, "outcome.accepted"):
            score["gaps"].append("source_incomplete")
        if score["gaps"]:
            score.update(
                complete=False,
                outcomes_per_slot_hour=None,
                acceptance_per_start=None,
                confirmed_attempt_cash_per_outcome=None,
            )
        return dict(project=p, scope=scope, participants=peers, **score)


def timeline(db, p, a):
    require(set(a) <= {"project", "repository", "run_id", "attempt", "offset", "limit"}, "metric_scope")
    ids = [safe(a[k]) for k in ("repository", "run_id", "attempt")]
    start, limit = a.get("offset", 0), a.get("limit", 20)
    require(
        type(start) == type(limit) == int and 0 <= start <= 3000 and 1 <= limit <= 50, "invalid_metric_window"
    )
    rows = db.execute(
        """SELECT * FROM facts WHERE project=? AND origin='' AND source='github-actions'
        AND metric IN ('ci.job','ci.queue_seconds','ci.job_seconds','ci.span_seconds')
        AND json_extract(tags,'$.repository')=? AND json_extract(tags,'$.run_id')=?
        AND json_extract(tags,'$.attempt')=? LIMIT 9001""",
        (p, *ids),
    ).fetchall()
    require(0 < len(rows) <= 9000, "incomplete_timeline")
    jobs, span = {}, None
    for raw in rows:
        row = store.decode(raw)
        tags = row["tags"]
        if row["metric"] == "ci.span_seconds":
            span = row["amount"]
            continue
        require("job_id" in tags and "conclusion" in tags, "incomplete_timeline")
        item = jobs.setdefault(
            tags["job_id"],
            dict(
                job=tags["job_id"],
                suite=tags.get("suite"),
                runner=tags.get("runner"),
                conclusion=tags["conclusion"],
                end=row["at"],
                queue=None,
                seconds=None,
            ),
        )
        if row["metric"] == "ci.job":
            item.setdefault("ref", row["ref"])
        elif row["metric"] == "ci.queue_seconds":
            item["queue"] = row["amount"]
        elif row["metric"] == "ci.job_seconds":
            item["seconds"] = row["amount"]
            item["ref"] = row["ref"]
    spans = []
    for job in jobs.values():
        job["start"] = job["end"] - job["seconds"] if job["seconds"] is not None else None
        if job["start"] is not None and job["end"] > job["start"]:
            spans.extend(((job["start"], 1), (job["end"], -1)))
    active = peak = busy = 0
    prev = 0
    for t, delta in sorted(spans):
        if active:
            busy += t - prev
        active += delta
        peak = max(active, peak)
        prev = t
    ordered = sorted(jobs.values(), key=lambda j: (j["start"] or j["end"], j["job"]))
    missing = sum(j["seconds"] is None and j["conclusion"] != "skipped" for j in ordered)
    return dict(
        project=p,
        jobs=len(jobs),
        missing=missing,
        span_seconds=span,
        summed_seconds=sum(j["seconds"] or 0 for j in ordered) if not missing else None,
        observed_busy_seconds=busy,
        observed_peak_parallel=peak,
        critical_path_seconds=None,
        dependencies="unobserved",
        idle_seconds=None,
        attributed_cost=None,
        entries=ordered[start : start + limit],
        next_offset=start + limit if start + limit < len(jobs) else None,
    )
