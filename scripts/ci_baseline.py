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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
import ci_timing


class Unavailable(Exception):
    pass


def project(kind, fields):
    # The page's own type travels with it, so that read() can refuse an object or null in Python.
    return ("{total_count, kind: (." + kind + "|type), "
            "rows: (if (." + kind + "|type) == \"array\" then [." + kind + "[] | {" + fields + "}] else null end)}")


def read(result, bound):
    """The rows and how many are left, from one projected page; only a native array of rows counts."""
    rows, total = result["rows"], result["total_count"]
    if (result["kind"] == "array" and isinstance(rows, list) and len(rows) <= bound and all(isinstance(r, dict) for r in rows)
            and type(total) is int and total >= len(rows)):
        return rows, total - len(rows)
    raise Unavailable()


def page(path, kind, bound, *, fields=None):
    fields = fields or ("id,run_attempt,conclusion" if kind == "workflow_runs" else
                        "labels,created_at,started_at,completed_at,conclusion,status,run_attempt,"
                        "runner_id,runner_group_id,runner_name:(if .runner_name == \"\" then \"\" else null end),"
                        "runner_group_name:(if .runner_group_name == \"\" then \"\" else null end),"
                        "steps:(if .steps == [] then [] else null end)")
    projection = project(kind, fields)
    env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1", GH_DEBUG="")
    try:
        raw = subprocess.run(["gh", "api", "--hostname", "github.com", "--method", "GET", path + f"&per_page={bound}",
                              "--jq", projection], stdin=subprocess.DEVNULL, capture_output=True,
                             check=True, timeout=20, env=env)
        return read(json.loads(raw.stdout), bound)
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
        pass
    raise Unavailable()


def timestamp(value):
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else None


def interval(start, end):
    if start is not None and end is not None and end >= start:
        return (end - start).total_seconds()


def intervals(job):
    if job.get("status") != "completed" or job.get("conclusion") == "skipped":
        return None
    created, start, end = (timestamp(job.get(k)) for k in ("created_at", "started_at", "completed_at"))
    if ci_timing.carried(job.get("run_attempt"), created, start, end):
        return None
    if ci_timing.unassigned(job) and interval(created, end) is not None:
        start = end
    return interval(created, start), interval(start, end)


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
        timed = [pair for j in rows if (pair := intervals(j)) is not None]
        waits = [wait for wait, _ in timed]
        times = [work for _, work in timed]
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
