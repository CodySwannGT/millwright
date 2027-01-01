"""Observe a bounded GitHub Actions job sample for an existing local standing objective."""
from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_baseline import Parser, Unavailable, page, timing
import ci_timing
from factory_common import ID, Invalid, SCRIPTS, directory, encode, lock, private, read, require, save, sha, valid

MAX_RUNS = 100
RUN = "id,run_attempt,status,conclusion,path,updated_at,repository_id:.repository.id,repo:.repository.full_name"
JOB = "id,run_id,run_attempt,status,conclusion,created_at,started_at,completed_at"
TIMED = {"success", "neutral", "failure", "timed_out"}
EXCLUDED = {"skipped", "cancelled"}


class CoverageGap(Invalid):
    def __init__(self, coverage):
        super().__init__("ci_gap_previous_head_not_found")
        self.coverage = coverage


def rpc(op, *, target=None, **args):
    exe = SCRIPTS.parent / "bin/millwright"
    if not exe.is_file():
        exe = SCRIPTS.parent / "target/release/millwright"
    q = dict(schema=1, op=op, args=args)
    if target:
        q["target"] = target
    p = subprocess.run([exe, "rpc"], input=encode(q), capture_output=True, timeout=90,
                       env={k: os.environ[k] for k in ("PATH", "HOME", "MW_HOME") if k in os.environ})
    answer = json.loads(p.stdout)
    if not answer.get("ok"):
        reason = answer.get("reason")
        raise Invalid(reason if valid(ID, reason) else "controller_request_failed")
    require(p.returncode == 0 and valid(ID, answer.get("instance")), "controller_request_failed")
    return answer


def positive(n):
    return type(n) is int and n > 0


def timestamp(raw):
    try:
        x = datetime.fromisoformat(raw)
        if x.tzinfo and x.timestamp() >= 0:
            return x.timestamp()
    except (ValueError, TypeError, OverflowError):
        pass
    raise Invalid("invalid_github_timestamp")


def binding(args):
    require(valid(ID, args.project) and valid(ID, args.objective) and 1 <= args.limit <= MAX_RUNS
            and valid(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/[A-Za-z0-9_.-]{1,100}", args.repository)
            and not args.repository.lower().endswith((".", ".git")), "invalid_ci_scope_or_limit")
    if args.lookback is not None:
        require(args.limit <= args.lookback <= MAX_RUNS, "invalid_ci_lookback")
        require(not args.allow_gap, "lookback_cannot_allow_gap")
    source = "github-actions:" + args.repository.lower()
    if args.workflow is not None:
        require(valid(r"[A-Za-z0-9_.-]{1,100}\.ya?ml", args.workflow), "invalid_workflow_filename")
        source += ":" + args.workflow
    r = rpc("record", kind="objective", id=args.objective)
    o = r["result"]
    expected = dict(id=args.objective, project=args.project, source=source, metric="duration_seconds",
                    cohort="ci", denominator="jobs", direction="minimize", window=0)
    standing = o.get("standing") or {}
    require(all(o.get(k) == v for k, v in expected.items()) and positive(o.get("rev"))
            and standing.get("statistic") == "p95" and positive(standing.get("seconds"))
            and set(o.get("guardrails", {})) == {"failed"}, "ci_objective_mismatch")
    return r["instance"], o


def jobs(base, run, fetch):
    rid, attempt = run["id"], run["run_attempt"]
    rows, omitted = fetch(f"{base}/runs/{rid}/attempts/{attempt}/jobs?page=1", "jobs", 100, fields=JOB)
    require(not omitted, "incomplete_job_page")
    # GitHub can cancel a queued run before it creates any job. Only that run may have none.
    require(rows or run.get("conclusion") == "cancelled", "run_without_jobs")
    minimized = []
    for job in rows:
        conclusion = job.get("conclusion")
        require(positive(job.get("id")) and job.get("run_id") == rid and job.get("run_attempt") in (None, attempt)
                and job.get("status") == "completed" and conclusion in TIMED | EXCLUDED,
                "invalid_or_incomplete_job")
        duration = at = None
        if conclusion in TIMED:
            start, end = timestamp(job.get("started_at")), timestamp(job.get("completed_at"))
            require(start <= end <= time.time(), "invalid_job_timing")
            if attempt > 1:
                created = timestamp(job.get("created_at"))
                require(created <= time.time(), "invalid_job_timing")
                if ci_timing.carried(attempt, created, start, end):
                    minimized.append([job["id"], "carried", None, None])
                    continue
                require(created <= start, "invalid_job_timing")
            duration, at = end - start, int(end)
        minimized.append([job["id"], conclusion, duration, at])
    return minimized


def run_window(a, endpoint, cache, fetch):
    # One page keeps the head and the overlap in the same GitHub response.
    anchor = cache.get("recorded_head")
    require(anchor is None or positive(anchor), "invalid_ci_cache")
    bound = a.lookback if anchor is not None and a.lookback is not None else a.limit
    runs, omitted = fetch(endpoint + "?status=completed&exclude_pull_requests=true",
                          "workflow_runs", bound, fields=RUN)
    require(0 < len(runs) <= bound and (len(runs) == bound or not omitted), "missing_or_incomplete_runs")
    repo_id = runs[0].get("repository_id")
    require(positive(repo_id) and cache.get("repository_id", repo_id) == repo_id, "ci_repository_changed")
    ids = [r.get("id") for r in runs]
    require(all(map(positive, ids)) and len(set(ids)) == len(ids), "invalid_or_unexpected_run")
    position = ids.index(anchor) + 1 if anchor in ids else None
    count = min(len(runs), max(a.limit, position or 0))
    for run in runs[:count]:
        require(positive(run.get("run_attempt"))
                and run.get("repo", "").lower() == a.repository.lower() and run.get("repository_id") == repo_id
                and (not a.workflow or run.get("path") == ".github/workflows/" + a.workflow)
                and run.get("status") == "completed" and run.get("conclusion") in TIMED | EXCLUDED,
                "invalid_or_unexpected_run")
    coverage = dict(head=ids[0], previous_head=anchor, position=position, page_runs=len(runs), lookback=a.lookback)
    return runs[:count], omitted + len(runs) - count, coverage


def sample(a, o, cache, fetch):
    base = "/repos/" + a.repository + "/actions"
    endpoint = base + ("/workflows/" + a.workflow if a.workflow else "") + "/runs"
    runs, omitted, coverage = run_window(a, endpoint, cache, fetch)
    anchor = coverage["previous_head"]
    gap = anchor is not None and coverage["position"] is None
    if gap and a.lookback is not None and a.record:
        raise CoverageGap(coverage)
    cutoff = int(time.time()) - o["standing"]["seconds"]
    repo_id = runs[0]["repository_id"]
    counts, seen = Counter(), set()
    durations, events, attempts = [], [], {}
    for run in runs:
        rid, attempt = run["id"], run["run_attempt"]
        counts["prior_attempts_outside_sample"] += attempt - 1
        release = sha(encode([repo_id, rid, attempt]))
        key = sha(encode([release, timestamp(run.get("updated_at")), run["conclusion"]]))
        if attempt > 1:
            # Older retry projections did not distinguish copied results. Keep the coverage anchor.
            key = sha(encode([key, "created_at"]))
        rows = cache.get("attempts", {}).get(key)
        if not rows:
            # A jobless cancelled attempt is read again every time and never cached.
            rows = jobs(base, run, fetch)
        else:
            counts["cached_attempts"] += 1
        if rows:
            attempts[key] = rows
        require(any(row[1] in TIMED for row in rows) or
                (run["conclusion"] == "cancelled" and (not rows or any(row[1] == "cancelled" for row in rows))),
                "run_without_timed_jobs")
        if not rows:
            counts["cancelled_before_jobs"] += 1
        if run["conclusion"] in ("failure", "timed_out"):
            require(any(row[1] in ("failure", "timed_out") for row in rows), "missing_failed_job")
        for job_id, conclusion, seconds, at in rows:
            require(job_id not in seen, "duplicate_job")
            seen.add(job_id)
            if conclusion in EXCLUDED or conclusion == "carried":
                counts[conclusion] += 1
                continue
            if at <= cutoff:
                counts["outside_window"] += 1
                continue
            durations.append(seconds)
            subject = sha(encode([repo_id, job_id]))
            event = dict(subject=subject, release=release, source=o["source"], cohort="ci", at=at)
            events.append(dict(event, id=subject + "-duration", kind="duration_seconds", amount=seconds))
            if conclusion in ("failure", "timed_out"):
                counts["failed"] += 1
                events.append(dict(event, id=subject + "-failed", kind="failed", amount=1))
    require(any(row[1] in TIMED for rows in attempts.values() for row in rows), "no_timed_jobs")
    report = dict(project=a.project, objective=a.objective, revision=o["rev"], source=o["source"],
                  sample="latest_completed_runs_latest_attempt", limit=a.limit, runs=len(runs), runs_omitted=omitted,
                  prior_attempts_outside_sample=counts["prior_attempts_outside_sample"], cached_attempts=counts["cached_attempts"],
                  jobs=len(seen), excluded={k: counts[k] for k in ("skipped", "cancelled", "outside_window")},
                  failed=counts["failed"], duration_seconds=timing(durations), cutoff=cutoff, gap=gap, recorded=False)
    if a.lookback is not None:
        report["coverage"] = coverage
    if counts["cancelled_before_jobs"]:
        report["excluded"]["cancelled_before_jobs"] = counts["cancelled_before_jobs"]
    if counts["carried"]:
        report["excluded"]["carried"] = counts["carried"]
    updated = dict(repository_id=repo_id, attempts=attempts, recorded_head=anchor)
    return report, events, updated, runs[0]["id"]


def observe(a, fetch=page):
    instance, objective = binding(a)
    folder = directory() / ".ci-observe"
    folder.mkdir(mode=0o700, exist_ok=True)
    private(folder)
    key = sha(encode([1, instance, a.project, a.objective, objective["rev"], objective["source"]]))
    path = folder / (key + ".json")
    fd = lock(folder)
    try:
        cache = read(path) if path.exists() else {}
        if cache:
            require(cache.pop("checksum", None) == sha(encode(cache)), "invalid_ci_cache")
        report, events, updated, head = sample(a, objective, cache, fetch)
        require(events, "no_timed_jobs_in_standing_window")
        if a.record:
            require(not report["gap"] or a.allow_gap, "ci_gap_increase_limit_or_explicitly_allow_gap")
            result = rpc("objective.record", target=instance, id=a.objective, revision=objective["rev"], events=events)
            updated["recorded_head"] = head
            report.update(recorded=True, outcome=result["result"])
        if updated != cache:
            save(path, dict(updated, checksum=sha(encode(updated))))
        return report
    finally:
        os.close(fd)


def main():
    p = Parser(prog="millwright ci observe", description=__doc__, allow_abbrev=False)
    p.add_argument("repository", metavar="OWNER/REPO")
    p.add_argument("--project", required=True)
    p.add_argument("--objective", required=True)
    p.add_argument("--limit", type=int, default=30,
                   help=f"latest completed runs, 1–{MAX_RUNS} (default 30)")
    p.add_argument("--lookback", type=int,
                   help=f"extend through the previous recorded head, up to this many runs total (--limit to {MAX_RUNS})")
    p.add_argument("--workflow", help="workflow filename, for example checks.yml")
    p.add_argument("--record", action="store_true", help="append this bounded sample to the local objective")
    p.add_argument("--allow-gap", action="store_true", help="accept missing history since the last recorded head")
    try:
        a = p.parse_args()
        require(not a.allow_gap or a.record, "allow_gap_requires_record")
        print(json.dumps(dict(schema=1, ok=True, result=observe(a)), indent=2))
        return 0
    except CoverageGap as exc:
        print(json.dumps(dict(schema=1, ok=False, reason=str(exc), gap=True, recorded=False, coverage=exc.coverage)))
        return 2
    except Invalid as exc:
        reason = str(exc)
    except Unavailable:
        reason = "github_actions_unavailable"
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError, AttributeError):
        reason = "invalid_ci_inputs_or_transport_failure"
    print(json.dumps(dict(schema=1, ok=False, reason=reason)))
    return 2


if __name__ == "__main__":
    sys.exit(main())
