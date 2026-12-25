"""Evidence for one historical push attempt. No write, retry or reporting decision."""

import base64
from collections import Counter
from datetime import datetime
import hashlib
import re

import github_actions
import github_app
from core import Error, digest, require, safe

TERMINAL = ("success", "failure", "cancelled", "skipped")


def positive(value):
    return type(value) is int and 0 < value < 2**63


def arguments(a):
    require(set(a) == {"id", "workflow", "run", "attempt", "head", "path", "caller_sha256", "groups"}
            and all(positive(a[k]) for k in ("workflow", "run", "attempt"))
            and isinstance(a["path"], str) and ".." not in a["path"]
            and re.fullmatch(r"\.github/workflows/[A-Za-z0-9_][A-Za-z0-9_.-]{0,190}\.ya?ml", a["path"])
            and isinstance(a["caller_sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", a["caller_sha256"])
            and isinstance(a["groups"], dict) and 1 <= len(a["groups"]) <= 32, "github_arguments")
    github_actions.commit(a["head"])
    for key, spec in a["groups"].items():
        safe(key)
        require(isinstance(spec, dict) and set(spec) <= {"name", "children"}
                and isinstance(spec.get("name"), str) and 1 <= len(spec["name"]) <= 256
                and spec["name"].strip() == spec["name"] and not re.search(r"[\x00-\x1f]", spec["name"])
                and type(spec.get("children", False)) is bool, "github_arguments")


def header(c, app, a, base, path):
    item = github_actions.get(c, app, path, "actions")
    for key in ("repository", "head_repository"):
        repo = item[key]
        require(positive(repo["id"]) and repo["id"] == app["repository_id"]
                and repo["full_name"] == app["repository"], "github_target_changed")
    require(all(positive(item[k]) and item[k] == a[arg] for k, arg in
                (("workflow_id", "workflow"), ("run_attempt", "attempt"), ("id", "run")))
            and item["head_branch"] == app["branch"] and item["event"] == "push"
            and item["head_sha"] == item["head_commit"]["id"] == a["head"]
            and item["path"] == a["path"] and positive(item["check_suite_id"])
            and item["url"] == base + f"/actions/runs/{a['run']}"
            and item["workflow_url"] == base + f"/actions/workflows/{a['workflow']}"
            and item["jobs_url"] == base + path + "/jobs", "github_attempt_target")
    message = item["head_commit"]["message"]
    require(isinstance(message, str) and item["status"] == "completed"
            and item["conclusion"] in TERMINAL, "github_attempt_incomplete")
    references = item.get("referenced_workflows")
    if references is not None:
        require(isinstance(references, list) and all(isinstance(r, dict)
                and isinstance(r.get("path"), str) and r["path"] and isinstance(r.get("sha"), str)
                and re.fullmatch("[0-9a-f]{40}", r["sha"]) for r in references), "github_attempt_incomplete")
    # No commit messages, workflow bodies, step output or referenced paths in the receipt.
    return dict(check_suite=item["check_suite_id"], conclusion=item["conclusion"],
                skip_ci="[skip ci]" in message.lower(), references_sha256=digest(references))


def caller(c, app, a):
    obj = github_actions.get(c, app, f"/contents/{a['path']}?ref={a['head']}", "contents")
    require(obj["type"] == "file" and obj["path"] == a["path"] and obj["encoding"] == "base64"
            and isinstance(obj["content"], str) and positive(obj["size"]), "github_caller")
    raw = base64.b64decode("".join(obj["content"].splitlines()), validate=True)
    require(len(raw) == obj["size"] and digest(raw) == a["caller_sha256"]
            and hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest() == obj["sha"], "github_caller")


def jobs(c, app, a, base, path):
    rows = github_actions.pages(c, app, path, "actions", "jobs", limit=11)
    require(len(rows) <= 1000, "github_attempt_incomplete")
    result = {}
    for row in rows:
        n = row["id"]
        require(positive(n) and positive(row["run_id"]) and row["run_id"] == a["run"]
                and positive(row["run_attempt"]) and row["run_attempt"] == a["attempt"]
                and row["head_sha"] == a["head"] and row["head_branch"] == app["branch"]
                and row["url"] == base + f"/actions/jobs/{n}"
                and row["run_url"] == base + f"/actions/runs/{a['run']}"
                and row["check_run_url"] == base + f"/check-runs/{n}"
                and isinstance(row["name"], str) and row["name"].strip(), "github_attempt_job")
        result[n] = {key: row[key] for key in ("name", "status", "conclusion")}
        for key in ("created_at", "completed_at"):
            if key in row:
                result[n][key] = row[key]
    return result


def terminal(job):
    return job["status"] == "completed" and job["conclusion"] in TERMINAL


def created(job):
    return datetime.strptime(job["created_at"], "%Y-%m-%dT%H:%M:%SZ")


def reconcile(c, app, a, base, meta, all_jobs):
    if not all_jobs:
        require(meta["conclusion"] == "cancelled", "github_attempt_incomplete")
        return "empty_cancelled", {}
    if all(map(terminal, all_jobs.values())):
        return "attempt", all_jobs
    # A successful run can retain an obsolete queued job. Never take the latest
    # attempt as a replacement for history. Require all completed IDs to agree.
    finished = {n: job for n, job in all_jobs.items() if terminal(job)}
    require(meta["conclusion"] == "success" and len(finished) == len(all_jobs) - 1
            and all(v["conclusion"] in ("success", "skipped") for v in finished.values()),
            "github_attempt_incomplete")
    old, = (v for n, v in all_jobs.items() if n not in finished)
    matches = [j for j in finished.values() if j["name"] == old["name"]]
    require(old["status"] == "queued" and old["conclusion"] is None and old["completed_at"] is None
            and len(matches) == 1 and matches[0]["conclusion"] == "success"
            and created(old) < created(matches[0]), "github_attempt_incomplete")
    current = jobs(c, app, a, base, f"/actions/runs/{a['run']}/jobs?filter=latest")
    require(current == finished, "github_attempt_incomplete")
    return "latest", current


def summarize(groups, accepted):
    counts = {k: Counter() for k in groups}
    exact, other = set(), 0
    for job in accepted.values():
        name = job["name"]
        matched = [k for k, spec in groups.items() if name == spec["name"] or
                   (spec.get("children") and name.startswith(spec["name"] + " / "))]
        if not matched:
            other += 1
            continue
        require(len(matched) == 1, "github_attempt_ambiguous")
        key, = matched
        if name == groups[key]["name"]:
            exact.add(key)
        counts[key][job["conclusion"]] += 1
    require(all(sum(counts[k].values()) == 1 for k in exact), "github_attempt_ambiguous")
    return dict(groups={k: dict(v) for k, v in counts.items()}, other=other,
                missing=sorted(k for k, v in counts.items() if not v), observed=len(accepted))


def observe(c, app, a):
    arguments(a)
    base = github_app.ORIGIN + "/repos/" + app["repository"]
    path = f"/actions/runs/{a['run']}/attempts/{a['attempt']}"
    try:
        meta = header(c, app, a, base, path)
        caller(c, app, a)
        raw = jobs(c, app, a, base, path + "/jobs")
        basis, selected = reconcile(c, app, a, base, meta, raw)
        facts = summarize(a["groups"], selected)
        require(meta == header(c, app, a, base, path), "github_attempt_changed")
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise Error("github_attempt_incomplete") from None
    scope = {k: a[k] for k in ("id", "workflow", "run", "attempt", "head", "path", "caller_sha256")}
    result = dict(scope, **meta, **facts, repository_id=app["repository_id"], binding_revision=app["rev"],
                  project=app["project"], branch=app["branch"], instance=c.instance,
                  basis=basis, superseded=len(raw)-len(selected), groups_sha256=digest(a["groups"]),
                  grants_execution=False)
    return dict(result, evidence_sha256=digest([result, sorted(raw.items()), sorted(selected)]))
