"""Reduce provider metadata to immutable, repository-bound observations.

Only selected timing fields, enumerations and opaque identities leave the reader.
The controller and a remote CI host use exactly the same reducer.
"""

from datetime import datetime
import re

import ci_timing
from core import digest, now, require, safe


METRICS = {
    "ci.job": ("count", "Completed job records, including skipped and cancelled"),
    "ci.queue_seconds": ("seconds", "Job creation to start, including scheduling"),
    "ci.job_seconds": ("seconds", "Observed runner execution time across jobs, including concurrent jobs"),
    "ci.span_seconds": ("seconds", "First timed job creation to last completion in one attempt"),
    "ci.first_failure_seconds": ("seconds", "First timed job creation to first failed job completion"),
    "ci.retry": ("count", "One per workflow attempt beyond the initial attempt"),
    "review.decision": ("count", "Independent submitted approval or change request"),
    "review.wait_seconds": ("seconds", "Round opening to first independent decision"),
    "review.author_seconds": ("seconds", "Changes requested to next explicit request or readiness"),
    "review.approval_seconds": ("seconds", "First ready event to first independent approval"),
    "review.merge_seconds": ("seconds", "Latest observed approval on merged head to merge"),
    "review.check_seconds": ("seconds", "Completed check span on the inspected PR head"),
}
CONCLUSIONS = {
    "success",
    "failure",
    "cancelled",
    "timed_out",
    "neutral",
    "skipped",
    "stale",
    "action_required",
    "startup_failure",
}
FAILURES = {"failure", "timed_out", "startup_failure"}
TRANSITIONS = {"ready_for_review", "review_requested", "convert_to_draft", "reopened", "closed"}


def stamp(value):
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if at.tzinfo and 0 < at.timestamp() <= now():
            return int(at.timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    return None


def between(a, b):
    return b - a if a and b and b >= a else None


def number(value):
    require(type(value) is int and 0 < value < 2**63, "ci_identity")
    return str(value)


def head(value):
    require(isinstance(value, str) and re.fullmatch("[a-f0-9]{40}", value), "ci_head")
    return value


def fact(project, metric, identity, at, amount, tags):
    require(at is not None, "ci_missing_timestamp")
    return dict(
        project=safe(project), metric=metric, id=digest([metric, *identity]), at=at, amount=amount, tags=tags
    )


def minimize(job, run_id, attempt, sha):
    """Omit names, step data, logs and labels from the on-disk page cursor."""
    require(
        job.get("run_id", run_id) == run_id
        and job.get("run_attempt", attempt) in (attempt, None)
        and job.get("head_sha", sha) == sha
        and job.get("status") == "completed"
        and job.get("conclusion") in CONCLUSIONS,
        "ci_job_scope",
    )
    labels = job.get("labels") or []
    require(
        isinstance(labels, list)
        and all(isinstance(s, str) for s in labels)
        and isinstance(job.get("name"), str),
        "ci_job_metadata",
    )
    row = dict(
        job_id=number(job["id"]),
        conclusion=job["conclusion"],
        runner=digest(sorted(set(labels))) if labels else "unknown",
        suite=digest(job["name"]),
        created=stamp(job.get("created_at")),
        start=stamp(job.get("started_at")),
        end=stamp(job.get("completed_at")),
    )
    if ci_timing.unassigned(job):
        row["unassigned"] = True
    return row


def timing_proof(prior_hash, row):
    tags = {k: v for k, v in row["tags"].items() if k != "proof"}
    return digest([prior_hash, row["project"], row["id"], row["metric"], row["at"], row["amount"], tags])


def reconcile_timing(row, old, stamp):
    """A corrected collection can be a first observation or a rescan of the original clocks."""
    tags = row["tags"]
    if not (row["metric"] in ("ci.job_seconds", "ci.queue_seconds")
            and tags.get("conclusion") == "cancelled" and tags.get("reason") == "runner_unassigned"
            and "revision" not in row and "supersedes" not in row):
        return row
    if old["revision"] == 2 and old["hash"] == stamp:
        return dict(row, revision=2)
    if old["revision"] == 1 and tags.get("proof") == timing_proof(old["hash"], row):
        return dict(row, revision=2, supersedes=old["hash"])
    return row


def attempt_facts(project, repository_id, run_id, attempt, sha, jobs, workflow=None):
    scope = dict(
        repository=number(repository_id), run_id=number(run_id), attempt=number(attempt), head=head(sha)
    )
    if workflow is not None:
        scope["workflow"] = number(workflow)
    key = [repository_id, run_id, attempt]
    require(jobs and len(set(j["job_id"] for j in jobs)) == len(jobs), "ci_missing_or_duplicate_jobs")
    timed, failed = [], []
    for j in jobs:
        tags = dict(scope, **{k: j[k] for k in ("job_id", "conclusion", "runner", "suite")})
        job = [*key, int(j["job_id"])]
        at = j["end"] or j["start"] or j["created"]
        yield fact(project, "ci.job", job, at, 1, tags)
        if j["conclusion"] == "skipped":
            continue
        if ci_timing.carried(attempt, j["created"], j["start"], j["end"]):
            continue
        timed.append(j)
        if j["conclusion"] in FAILURES:
            failed.append(j["end"])
        wait, work = between(j["created"], j["start"]), between(j["start"], j["end"])
        queued = j.get("unassigned") is True and wait == 0 and work is not None and work > 0
        for metric, seconds, corrected in (("ci.queue_seconds", wait, work), ("ci.job_seconds", work, 0)):
            row = fact(project, metric, job, at, seconds, tags)
            if queued:
                # Bind a rescan to the exact observation made by an older collector.
                prior = digest({k: row[k] for k in ("metric", "id", "at", "amount", "tags")})
                row.update(amount=corrected, tags=dict(tags, reason="runner_unassigned"))
                row["tags"]["proof"] = timing_proof(prior, row)
            yield row
    at = max(j["end"] or j["start"] or j["created"] for j in jobs)
    yield fact(project, "ci.retry", key, at, int(attempt > 1), scope)
    if timed:
        valid = all(between(j["created"], j["end"]) is not None for j in timed)
        start = min(j["created"] for j in timed) if valid else None
        span = max(j["end"] for j in timed) - start if valid else None
        yield fact(project, "ci.span_seconds", key, at, span, scope)
        if failed:
            delay = between(start, min(failed)) if all(failed) else None
            yield fact(project, "ci.first_failure_seconds", key, at, delay, scope)


def actions(project, repository_id, run_id, attempt, sha, jobs, workflow=None):
    return list(
        attempt_facts(
            project,
            repository_id,
            run_id,
            attempt,
            sha,
            [minimize(j, run_id, attempt, sha) for j in jobs],
            workflow,
        )
    )


def review(project, repository_id, pr, timeline, reviews, checks):
    """Conservative PR-level intervals. A later push never rewrites a prior decision's head."""
    key = [repository_id, pr["number"]]
    tags = dict(repository=number(repository_id), pull=number(pr["number"]))
    current = head(pr["head"]["sha"])
    created = stamp(pr.get("created_at"))
    require(created and type(pr.get("draft")) is bool, "review_readiness")
    events, facts = [], []
    ignored = unknown = 0
    for item in timeline:
        kind = item.get("event")
        if kind in TRANSITIONS:
            at = stamp(item.get("created_at"))
            require(at and at >= created, "review_timeline")
            events.append((at, 0, number(item["id"]), kind, None))
    require(len({e[2] for e in events}) == len(events), "review_duplicate")
    changes = sorted(e for e in events if e[3] in ("ready_for_review", "convert_to_draft"))
    initial_draft = changes[0][3] == "ready_for_review" if changes else pr["draft"]
    author = (pr.get("user") or {}).get("id")
    require(author and number(author), "review_author")
    for item in reviews:
        state = item["state"]
        user = item.get("user") or {}
        if state not in ("APPROVED", "CHANGES_REQUESTED") or user.get("id") == author:
            ignored += 1
            continue
        at = stamp(item.get("submitted_at"))
        if not user.get("id") or not at or at < created or not item.get("commit_id"):
            unknown += 1
            continue
        actor = {"Bot": "bot", "User": "user"}.get(user.get("type"), "unknown")
        details = dict(
            actor=actor, state=state.lower(), review_id=number(item["id"]), head=head(item["commit_id"])
        )
        events.append((at, 1, details["review_id"], "decision", details))

    first = opening = None if initial_draft else created
    draft, closed = initial_draft, False
    approval = requested = None
    approved, rounds = False, int(opening is not None)
    for at, _, sid, kind, data in sorted(events, key=lambda x: (x[0], x[1], int(x[2]))):
        if kind in ("closed", "convert_to_draft"):
            if kind == "closed":
                closed, requested = True, None
            else:
                draft = True
            opening = None
        elif kind == "decision":
            if draft or closed:
                ignored += 1
                continue
            item_tags = dict(tags, **data, round=str(rounds))
            ident = [*key, sid]
            facts.append(fact(project, "review.decision", ident, at, 1, item_tags))
            if opening:
                facts.append(fact(project, "review.wait_seconds", ident, at, at - opening, item_tags))
                opening = None
            if data["state"] == "changes_requested":
                requested = requested or at
                approval = None
            else:
                requested = None
                if data["head"] == current:
                    approval = at
                if not approved and first:
                    facts.append(fact(project, "review.approval_seconds", ident, at, at - first, item_tags))
                    approved = True
        else:
            if kind == "reopened":
                closed = False
            if kind == "ready_for_review":
                draft = False
            if closed or draft or opening:
                continue
            rounds += 1
            first, opening = first or at, at
            if requested:
                facts.append(
                    fact(
                        project,
                        "review.author_seconds",
                        [*key, sid],
                        at,
                        at - requested,
                        dict(tags, round=str(rounds)),
                    )
                )
                requested = None

    merged = stamp(pr.get("merged_at"))
    if merged and approval:
        facts.append(
            fact(
                project,
                "review.merge_seconds",
                [*key, current],
                merged,
                between(approval, merged),
                dict(tags, head=current),
            )
        )
    for check in checks:
        require(check.get("head_sha") == current, "github_check_head")
        if check.get("status") != "completed" or check.get("conclusion") == "skipped":
            continue
        end = stamp(check.get("completed_at"))
        if not end:
            unknown += 1
            continue
        check_id = number(check["id"])
        state = check.get("conclusion")
        require(state in CONCLUSIONS, "review_check_state")
        facts.append(
            fact(
                project,
                "review.check_seconds",
                [repository_id, check_id, end],
                end,
                between(stamp(check.get("started_at")), end),
                dict(repository=tags["repository"], check_id=check_id, head=current, state=state),
            )
        )
    observed = now()
    report = dict(
        number=pr["number"],
        head=current,
        observed=observed,
        rounds=rounds,
        ignored=ignored,
        incomplete=unknown,
        open_seconds=between(opening, observed) if pr["state"] == "open" else None,
        author_seconds=between(requested, observed) if pr["state"] == "open" else None,
    )
    return facts, report
