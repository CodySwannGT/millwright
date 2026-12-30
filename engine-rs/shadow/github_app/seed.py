"""Synthetic projects and GitHub App bindings for engine-rs/shadow/github_app/*.jsonl. No network:
gateways point at paths that do not exist, so no credential can be requested."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = "/nonexistent-mw-fixture"
source = dict(repo="octo/widgets", url="https://github.com/octo/widgets.git", branch="main", id=42)
project = dict(project="demo", branch="main", policy={}, issue_ownership="shared",
               repos={"app": base + "/repos/app.git"}, mirrors={"app": base + "/mirrors/app.git"},
               dependencies={"sources": {"app": source}})
c.put("project", "demo", project)
c.put("project", "tracked", dict(project, project="tracked", tracker="gh-elsewhere"))
c.put("project", "plain", dict(project, project="plain", dependencies={}))
c.put("project", "oddsource", dict(project, project="oddsource", dependencies={"sources": {"app": dict(
    source, url="https://github.com/octo/other.git")}}))
c.put("project", "badid", dict(project, project="badid", dependencies={"sources": {"app": dict(source, id=True)}}))
permissions = {"contents": "read", "pull_requests": "read", "checks": "read", "statuses": "read"}


def app(ident, **k):
    data = dict(id=ident, project="demo", repo="app", branch="main",
                github=dict(app_id=7, installation_id=8, repository_id=42, repository="octo/widgets",
                            permissions=permissions),
                repository="octo/widgets", repository_id=42, operation="op1", actions=["checks"],
                gateway="/nonexistent-mw-gateway/gateway.json", enabled=True, identity=None)
    c.put("github_app", ident, dict(data, **k))


app("gh-checks")
app("gh-moved", repository_id=41)
app("gh-plain", project="plain")
app("gh-gone", project="vanished")
app("gh-off", enabled=False)
app("gh-label", actions=["checks", "sync"], label="Ops", issue_ownership="shared")
c.put("github_status", "gh-checks", dict(available=True, repository="octo/widgets", repository_id=42,
                                         binding_revision=1, actions=["checks"]))
c.put("route", "gh-taken", dict(project="demo", github_app="someone-else", enabled=True))
c.unlock()
c.close()
