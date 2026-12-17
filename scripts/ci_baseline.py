"""Sample completed GitHub Actions runs with the operator's existing gh access."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import math
import os
import re
import subprocess
import sys


class Unavailable(Exception):
    pass


def page(path, kind, bound, *, fields=None):
    fields = fields or ("id,run_attempt,conclusion" if kind == "workflow_runs" else
                        "labels,created_at,started_at,completed_at,conclusion,status")
    projection = "{total_count, rows: [." + kind + "[] | {" + fields + "}]}"
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_DEBUG="")
    try:
        raw = subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "GET", path + f"&per_page={bound}",
                              "--jq", projection], stdin=subprocess.DEVNULL, capture_output=True,
                             check=True, timeout=20, env=env)
        result = json.loads(raw.stdout)
        rows, total = result["rows"], result["total_count"]
        if (isinstance(rows, list) and len(rows) <= bound and all(isinstance(r, dict) for r in rows)
                and type(total) is int and total >= len(rows)):
            return rows, total - len(rows)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        pass
    raise Unavailable()


def interval(start, end):
    try:
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
    except (TypeError, ValueError):
        return None
    if a.tzinfo and b.tzinfo and b >= a:
        return (b - a).total_seconds()


def timing(values):
    samples = sorted(x for x in values if x is not None)

    def rank(p):
        if samples:
            return samples[math.ceil(len(samples) * p / 100) - 1]

    return dict(observed=len(samples), missing=len(values) - len(samples), p50=rank(50), p95=rank(95))


def summarize(jobs):
    labels = defaultdict(list)
    for job in jobs:
        names = job.get("labels")
        if not isinstance(names, list) or not all(isinstance(x, str) and x for x in names):
            names = []
        for name in set(names) or {None}:
            labels[name].append(job)

    def metrics(rows):
        outcomes = Counter(row.get("conclusion") for row in rows)
        timed = [j for j in rows if j.get("status") == "completed" and j.get("conclusion") != "skipped"]
        waits = [interval(j.get("created_at"), j.get("started_at")) for j in timed]
        times = [interval(j.get("started_at"), j.get("completed_at")) for j in timed]
        elapsed = [x for x in times if x is not None]
        return dict(jobs=len(rows), failures=outcomes["failure"], timed_out=outcomes["timed_out"],
                    cancelled=outcomes["cancelled"], skipped=outcomes["skipped"], missing_conclusions=outcomes[None],
                    excluded_from_timing=len(rows) - len(timed), queue_seconds=timing(waits),
                    duration_seconds=timing(times),
                    total_job_minutes=round(sum(elapsed) / 60, 3) if elapsed else None)

    return dict(**metrics(jobs), missing_labels=len(labels.get(None, [])),
                by_label=[dict(label=name, **metrics(labels[name])) for name in sorted(labels, key=lambda x: x or "")])


def observe(repo, limit, fetch=page):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repo) or (
            repo.split("/")[1] in {".", ".."} or not 1 <= limit <= 30):
        raise ValueError()
    base = f"/repos/{repo}/actions/runs"
    runs, omitted = fetch(f"{base}?status=completed&exclude_pull_requests=true", "workflow_runs", limit)
    jobs = []
    unreadable = empty = truncated = 0
    for run in runs:
        key, attempt = run.get("id"), run.get("run_attempt")
        if any(type(n) is not int or n < 1 for n in (key, attempt)):
            unreadable += 1
            continue
        try:
            rows, more = fetch(f"{base}/{key}/attempts/{attempt}/jobs?page=1", "jobs", 100)
        except Unavailable:
            unreadable += 1
            continue
        jobs.extend(rows)
        truncated += more
        empty += not rows
    return dict(repository=repo, runs=len(runs), limit=limit, runs_omitted=omitted,
                run_failures=sum(r.get("conclusion") == "failure" for r in runs),
                runs_unreadable=unreadable, runs_without_jobs=empty,
                jobs_omitted_on_readable_pages=truncated, **summarize(jobs))


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError()


def main():
    parser = Parser(prog="millwright ci baseline", description=__doc__, allow_abbrev=False)
    parser.add_argument("repository", metavar="OWNER/REPO")
    parser.add_argument("--limit", type=int, default=10, help="completed runs to inspect (1–30, default 10)")
    try:
        args = parser.parse_args()
        report = observe(args.repository, args.limit)
        print(json.dumps(dict(schema=1, ok=True, result=report), ensure_ascii=True, indent=2))
        return 0
    except ValueError:
        reason = "expected_owner_repo_and_limit_1_to_30"
    except Unavailable:
        reason = "github_actions_unavailable"
    print(json.dumps(dict(schema=1, ok=False, reason=reason)))
    return 2


if __name__ == "__main__":
    sys.exit(main())
