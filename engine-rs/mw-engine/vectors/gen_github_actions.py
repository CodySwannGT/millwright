"""Record Python's GitHub action helpers on synthetic GitHub replies for the Rust port (issue #234).

Run from the repository root: python3 -I -B engine-rs/mw-engine/vectors/gen_github_actions.py
`github_app.api` is replaced by a table of canned replies keyed "METHOD path": a list of replies is
consumed in order and its last entry repeats. Each reply is {"ok": value} or {"error": code}. No
network and no factory data. Writes vectors/github_actions.json.
"""

import base64
import copy
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[2] / "engine"))

import github_actions  # noqa: E402
import github_app  # noqa: E402
import github_attempt  # noqa: E402
import github_reports  # noqa: E402
from core import Error  # noqa: E402

REPLIES = {}
CALLS = []


def fake(c, app, method, path, permissions, body=None):
    CALLS.append([method, path, permissions, body])
    queue = REPLIES.get(f"{method} {path}")
    if queue is None:
        raise Error("github_unreachable")
    reply = queue.pop(0) if len(queue) > 1 else queue[0]
    if "error" in reply:
        raise Error(reply["error"])
    return copy.deepcopy(reply["ok"])


github_app.api = fake


class C:
    instance = "inst"


def outcome(fn):
    try:
        return {"ok": fn()}
    except Error as e:
        return {"error": e.code, "message": str(e)}
    except RecursionError:
        return {"raised": "RecursionError"}
    except Exception as e:  # noqa: BLE001
        return {"raised": type(e).__name__}


CASES = []


def record(kind, args, replies=None):
    REPLIES.clear()
    CALLS.clear()
    for k, v in (replies or {}).items():
        REPLIES[k] = copy.deepcopy(v)
    fns = {
        "checks": lambda: github_actions.checks(C(), *copy.deepcopy(args)),
        "observe": lambda: github_actions.observe(C(), *copy.deepcopy(args)),
        "pull": lambda: github_actions.pull(C(), *copy.deepcopy(args)),
        "issue": lambda: github_actions.issue(C(), *copy.deepcopy(args)),
        "comment_view": lambda: list(github_actions.comment_view(C(), *copy.deepcopy(args))),
        "edit": lambda: github_actions.edit(*copy.deepcopy(args)),
        "public_text": lambda: github_actions.public_text(*args),
        "reported_name": lambda: github_actions.reported_name(*args),
        "attempt": lambda: github_attempt.observe(C(), *copy.deepcopy(args)),
        "labels": lambda: github_reports.labels(*copy.deepcopy(args)),
        "issues": lambda: github_reports.issues(C(), *copy.deepcopy(args)),
        "acknowledgment": lambda: github_reports.acknowledgment(*copy.deepcopy(args)),
    }
    expect = outcome(fns[kind])
    CASES.append({"kind": kind, "args": args, "replies": replies or {}, "expect": expect,
                  "calls": copy.deepcopy(CALLS)})


SHA = "a" * 40
BASE = "b" * 40
APP = dict(id="gh", project="demo", repo="app", branch="main", repository="octo/widgets", repository_id=42,
           github=dict(app_id=7, installation_id=8), actions=["checks"], enabled=True, rev=1)


def pr(**k):
    d = dict(number=5, id=500, state="open", draft=False, merged=False, mergeable=True, mergeable_state="clean",
             title="T", body="B", updated_at="u1",
             head=dict(sha=SHA, ref="feature", repo=dict(id=42)), base=dict(sha=BASE, ref="main", repo=dict(id=42)))
    d.update(k)
    return d


def run(i, name, status="completed", conclusion="success", app=None, **k):
    d = dict(id=i, name=name, status=status, conclusion=conclusion, head_sha=SHA,
             app=app if app is not None else {"id": 15368, "slug": "github-actions"})
    d.update(k)
    return d


def page(field, rows, **k):
    return dict({field: rows, "total_count": len(rows)}, **k)


def check_replies(runs=(), statuses=(), reviews=(), rules=(), target=None, protection=None, branch="main"):
    t = target or dict(name=branch, commit=dict(sha=BASE), protected=True, protection=protection)
    return {
        f"GET /branches/{branch}": [{"ok": t}],
        f"GET /commits/{SHA}/check-runs?filter=latest&per_page=100&page=1": [{"ok": page("check_runs", list(runs))}],
        f"GET /commits/{SHA}/status?per_page=100&page=1": [{"ok": page("statuses", list(statuses), sha=SHA)}],
        "GET /pulls/5/reviews?per_page=100&page=1": [{"ok": list(reviews)}],
        f"GET /rules/branches/{branch}?per_page=100&page=1": [{"ok": list(rules)}],
    }


green = [run(1, "build"), run(2, "lint", conclusion="skipped")]
record("checks", [APP, pr()], check_replies(green))
record("checks", [APP, pr()], check_replies(green, statuses=[dict(id=9, context="ci/x", state="success")]))
record("checks", [APP, pr()], check_replies([run(1, "build", status="in_progress", conclusion=None)]))
record("checks", [APP, pr()], check_replies([run(1, "build", conclusion="failure")]))
record("checks", [APP, pr()], check_replies([]))
record("checks", [APP, pr()], check_replies(green, protection={"required_status_checks": {"contexts": ["build", "deploy"]}}))
record("checks", [APP, pr()], check_replies(green, protection={"required_status_checks": {
    "checks": [{"context": "build", "app_id": 15368}]}}))
record("checks", [APP, pr()], check_replies(green, protection={"required_status_checks": {
    "checks": [{"context": "build", "app_id": 99}]}}))
record("checks", [APP, pr()], check_replies(green, rules=[
    {"type": "required_status_checks", "parameters": {"required_status_checks": [
        {"context": "build", "integration_id": 15368}, {"context": "lint"}]}},
    {"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]))
reviews = [dict(id=1, state="APPROVED", user=dict(id=3)), dict(id=2, state="COMMENTED", user=dict(id=4)),
           dict(id=3, state="CHANGES_REQUESTED", user=dict(id=4)), dict(id=4, state="DISMISSED", user=dict(id=4))]
record("checks", [APP, pr()], check_replies(green, reviews=reviews, rules=[
    {"type": "pull_request", "parameters": {"required_approving_review_count": 1}}]))
record("checks", [APP, pr()], check_replies(green, reviews=reviews[:3]))
record("checks", [APP, pr(draft=True, mergeable_state="blocked")], check_replies(green))
record("checks", [APP, pr()], check_replies([run(1, "build", head_sha="c" * 40)]))
record("checks", [APP, pr()], check_replies(green, target=dict(name="main", commit=dict(sha="c" * 40), protected=True)))
record("checks", [APP, pr(base=dict(sha="x", ref="main", repo=dict(id=42)))], check_replies(green))
replies = check_replies(green)
replies[f"GET /commits/{SHA}/check-runs?filter=latest&per_page=100&page=1"] = [{"ok": dict(check_runs=green, total_count=3)}]
record("checks", [APP, pr()], replies)
replies = check_replies(green)
replies[f"GET /commits/{SHA}/status?per_page=100&page=1"] = [{"ok": page("statuses", [], sha="d" * 40)}]
record("checks", [APP, pr()], replies)
record("checks", [APP, pr()], check_replies([run(1, "build"), run(1, "lint")]))
record("checks", [APP, pr()], check_replies([run(1, "bad\u0000name", conclusion="failure")]))
record("checks", [APP, pr(base=dict(sha=BASE, ref="rel/1 x", repo=dict(id=42)))], check_replies(green, branch="rel%2F1%20x"))
# Required successes from a pinned App, and step proofs from its jobs.
pinned = dict(APP, required_success={"build": 15368})
record("checks", [pinned, pr()], check_replies(green))
record("checks", [pinned, pr()], check_replies([run(1, "build"), run(3, "build", app={"id": 99})]))
record("checks", [pinned, pr()], check_replies([run(1, "build", conclusion="neutral")]))
url = "https://github.com/octo/widgets/actions/runs/77/job/88"
stepped = dict(pinned, required_steps={"build": ["test", "compile"]})
job = dict(id=88, run_id=77, run_attempt=1, name="build", html_url=url,
           check_run_url="https://api.github.com/repos/octo/widgets/check-runs/1", head_sha=SHA,
           status="completed", conclusion="success",
           steps=[dict(number=1, name="compile", status="completed", conclusion="success"),
                  dict(number=2, name="test", status="completed", conclusion="success"),
                  dict(number=3, name="other", status="completed", conclusion="failure")])
proved = [run(1, "build", details_url=url)]
r = check_replies(proved)
r["GET /actions/jobs/88"] = [{"ok": job}]
record("checks", [stepped, pr()], r)
for change in [dict(run_attempt=0), dict(name="other"), dict(steps=job["steps"][:1]),
               dict(steps=job["steps"] + [dict(number=1, name="x", status="completed", conclusion="success")]),
               dict(steps=job["steps"] + [dict(number=4, name="test", status="completed", conclusion="success")]),
               dict(steps=[dict(job["steps"][0], conclusion="skipped"), job["steps"][1]]),
               dict(head_sha="c" * 40), dict(id=89), dict(steps="none")]:
    r = check_replies(proved)
    r["GET /actions/jobs/88"] = [{"ok": dict(job, **change)}]
    record("checks", [stepped, pr()], r)
record("checks", [stepped, pr()], check_replies([run(1, "build", details_url="https://github.com/octo/widgets/actions/runs/077/job/88")]))
record("checks", [stepped, pr()], check_replies([run(1, "build", details_url="https://example.com/x")]))
record("checks", [stepped, pr()], check_replies([run(1, "build", details_url=url, app={"id": 15368, "slug": "other"})]))
record("checks", [dict(APP, required_steps={"build": ["test"]}), pr()], check_replies(green))
record("checks", [dict(APP, required_success={"build": 0}), pr()], check_replies(green))
# Pulls, issues and comment threads.
record("pull", [APP, 5], {"GET /pulls/5": [{"ok": pr()}]})
record("pull", [APP, 5], {"GET /pulls/5": [{"ok": pr(number=6)}]})
record("pull", [APP, 5], {"GET /pulls/5": [{"ok": pr(base=dict(sha=BASE, ref="main", repo=dict(id=41)))}]})
record("pull", [APP, 5], {"GET /pulls/5": [{"error": "github_unavailable"}]})
item = dict(id=600, number=6, state="open", locked=False, title="Bug", body="Body", updated_at="u", comments=2,
            repository_url="https://api.github.com/repos/octo/widgets", labels=[{"name": "Ops"}])
record("issue", [APP, 6], {"GET /issues/6": [{"ok": item}]})
record("issue", [APP, 6], {"GET /issues/6": [{"ok": dict(item, pull_request={})}]})
record("issue", [APP, 6], {"GET /issues/6": [{"ok": dict(item, number=True)}]})
record("issue", [APP, 6], {"GET /issues/6": [{"ok": dict(item, repository_url="https://api.github.com/repos/x/y")}]})
record("issue", [dict(APP, label="ops")], {})
record("issue", [dict(APP, label="OPS"), 6], {"GET /issues/6": [{"ok": item}]})
record("issue", [dict(APP, label="dev"), 6], {"GET /issues/6": [{"ok": item}]})
record("issue", [dict(APP, label="ops"), 6], {"GET /issues/6": [{"ok": dict(item, labels=["ops"])}]})
record("issue", [APP, 6], {"GET /issues/6": [{"ok": []}]})
rows = [dict(id=1, body="hello"), dict(id=2, body="x mw-comment-k y")]
record("comment_view", [APP, 6, "mw-comment-k"], {"GET /issues/6": [{"ok": item}],
       "GET /issues/6/comments?per_page=100&page=1": [{"ok": rows}]})
record("comment_view", [APP, 6, "mw-comment-k"], {"GET /issues/6": [{"ok": dict(item, comments=3)}],
       "GET /issues/6/comments?per_page=100&page=1": [{"ok": rows}]})
record("comment_view", [APP, 6, "mw-comment-k"], {"GET /issues/6": [{"ok": item}],
       "GET /issues/6/comments?per_page=100&page=1": [{"ok": [rows[0], dict(rows[1], id=1)]}]})
record("comment_view", [APP, 6, "mw-comment-k"], {"GET /issues/6": [{"ok": item}],
       "GET /issues/6/comments?per_page=100&page=1": [{"ok": [rows[0], dict(rows[1], body=None)]}]})
record("comment_view", [APP, 6, "mw-comment-k"], {"GET /issues/6": [{"ok": dict(item, id=0)}]})
many = [dict(id=i + 1, body="b") for i in range(100)]
record("comment_view", [APP, 6, "mw-comment-k"], {"GET /issues/6": [{"ok": dict(item, comments=101)}],
       "GET /issues/6/comments?per_page=100&page=1": [{"ok": many}],
       "GET /issues/6/comments?per_page=100&page=2": [{"ok": [dict(id=101, body="mw-comment-k")]}]})
record("comment_view", [APP, 6, "mw-comment-k"], {"GET /issues/6": [{"ok": item}],
       "GET /issues/6/comments?per_page=100&page=1": [{"ok": many + [dict(id=200, body="b")]}]})
# Edits.
for changes in [{"state": "closed"}, {"title": "New"}, {"title": "Bug"}, {}, {"x": 1}, {"state": "gone"},
                {"title": " "}, {"title": "a\nb"}, {"title": "a" * 501}, {"body": "new body", "state": "closed"},
                {"body": None}, {"title": 5}, [], {"body": "ghs_abc"}, {"body": "password=hunter22"},
                {"title": "T\u0085x"}]:
    record("edit", [item, changes])
for value in ["fine", "ghu_x", "-----BEGIN PRIVATE KEY-----", "x" * 5000, "x" * 5001, "a\u0000b", 5, None,
              "AKIAABCDEFGHIJKLMNOP"]:
    record("public_text", [value])
for value in ["build", "x\u0000y", "a" * 501, 5, "ghp_" + "a" * 36]:
    record("reported_name", [value])
# Observations without a ledger write.
timeline = [dict(event="committed", sha=SHA), dict(event="ready_for_review", id=1, created_at="2026-01-01T00:00:00Z")]
opened = pr(created_at="2026-01-01T00:00:00Z", user=dict(id=9, type="User"), state="closed",
            closed_at="2026-01-02T00:00:00Z")  # Closed: no interval runs to the clock.
reviewed = [dict(reviews[0], submitted_at="2026-01-01T01:00:00Z", commit_id=SHA, user=dict(id=3, type="User")),
            dict(reviews[2], submitted_at="2026-01-01T02:00:00Z", commit_id=SHA, user=dict(id=4, type="Bot")),
            dict(reviews[1], submitted_at="2026-01-01T03:00:00Z")]
obs = {"GET /pulls/5": [{"ok": opened}],
       "GET /issues/5/timeline?per_page=100&page=1": [{"ok": timeline}],
       "GET /pulls/5/reviews?per_page=100&page=1": [{"ok": reviewed}],
       f"GET /commits/{SHA}/check-runs?filter=latest&per_page=100&page=1": [{"ok": page("check_runs", green)}]}
record("observe", [APP, 5, False], obs)
record("observe", [APP, 5, 1], obs)
o = dict(obs)
o["GET /pulls/5"] = [{"ok": opened}, {"ok": dict(opened, updated_at="u2")}]
record("observe", [APP, 5, False], o)
o = dict(obs)
o["GET /pulls/5"] = [{"ok": dict(opened, user=None)}]
record("observe", [APP, 5, False], o)
o = dict(obs)
o["GET /issues/5/timeline?per_page=100&page=1"] = [{"ok": [dict(id=i) for i in range(100)]}]
o["GET /issues/5/timeline?per_page=100&page=2"] = [{"ok": [dict(id=i) for i in range(100)]}]
record("observe", [APP, 5, False], o)
# Report labels and acknowledgments.
for values in [[], ["bug"], ["Bug", "ops"], ["bug", "BUG"], ["-x"], [" bug"], ["a" * 51], ["x"] * 21, "bug",
               [5], ["ß", "ss"], ["Zed", "alpha", "Beta"]]:
    record("labels", [APP, values])
    record("labels", [dict(APP, label="Ops"), values])
for reply, prior in [({"id": 5, "number": 6}, {"action": "create"}), ({"id": 5}, {"action": "create"}),
                     ({"id": 5}, {"action": "append", "issue": 1, "number": 2}), (None, {"action": "create"}),
                     ({"id": True, "number": 6}, {"action": "create"}), ({"id": 0}, {"action": "append"}),
                     ([1], {"action": "create"}), ({"id": 5}, {})]:
    record("acknowledgment", [reply, prior])
listing = [dict(id=1, number=1, state="open", title="A", body=None, repository_url="https://api.github.com/repos/octo/widgets"),
           dict(id=2, number=2, state="closed", title="B", body="b", repository_url="https://api.github.com/repos/octo/widgets",
                pull_request={})]
for state, rows in [("all", listing), ("open", listing), ("open", listing[:1]), ("all", [listing[0], listing[0]]),
                    ("all", [dict(listing[0], body=5)]), ("all", [dict(listing[0], id=True)])]:
    record("issues", [APP, state], {f"GET /issues?state={state}&sort=created&direction=asc&per_page=100&page=1": [{"ok": rows}]})
# Push attempts.
workflow = b"name: ci\non: push\n"
content = base64.b64encode(workflow).decode()
content = content[:8] + "\n" + content[8:]
blob = hashlib.sha1(b"blob %d\0" % len(workflow) + workflow).hexdigest()
query = dict(id="gh", workflow=11, run=22, attempt=1, head=SHA, path=".github/workflows/ci.yml",
             caller_sha256=hashlib.sha256(workflow).hexdigest(),
             groups={"build": {"name": "build", "children": True}, "lint": {"name": "lint"}, "docs": {"name": "docs"}})
api = "https://api.github.com/repos/octo/widgets"
repo = dict(id=42, full_name="octo/widgets")
header = dict(repository=repo, head_repository=repo, workflow_id=11, run_attempt=1, id=22, head_branch="main",
              event="push", head_sha=SHA, head_commit=dict(id=SHA, message="Fix [Skip CI] now"), path=query["path"],
              check_suite_id=5, url=api + "/actions/runs/22", workflow_url=api + "/actions/workflows/11",
              jobs_url=api + "/actions/runs/22/attempts/1/jobs", status="completed", conclusion="success",
              referenced_workflows=[dict(path="x.yml", sha=BASE)])


def job_row(i, name, status="completed", conclusion="success", **k):
    return dict(dict(id=i, run_id=22, run_attempt=1, head_sha=SHA, head_branch="main", url=f"{api}/actions/jobs/{i}",
                     run_url=api + "/actions/runs/22", check_run_url=f"{api}/check-runs/{i}", name=name,
                     status=status, conclusion=conclusion, created_at="2026-01-01T00:00:0%dZ" % (i % 10),
                     completed_at=None), **k)


def attempt_replies(head=header, jobs=None, obj=None, latest=None):
    jobs = jobs if jobs is not None else [job_row(1, "build / unit"), job_row(2, "build / e2e", conclusion="failure"),
                                          job_row(3, "lint"), job_row(4, "other")]
    r = {"GET /actions/runs/22/attempts/1": [{"ok": head}],
         f"GET /contents/.github/workflows/ci.yml?ref={SHA}": [{"ok": obj or dict(
             type="file", path=query["path"], encoding="base64", content=content, size=len(workflow), sha=blob)}],
         "GET /actions/runs/22/attempts/1/jobs?per_page=100&page=1": [{"ok": page("jobs", jobs)}]}
    if latest is not None:
        r["GET /actions/runs/22/jobs?filter=latest&per_page=100&page=1"] = [{"ok": page("jobs", latest)}]
    return r


record("attempt", [APP, query], attempt_replies())
record("attempt", [APP, dict(query, groups={"b": {"name": "build", "children": True}, "u": {"name": "build / unit"}})],
       attempt_replies())
record("attempt", [APP, dict(query, groups={"l": {"name": "lint"}})],
       attempt_replies(jobs=[job_row(3, "lint"), job_row(5, "lint")]))
record("attempt", [APP, query], attempt_replies(jobs=[], head=dict(header, conclusion="cancelled")))
record("attempt", [APP, query], attempt_replies(jobs=[]))
record("attempt", [APP, query], attempt_replies(head=dict(header, status="in_progress")))
record("attempt", [APP, query], attempt_replies(head=dict(header, event="pull_request")))
record("attempt", [APP, query], attempt_replies(head=dict(header, referenced_workflows=[dict(path="", sha=BASE)])))
record("attempt", [APP, query], attempt_replies(head=dict(header, referenced_workflows=None)))
record("attempt", [APP, query], attempt_replies(head=dict(header, repository=dict(id=41, full_name="octo/widgets"))))
record("attempt", [APP, query], attempt_replies(head=dict(header, head_commit=dict(id=SHA))))
record("attempt", [APP, query], attempt_replies(obj=dict(type="file", path=query["path"], encoding="base64",
                                                         content="!!!", size=3, sha=blob)))
record("attempt", [APP, query], attempt_replies(obj=dict(type="file", path=query["path"], encoding="base64",
                                                         content=content, size=len(workflow), sha="0" * 40)))
record("attempt", [APP, query], attempt_replies(jobs=[job_row(1, "build", url="x")]))
record("attempt", [APP, query], attempt_replies(jobs=[job_row(1, " ")]))
stale = job_row(1, "build", status="queued", conclusion=None, created_at="2026-01-01T00:00:00Z")
fresh = job_row(2, "build", created_at="2026-01-01T00:00:01Z")
record("attempt", [APP, query], attempt_replies(jobs=[stale, fresh, job_row(3, "lint")], latest=[fresh, job_row(3, "lint")]))
record("attempt", [APP, query], attempt_replies(jobs=[stale, fresh, job_row(3, "lint")], latest=[fresh]))
record("attempt", [APP, query], attempt_replies(jobs=[dict(stale, created_at="2026-1-1T0:0:0z"), fresh], latest=[fresh]))
record("attempt", [APP, query], attempt_replies(jobs=[dict(stale, created_at="bad"), fresh], latest=[fresh]))
record("attempt", [APP, query], attempt_replies(jobs=[stale, dict(fresh, conclusion="failure")], latest=[fresh]))
record("attempt", [APP, query], attempt_replies(head=dict(header, conclusion="failure"), jobs=[stale, fresh]))
r = attempt_replies()
r["GET /actions/runs/22/attempts/1"] = [{"ok": header}, {"ok": dict(header, check_suite_id=6)}]
record("attempt", [APP, query], r)
r = attempt_replies()
r["GET /actions/runs/22/attempts/1"] = [{"error": "github_unavailable"}]
record("attempt", [APP, query], r)

# Confirmation and readback over a disposable store (gen.Ctx), as publisher_recovery uses them.
sys.path.insert(0, str(HERE))
import gen  # noqa: E402
import work  # noqa: E402

work.finish = gen.pending("work.finish")


def stored(kind, fn, args, rows, replies):
    REPLIES.clear()
    CALLS.clear()
    for k, v in replies.items():
        REPLIES[k] = copy.deepcopy(v)
    c = gen.Ctx(rows)
    try:
        expect = outcome(lambda: fn(c, *copy.deepcopy(args)))
    finally:
        c.close()
    CASES.append({"kind": kind, "args": args, "rows": [list(r) for r in rows], "replies": replies,
                  "expect": expect, "calls": copy.deepcopy(CALLS)})


key = "k" * 64
prior = dict(id=key, rev=1, number=6, item=600, state="uncertain", acknowledged=31)
body = "Hi\n\nmw-comment-" + key
mine = dict(id=31, body=body, issue_url="https://api.github.com/repos/octo/widgets/issues/6",
            performed_via_github_app=dict(id=7), user=dict(type="Bot"))
for p_, rows_ in [(prior, [mine]), ({k: v for k, v in prior.items() if k != "acknowledged"}, [dict(mine, id=32)]),
                  (prior, [dict(mine, id=32)]), (prior, [mine, dict(mine, id=33)]), (prior, []),
                  (prior, [dict(mine, user=dict(type="User"))]), (prior, [dict(mine, performed_via_github_app=dict(id=8))]),
                  (prior, [dict(mine, performed_via_github_app=None)]), (prior, [dict(mine, issue_url="x")]),
                  (prior, [dict(mine, body="Hi")]), (dict(prior, item=601), [mine])]:
    stored("confirm_comment", github_actions.confirm_comment, [APP, p_, {"body": body}],
           [("github_effect", key, {k: v for k, v in p_.items() if k != "id"})],
           {"GET /issues/6": [{"ok": dict(item, comments=len(rows_))}],
            "GET /issues/6/comments?per_page=100&page=1": [{"ok": rows_}]})
edit_effect = dict(id=key, rev=1, number=6, item=600, operation="github.issue", state="uncertain")
for changes, reply in [({"state": "open"}, item), ({"state": "closed"}, item), ({"title": "Bug", "body": "Body"}, item),
                       ({"state": "open"}, dict(item, id=601))]:
    stored("reconcile", github_actions.reconcile, [APP, edit_effect, changes],
           [("github_effect", key, {k: v for k, v in edit_effect.items() if k != "id"})],
           {"GET /issues/6": [{"ok": reply}]})
merge_effect = dict(id=key, rev=1, number=5, item=500, operation="github.merge", state="uncertain", head=SHA)
merged = pr(merged=True, state="closed", merge_commit_sha="c" * 40)
handoff = dict(attempt="att-1", candidate="cand-1", ticket="T-1", acceptance="x")
ticket = dict(state="integrating", attempt="att-1", candidate="cand-1")
for effect, reply, rows in [
    (merge_effect, merged, []), (merge_effect, dict(merged, merged=False), []),
    (merge_effect, dict(merged, merge_commit_sha="short"), []),
    (merge_effect, dict(merged, base=dict(sha=BASE, ref="dev", repo=dict(id=42))), []),
    (dict(merge_effect, handoff=handoff), merged, [("ticket", "T-1", dict(ticket, candidate="cand-2"))]),
    (dict(merge_effect, handoff=handoff), merged, [("ticket", "T-1", dict(ticket, state="observing"))]),
    (dict(merge_effect, handoff=handoff), merged, [("ticket", "T-1", ticket), ("attempt", "att-1", {"ticket": "T-1"})]),
    (dict(merge_effect, handoff=handoff), merged, []),
]:
    stored("reconcile", github_actions.reconcile, [APP, effect, None],
           rows + [("github_effect", key, {k: v for k, v in effect.items() if k != "id"})],
           {"GET /pulls/5": [{"ok": reply}]})

(HERE / "github_actions.json").write_text(json.dumps(CASES, indent=1, sort_keys=True) + "\n")
print(len(CASES), "cases")
