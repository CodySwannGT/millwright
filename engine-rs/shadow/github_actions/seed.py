"""Synthetic GitHub App bindings, confirmed effects, tickets and writer records for
engine-rs/shadow/github_actions/*.jsonl. No network: gateways point at paths that do not exist and
every request either stops before GitHub or replays a confirmed effect."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest, safe  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = "/nonexistent-mw-fixture"
source = dict(repo="octo/widgets", url="https://github.com/octo/widgets.git", branch="main", id=42)
project = dict(project="demo", branch="main", policy={}, issue_ownership="shared",
               repos={"app": base + "/repos/app.git"}, mirrors={"app": base + "/mirrors/app.git"},
               dependencies={"sources": {"app": source}})
c.put("project", "demo", project)
read = {"contents": "read", "pull_requests": "read", "checks": "read", "statuses": "read"}
everything = ["reports", "issues", "checks", "attempts", "merge"]


def app(ident, **k):
    data = dict(id=ident, project="demo", repo="app", branch="main",
                github=dict(app_id=7, installation_id=8, repository_id=42, repository="octo/widgets",
                            permissions=read),
                repository="octo/widgets", repository_id=42, operation="op1", actions=everything,
                gateway="/nonexistent-mw-gateway/gateway.json", enabled=True, identity=None)
    return c.put("github_app", ident, dict(data, **k))


gh = app("gh-all")
app("gh-moved", repository_id=41)
app("gh-off", enabled=False)
app("gh-checks", actions=["checks"])
app("gh-sync", actions=everything + ["sync"])
app("gh-unrouted", actions=everything + ["sync"])
app("gh-nosync", actions=everything + ["sync"])
app("gh-other", repository_id=43, actions=everything + ["sync"])
c.put("route", "gh-sync", dict(project="demo", github_app="gh-sync", enabled=True, actions=["sync"]))
c.put("route", "gh-nosync", dict(project="demo", github_app="gh-nosync", enabled=True, actions=["read"]))
c.put("route", "gh-other", dict(project="demo", github_app="gh-other", enabled=True, actions=["sync"]))
c.put("report_writer", "42", dict(owner="0" * 64, tip="0" * 64))


def scope(op, number, **k):
    return dict(dict(instance=c.instance, app="gh-all", revision=gh["rev"], repository="octo/widgets",
                     repository_id=42, operation=op, number=number), **k)


# A confirmed comment: replays return it, other text conflicts.
key = digest(["github.comment", 42, safe("note-1")])
s = scope("github.comment", 5)
payload = {"body": "Looks good.\n\nmw-comment-" + key}
c.put("github_effect", key, dict(s, item=900, intent=digest([s, payload]), approval="b" * 64,
                                 state="confirmed", receipt={"comment": 77}))
# A confirmed issue edit and a confirmed merge with a handoff.
s = scope("github.issue", 6)
changes = {"state": "closed"}
c.put("github_effect", "c" * 64, dict(s, item=901, intent=digest([s, changes, "merge"]), head=None,
                                       state="confirmed", receipt={"revision": "r", "issue_state": "closed"}))
s = scope("github.merge", 7)
merged = "e" * 40
handoff = dict(attempt="att-7", candidate="cand-7", acceptance="acc", ticket="T-7")
c.put("github_effect", "d" * 64, dict(s, item=902, intent=digest([s, None, "merge"]), head="f" * 40,
                                       handoff=handoff, submitted=1766000000, state="confirmed",
                                       receipt={"commit": merged}))
s = scope("github.merge", 8)
c.put("github_effect", "1" * 64, dict(s, item=903, intent=digest([s, None, "merge"]), head="f" * 40,
                                       state="confirmed", receipt={"commit": merged}))
c.put("github_effect", "2" * 64, dict(scope("github.merge", 7), operation="github.merge", state="confirmed",
                                       handoff=handoff, receipt={"commit": merged}, app="gh-other"))
done = {"merge": "d" * 64, "commit": merged, "service": "web", "proof": "9" * 64}
c.put("ticket", "T-7", dict(project="demo", state="completed", external_delivery=done,
                            external_merge="d" * 64, attempt=None, candidate="cand-7"))
c.unlock()
c.close()
