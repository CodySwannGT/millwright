"""Bounded, local-first observations. Reports never change grants or promote work."""

import math
import re
import sqlite3
from collections import defaultdict

from core import Error, canonical, digest, now, require, safe
import metric_store as store
import outcome_evidence

OPS = {
    "metrics.catalog": "Available observations and units {project?}",
    "metrics.status": "Inspect projection and optional peer coverage {project?}",
    "metrics.scan": "Advance one bounded page of local observation history",
    "metrics.otlp": "Render an OTLP JSON gauge snapshot {project?,metric,since?,until?}",
    "metrics.query": "Read {project?,metric,since?,until?,filters?,group_by?,limit?,scope?,samples?}",
    "metrics.compare": "Compare matching windows {project,metric,since,split,until,filters?,group_by?}",
    "metrics.explain": "Local evidence for one observation {project,ref}",
    "metrics.record": "Append scoped operator observations {project,source,events,complete?,feed?}",
    "metrics.identity": "Get the controller public observation signing identity",
    "metrics.share": "Grant export to a client controller {project,recipient,metrics,expected,enabled?}",
    "metrics.export": "Sign the next observation page {project,recipient,ack?}",
    "metrics.trust": "Enroll a scoped producer {project,source,producer,public,expected,...}",
    "metrics.import": "Validate and record a signed observation page {project,envelope}",
}
EXTERNAL = {
    "intervention.minutes": ("minutes", "Measured active operator time, including external help"),
    "intervention.rescue": ("count", "Confirmed unplanned human rescue"),
    "intervention.recovery_seconds": ("seconds", "Stop to verified recovery, by cause and actor"),
    "intervention.missed": ("count", "Confirmed downstream safety miss"),
    "ticket.external_seconds": ("seconds", "Union of observed external waits per episode"),
    "worker.unassigned_seconds": ("seconds", "Wait without measured idle or concurrent work"),
    "worker.blocked_seconds": ("seconds", "Measured unavailable slot time due to an external wait"),
    "worker.reuse_seconds": ("seconds", "Other productive work during an external wait"),
    "worker.resume_seconds": ("seconds", "Measured context recovery"),
    "worker.tool_seconds": ("seconds", "Measured tool or provider latency"),
    "billing.direct_usd": ("USD", "Matched incremental cash receipt"),
    "billing.allocated_usd": ("USD", "Allocated shared expense with allocation rule"),
    "billing.unassigned_usd": ("USD", "Unattributed residual"),
    "billing.total_usd": ("USD", "Provider total for reconciliation only"),
    "service.deployment": ("count", "Verified production rollout per service"),
    "service.lead_seconds": ("seconds", "Commit to production for a shipped change"),
    "service.failed": ("fraction", "One flag per deployment requiring intervention"),
    "service.rework": ("fraction", "One flag per deployment caused by a production incident"),
    "service.recovery_seconds": ("seconds", "Failed deployment to verified restoration"),
    "outcome.accepted": ("count", "Independently accepted result after observation, corrected on escape"),
    "evaluation.net_seconds": ("seconds", "Measured avoided work after trial overhead"),
}
TAGS = set(
    (
        "slot proof covered_by stage generation tree candidate run classification respondent lesson policy effort coverage actor cause reason outcome attempt ticket host worker rule release profile revision case "
        "runner service period provider deployment cohort method pool suite component class price "
        "workflow repository run_id job_id head conclusion pull state round review_id check_id "
        "origin grant kind allocation environment incident experiment trial model role risk"
    ).split()
)
PROVIDER = ("github-actions", "github-review")
SOURCES = (*PROVIDER, "operator", "billing", "production")


def catalog():
    import metric_events
    import metric_ci

    return {**metric_events.METRICS, **metric_ci.METRICS, **EXTERNAL}


def definition():
    return digest([1, catalog()])


def advance(c):
    """Optional telemetry may fall behind, but it cannot hold admission."""
    try:
        with store.opened(c, definition()) as (_, progress):
            return progress
    except (Error, sqlite3.Error, OSError, ValueError, KeyError, TypeError, OverflowError):
        return dict(complete=False, reason="metrics_unavailable")


def project_scope(c, a):
    if "project" not in a:
        return ""
    project = safe(a["project"])
    c.need("project", project)
    return project


def check_fact(f, p, source, available, peer=False):
    import metric_events

    fields = {"project", "metric", "id", "at", "amount", "tags"}
    allowed = fields | {"revision", "supersedes"}
    if peer:
        allowed.add("source")
    require(isinstance(f, dict) and fields <= f.keys() <= allowed and f["project"] == p, "metric_scope")
    name = safe(f["metric"])
    require(name in available and name not in metric_events.INSTALLATION, "invalid_measure")
    require(isinstance(f["id"], str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,180}", f["id"]), "metric_identity")
    require(type(f["at"]) == int and 0 < f["at"] <= now() + 30, "metric_time")
    amount = f["amount"]
    require(
        amount is None or (type(amount) in (int, float) and 0 <= amount <= 1e18 and math.isfinite(amount)),
        "metric_amount",
    )
    if available[name][0] == "fraction":
        require(amount in (0, 1, None), "metric_fraction")
    require(
        isinstance(f["tags"], dict)
        and len(f["tags"]) <= 20
        and all(k in TAGS and safe(v) for k, v in f["tags"].items()),
        "metric_tags",
    )
    require(type(f.get("revision", 1)) == int and 1 <= f.get("revision", 1) < 2**63, "metric_revision")
    if "supersedes" in f:
        require(
            isinstance(f["supersedes"], str) and re.fullmatch("[0-9a-f]{64}", f["supersedes"]),
            "metric_revision",
        )
    if source in PROVIDER:
        require(f["tags"].get("repository", "").isdigit(), "metric_repository")
        require(name.startswith("ci." if source == PROVIDER[0] else "review."), "metric_scope")
    elif source == "controller":
        require(peer and name in metric_events.METRICS, "metric_scope")
    else:
        expected = (
            "billing"
            if name.startswith("billing.")
            else "production"
            if name.startswith("service.")
            else "operator"
        )
        require(name in EXTERNAL and source == expected, "metric_scope")


def review_snapshot(c, project, repository, pull, events):
    """Reconcile a complete pull request timeline, including dismissed decisions."""
    source = "github-review"
    with store.opened(c, definition()) as (db, state):
        require(state["complete"], "metrics_catching_up")
        previous = {
            r["ref"]: store.decode(r)
            for r in db.execute(
                """SELECT * FROM facts WHERE project=? AND source=? AND origin=''
               AND json_extract(tags,'$.repository')=? AND json_extract(tags,'$.pull')=?""",
                (project, source, str(repository), str(pull)),
            )
        }
    fresh = []
    for event in events:
        if event["at"] < state["detail_since"]:
            continue
        prior = previous.pop(store.reference("", source, event), None)
        if prior:
            event = dict(event, revision=prior["revision"])
            if any(prior[k] != event[k] for k in ("at", "amount", "tags")):
                event.update(revision=prior["revision"] + 1, supersedes=prior["hash"])
        fresh.append(event)
    for old in previous.values():
        if old["tags"].get("state") == "withdrawn":
            continue
        fresh.append(
            dict(
                project=project,
                metric=old["metric"],
                id=old["id"],
                at=old["at"],
                amount=None,
                tags=dict(old["tags"], state="withdrawn"),
                revision=old["revision"] + 1,
                supersedes=old["hash"],
            )
        )
    return fresh


def record(c, a, origin="", stamp=None):
    p = project_scope(c, a)
    require(p and set(a) <= {"project", "source", "events", "complete", "feed"}, "metric_scope")
    source = a.get("source")
    require(source in SOURCES or origin and source == "factory", "invalid_metric_source")
    feed = safe(a.get("feed", source))
    events = a.get("events")
    complete = a.get("complete", True)
    require(
        isinstance(events, list) and len(events) <= store.PAGE and type(complete) is bool,
        "invalid_metric_page",
    )
    available = catalog()
    prior, new, seen, expired = 0, [], {}, 0
    with store.opened(c, definition()) as (db, progress):
        require(progress["complete"], "metrics_catching_up")
        for f in events:
            require(isinstance(f, dict), "invalid_metric_page")
            kind = f.get("source") if source == "factory" else source
            require(kind in (*SOURCES, "controller"), "invalid_metric_source")
            check_fact(f, p, kind, available, source == "factory")
            if not origin and f["metric"] == "outcome.accepted":
                tags = f["tags"]
                ticket = c.need("ticket", safe(tags.get("ticket")))
                attempt = c.get("attempt", tags.get("attempt"), {})
                require(
                    tags.get("class") in ("review", "product", "production")
                    and ticket["project"] == p
                    and attempt.get("ticket") == ticket["id"]
                    and not ticket.get("attempt")
                    and ticket.get("last_attempt") == tags.get("attempt")
                    and 0 < attempt.get("ended", 0) <= f["at"] <= now()
                    and (
                        f["amount"] != 1 or ticket.get("state") not in ("cancelled", "suspended", "rejected")
                    )
                    and f["amount"] in (0, 1, None)
                    and f["id"] == digest([p, ticket["id"], tags["class"]])
                    and re.fullmatch("[a-f0-9]{64}", tags.get("proof", "")),
                    "invalid_disposition",
                )
            if f["at"] < progress["detail_since"]:
                require(stamp is not None, "metric_outside_retention")
                expired += 1
                complete = False
                continue
            ref = store.reference(origin, kind, f)
            h = digest({k: f[k] for k in ("metric", "id", "at", "amount", "tags")})
            if ref in seen:
                require(seen[ref] == h, "metric_conflict")
                prior += 1
                continue
            seen[ref] = h
            old = db.execute(
                "SELECT revision,hash FROM facts WHERE origin=? AND ref=?", (origin, ref)
            ).fetchone()
            rev = f.get("revision", 1)
            if old and old["hash"] == h and (rev == old["revision"] or source == "factory"):
                prior += 1
                continue
            if source == "factory":
                require(not old or rev > old["revision"], "metric_conflict")
            else:
                require(
                    (not old and rev == 1 and "supersedes" not in f)
                    or (old and rev == old["revision"] + 1 and f.get("supersedes") == old["hash"]),
                    "metric_conflict",
                )
            new.append(f)
    payload = canonical(new).encode()
    require(len(payload) <= 1024 * 1024, "metric_page_too_large")
    receipt = digest([p, origin, feed, source, events, complete])
    if new:
        c.put(
            "metric_batch",
            receipt,
            dict(project=p, origin=origin, source=source, count=len(new), blob=c.blob(payload)),
            0,
        )
    key = digest([p, origin, feed, source])
    head = dict(
        project=p,
        origin=origin,
        source=source,
        feed=feed,
        receipt=receipt,
        complete=complete,
        observed=stamp or now(),
    )
    prev = c.get("metric_feed", key, {})
    if (
        any(prev.get(k) != v for k, v in head.items() if k != "observed")
        or head["observed"] - prev.get("observed", 0) >= 900
    ):
        c.put("metric_feed", key, head)
    return dict(
        source=source,
        project=p,
        accepted=len(new),
        duplicates=prior,
        expired=expired,
        complete=complete,
        receipt=receipt,
    )


def recent_by_metric(c, project, names, since, limit=50):
    """Sample each series independently so noisy telemetry cannot evict rare outcomes."""
    require(0 < len(names) <= 64 and 0 < limit <= 500, "invalid_metric_window")
    groups, truncated = {}, set()
    with store.opened(c, definition()) as (db, state):
        for name in names:
            rows = db.execute(
                """SELECT * FROM facts WHERE project=? AND origin='' AND metric=? AND at>=?
                AND json_extract(tags,'$.state') IS NOT 'withdrawn'
                ORDER BY at DESC,seq DESC,ref LIMIT ?""",
                (project, name, max(since, state["detail_since"]), limit + 1),
            ).fetchall()
            if rows:
                groups[name] = [store.decode(r) for r in rows[:limit]]
            if len(rows) > limit:
                truncated.add(name)
        return groups, truncated, state["complete"]


def aggregate(rows):
    samples = sorted(r["amount"] for r in rows if r["amount"] is not None)
    n = len(samples)

    def rank(k):
        return samples[math.ceil(k * n / 100) - 1] if n else None

    return dict(
        count=len(rows),
        observed=n,
        missing=len(rows) - n,
        total=math.fsum(samples) if n else None,
        mean=math.fsum(samples) / n if n else None,
        p50=rank(50),
        p95=rank(95),
        p99=rank(99),
        latest=max((r["at"] for r in rows), default=None),
    )


def participants(c, project, name=None):
    peers = {}
    for pin in c.all("metric_peer"):
        if not pin["enabled"] or pin["project"] != project:
            continue
        if pin["source"] != "factory" or (name and name not in pin["metrics"]):
            continue
        seen = pin.get("observed")
        peers[pin["peer"]] = dict(
            source=pin["source"],
            sequence=pin.get("sequence", 0),
            observed=seen,
            current=bool(seen and seen + pin["freshness"] >= now() and pin["complete"]),
        )
    return peers


def shared_tags(project, instance, source, tags, metric):
    if metric in outcome_evidence.METRICS:
        categories = {"state": ("outside_cohort",), "role": ("baseline", "candidate"), "method": ("agent", "control"),
                      "actor": ("human", "agent", "unknown")}
        return {k: v if v in categories.get(k, ()) else digest([project, k, v])
                for k, v in tags.items() if k in TAGS and k != "provider"}
    if source not in PROVIDER:
        # Only controlled categories survive in cleartext. Peer-local IDs
        # must stay joinable across observations but never reveal source labels.
        categories = {
            "role": {"implementation", "evaluation", "review", "verification", "planning", "delivery"},
            "risk": {"routine", "low", "medium", "high", "critical", "other"},
            "class": {"review", "production", "product"},
            "outcome": {
                "submitted",
                "ready",
                "repair",
                "refined",
                "rejected",
                "cancelled",
                "suspended",
                "completed",
            },
        }

        def label(k, v):
            if v in categories.get(k, ()) or k == "cohort" and re.fullmatch("[0-9a-f]{64}", v):
                return v
            return digest([project, instance, k, v])

        return {k: label(k, v) for k, v in tags.items() if k in TAGS}

    # Keep GitHub's numeric identifiers, hashes and finite categories.
    def opaque(k, v):
        if (
            k
            in (
                "repository",
                "job_id",
                "review_id",
                "check_id",
                "workflow",
                "attempt",
                "pull",
                "run_id",
                "round",
            )
            and v.isascii()
            and v.isdigit()
        ) or re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", v):
            return v
        if k in ("conclusion", "actor", "state") and v in {
            "success",
            "failure",
            "timed_out",
            "skipped",
            "neutral",
            "stale",
            "cancelled",
            "startup_failure",
            "action_required",
            "user",
            "bot",
            "unknown",
            "approved",
            "changes_requested",
            "withdrawn",
        }:
            return v
        return digest([project, k, v])

    return {k: opaque(k, v) for k, v in tags.items() if k in TAGS}


def feed_gaps(c, project, name):
    source = "evidence" if name in outcome_evidence.METRICS else {
        "ci": "github-actions",
        "review": "github-review",
        "billing": "billing",
        "service": "production",
    }.get(name.split(".")[0])
    if not source:
        if name not in EXTERNAL:
            return []
        source = "operator"
    gaps = set()
    for f in c.all("metric_feed"):
        if f["project"] == project and not f["origin"] and f["source"] == source and not f["complete"]:
            gaps.add("source_incomplete")
    for pin in c.all("metric_peer"):
        if (source == "evidence" and pin["project"] == project and pin["source"] == source
                and not pin["enabled"] and pin.get("receipt")):
            gaps.add("observer_disabled")
        if pin["project"] == project and pin["enabled"] and pin["source"] == source:
            if not pin.get("complete") or pin.get("observed", 0) + pin["freshness"] < now():
                gaps.add("source_incomplete")
    return sorted(gaps)


def view(c, db, progress, project, a):
    import metric_events

    require(
        set(a)
        <= {
            "project",
            "metric",
            "since",
            "until",
            "filters",
            "group_by",
            "limit",
            "offset",
            "scope",
            "samples",
            "version",
        },
        "invalid_metric_query",
    )
    name = safe(a.get("metric"))
    available = catalog()
    require(name in available and bool(project) != (name in metric_events.INSTALLATION), "metric_scope")
    scope = a.get("scope", "local")
    require(scope == "local" or scope == "client" and project, "metric_scope")
    since, until = a.get("since", progress["detail_since"]), a.get("until", now() + 1)
    group = a.get("group_by")
    filters = a.get("filters", {})
    limit, offset = a.get("limit", 10), a.get("offset", 0)
    require(
        type(since) is int
        and type(until) is int
        and 0 <= since < until <= now() + 31
        and type(limit) is int
        and 1 <= limit <= 100
        and type(offset) is int
        and 0 <= offset <= 10000
        and type(a.get("samples", True)) is bool
        and isinstance(filters, dict)
        and len(filters) <= 10
        and all(safe(k) and safe(v) for k, v in filters.items())
        and (group is None or safe(group)),
        "invalid_metric_window",
    )
    require(a.get("version", definition()) == definition(), "metric_definition_changed")
    pins = participants(c, project, name) if scope == "client" else {}
    gaps = feed_gaps(c, project, name)
    if not progress["complete"]:
        gaps.append("projection_behind")
    if since < progress["detail_since"] or ("since" not in a and progress["truncated"]):
        gaps.append("outside_detail_window")
    if scope == "client":
        if not pins:
            gaps.append("no_participants")
        if not all(p["current"] for p in pins.values()):
            gaps.append("participant_incomplete")
    unique, conflict, duplicates = {}, set(), 0
    origins = ["", *pins]
    # Cap every slice before aggregation. Never present a truncated sample as a full result.
    for r in db.execute(
        """SELECT * FROM facts WHERE project=? AND metric=? AND at>=? AND at<?
        AND origin IN (SELECT value FROM json_each(?)) ORDER BY at DESC,ref,origin LIMIT 10001""",
        (project, name, since, until, canonical(origins)),
    ):
        if len(unique) + duplicates >= 10000:
            gaps.append("narrow_window")
            break
        key = r["ref"]
        row = store.decode(r)
        if scope == "client" and not row["origin"] and (
            row["source"] in PROVIDER or name in outcome_evidence.METRICS
        ):
            row["tags"] = shared_tags(project, c.instance, row["source"], row["tags"], name)
        if key in unique:
            duplicates += 1
            other = unique[key]
            if any(row[k] != other[k] for k in ("at", "amount", "tags")):
                conflict.add(key)
        else:
            unique[key] = row
    # Another observer can place this same provider event outside this
    # slice. Resolve that conflict before reporting either half of a comparison.
    if pins and (name.startswith(("ci.", "review.")) or name in outcome_evidence.METRICS) and unique:
        conflict.update(
            r[0]
            for r in db.execute(
                """
            SELECT ref FROM facts WHERE origin IN (SELECT value FROM json_each(?))
            AND ref IN (SELECT value FROM json_each(?)) AND (at<? OR at>=?)""",
                (canonical(origins), canonical(list(unique)), since, until),
            )
        )
    if pins and name in outcome_evidence.METRICS and name.startswith("release.") and unique:
        duplicates_by_release, overflow = outcome_evidence.release_conflicts(db, project, name, origins, unique)
        conflict.update(duplicates_by_release)
        if overflow:
            gaps.append("release_identity_limit")
    if conflict:
        gaps.append("conflicting_observations")
    rows, groups = [], defaultdict(list)
    for ref, item in unique.items():
        if ref in conflict or item["tags"].get("state") in ("withdrawn", "outside_cohort"):
            continue
        tags = dict(item["tags"], origin=item["origin"] or "local", source=item["source"])
        if any(tags.get(k) != v for k, v in filters.items()):
            continue
        rows.append(item)
        if group:
            groups[tags.get(group)].append(item)
    stats = aggregate(rows)
    if stats["missing"]:
        gaps.append("missing_values")
    if not stats["observed"]:
        gaps.append("unobserved")
    breakdown = [dict(value=k, **aggregate(v)) for k, v in groups.items()]
    items = rows if not group else breakdown
    page = items[offset : offset + limit]
    result = dict(
        project=project or None,
        scope=scope,
        metric=name,
        unit=available[name][0],
        definition=definition(),
        since=since,
        until=until,
        filters=filters,
        stats=stats,
        progress=progress,
        participants=pins,
        duplicates=duplicates,
        conflicts=len(conflict),
        complete=not gaps,
        gaps=gaps,
        next_offset=offset + limit if offset + limit < len(items) else None,
    )
    if name == "service.deployment":
        result["per_day"] = stats["total"] * store.DAY / (until - since) if not gaps else None
    if group:
        result.update(group_by=group, groups=page)
    elif a.get("samples", True):
        result["samples"] = [
            {k: v for k, v in r.items() if k not in ("id", "seq", "project", "metric")} for r in page
        ]
    return result


def explain(c, db, p, a):
    require(p and set(a) == {"project", "ref"} and re.fullmatch("[a-f0-9]{64}", a["ref"]), "metric_scope")
    found = db.execute(
        "SELECT * FROM facts WHERE project=? AND origin='' AND ref=?", (p, a["ref"])
    ).fetchone()
    require(found, "unknown_observation")
    f = store.decode(found)
    links = []
    for k in ("ticket", "attempt", "tree", "job_id", "run_id", "pull", "release", "experiment"):
        if k not in f["tags"]:
            continue
        match = {k: f["tags"][k]}
        if f["source"] in PROVIDER:
            if k == "attempt":
                continue
            match.update(
                {
                    key: f["tags"][key]
                    for key in ("repository", "run_id", "attempt", "pull")
                    if key in f["tags"]
                }
            )
        for r in db.execute(
            """SELECT ref,metric,at,amount FROM facts WHERE project=? AND origin=''
                AND ref!=? AND NOT EXISTS (
                    SELECT 1 FROM json_each(?) AS labels
                    WHERE json_extract(tags,'$.'||labels.key) IS NOT labels.value
                ) ORDER BY at DESC,ref LIMIT 8""",
            (p, f["ref"], canonical(match)),
        ):
            if not any(link["ref"] == r["ref"] for link in links):
                links.append(dict(r, via=k))
    f.pop("seq")
    f.pop("id")
    return dict(
        project=p,
        observation=f,
        related=links[:24],
        basis="observed_associations",
        causal_effect=None,
        next="Compare matched cases under independent checks.",
    )


def check(c, p, need):
    from readiness import row

    try:
        with store.opened(c, definition()) as (db, progress):
            result = view(
                c,
                db,
                progress,
                p["id"],
                dict(
                    project=p["id"],
                    metric=need["id"],
                    scope=need.get("scope", "local"),
                    filters=need.get("filters", {}),
                    samples=False,
                ),
            )
    except (Error, OSError, sqlite3.Error, ValueError, KeyError):
        return row(
            "blocked", "measure_unavailable", "agent", "Check the scope and recover the local projection."
        )
    stats = result["stats"]
    info = dict(stats=stats, definition=result["definition"], gaps=result["gaps"], unit=result["unit"])
    expected = set(need.get("producers", []))
    if expected and expected != set(result["participants"]):
        return row(
            "blocked",
            "measure_participants_changed",
            "agent",
            "Verify the approved installation list and source receipts.",
            **info,
        )
    if need.get("unit", result["unit"]) != result["unit"]:
        return row("blocked", "measure_unit_changed", "agent", "Verify the measurement definition.", **info)
    if not stats["observed"]:
        return row(
            "unknown",
            "measure_unobserved",
            "agent",
            "Inspect source coverage and collect qualifying evidence.",
            **info,
        )
    stale = any(
        not peer["observed"] or peer["observed"] + need.get("freshness", 86400) < now()
        for peer in result["participants"].values()
    )
    if (
        stale
        or not result["complete"]
        or stats["latest"] + need.get("freshness", 86400) < now()
        or stats["observed"] < need.get("min_sample", 1)
    ):
        return row(
            "partial",
            "measure_incomplete",
            "agent",
            "Reconcile missing sources, freshness and the declared sample.",
            **info,
        )
    return row("ready", "measure_observed", "none", "", **info)


def otlp(report):
    # Operational gauges only. No project identifiers, group labels or raw evidence.
    unit = {"seconds": "s", "bytes": "By", "minutes": "min", "fraction": "1"}
    points = []
    for stat in ("observed", "missing", "mean", "p95"):
        value = report["stats"][stat]
        if value is None or not report["complete"] and stat in ("mean", "p95"):
            continue
        measurement = report["unit"] if stat in ("mean", "p95") else "count"
        point = dict(timeUnixNano=str(now() * 10**9), asDouble=float(value))
        points.append(
            dict(
                name="millwright." + report["metric"] + "." + stat,
                unit=unit.get(measurement, "1" if measurement == "count" else "{" + measurement + "}"),
                gauge=dict(dataPoints=[point]),
            )
        )
    scope = dict(name="millwright", version=report["definition"])
    return dict(resourceMetrics=[dict(scopeMetrics=[dict(scope=scope, metrics=points)])])


def handle(c, op, a):
    import metric_events

    if op in ("metrics.share", "metrics.export", "metrics.identity", "metrics.trust", "metrics.import"):
        import metric_exchange

        return metric_exchange.handle(c, op, a)
    p = project_scope(c, a)
    if op == "metrics.catalog":
        import metric_outcomes

        return dict(
            score_metrics=metric_outcomes.SCORE_METRICS if p else [],
            project=p or None,
            definition=definition(),
            breakdowns=sorted(TAGS | {"source", "origin"}),
            detail_seconds=store.DETAIL,
            limit=10000,
            page=store.PAGE,
            scopes=["local", "client"] if p else ["local"],
            exclusions=["unobserved", "conflicting_observations", "expired_detail"],
            collection="local_journal",
            external="explicit",
            measures={
                k: dict(unit=v[0], description=v[1])
                for k, v in catalog().items()
                if bool(p) != (k in metric_events.INSTALLATION)
            },
        )
    if op == "metrics.record":
        return record(c, a)
    if op == "metrics.scan":
        return advance(c)
    with store.opened(c, definition()) as (db, progress):
        if op == "metrics.status":
            feeds = [
                {k: f[k] for k in ("source", "complete", "observed")}
                for f in c.all("metric_feed")
                if not f["origin"] and f["project"] == p
            ]
            return dict(
                project=p or None,
                projection=progress,
                feeds=feeds,
                participants=participants(c, p),
                definition=definition(),
                detail_seconds=store.DETAIL,
                summary_seconds=store.SUMMARY,
            )
        if op == "metrics.otlp":
            require(set(a) <= {"project", "metric", "since", "until"}, "metric_scope")
            return otlp(view(c, db, progress, p, dict(a, samples=False)))
        if op == "metrics.query":
            return view(c, db, progress, p, a)
        if op == "metrics.explain":
            return explain(c, db, p, a)
        if op == "metrics.compare":
            require(
                {"split", "since", "until"} <= a.keys() and type(a["split"]) == int, "invalid_metric_window"
            )
            args = dict(a, samples=False)
            split = args.pop("split")
            left = view(c, db, progress, p, dict(args, until=split))
            right = view(c, db, progress, p, dict(args, since=split))
            comparable = left["complete"] and right["complete"]
            return dict(
                project=p,
                before=left,
                after=right,
                comparable=comparable,
                difference=right["stats"]["mean"] - left["stats"]["mean"] if comparable else None,
                causal_effect=None,
            )
    raise Error("unknown_operation")
