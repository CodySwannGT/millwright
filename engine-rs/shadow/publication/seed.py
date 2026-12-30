"""Synthetic projects, grants and review handoffs for engine-rs/shadow/publication/*.jsonl. No
network and no Git: mirrors point at paths that do not exist, and every request stops before
`invoke` runs a command."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = "/nonexistent-mw-fixture"
project = dict(branch="main", policy={}, mirrors={"app": base + "/mirrors/app.git"}, repos={})
c.put("project", "demo", project)
nobranch = dict(project)
del nobranch["branch"]
c.put("project", "nobranch", nobranch)
c.put("project", "badbranch", dict(project, branch=5))
c.put("grant", "g1", dict(url="https://example.test/octo/app.git", project="demo"))
c.put("grant", "g-other", dict(url="https://example.test/octo/other.git", project="demo"))
c.put("grant", "g-nourl", dict(project="demo"))
c.put("github_app", "gh1", dict(project="demo", repo="app", enabled=True))
c.put("git_effect", "e1", dict(prior="", remote="rp", ref="refs/heads/agent/t1", sha="a" * 40,
                               candidate="c1", ticket="t1", state="confirmed", proof="run1"))
c.put("effect", "pr1", dict(route="rt", action="pr", state="sent", receipt="https://example.test/pull/1"))
done = dict(candidate="c1", target=dict(remote="rp", route="rt", revision=1, route_revision=1),
            previous="", plan_sha256="b" * 64, publication="e1", pull_request="pr1")
c.put("ticket", "t1", dict(project="demo", state="done", review_handoff=done))
c.put("candidate", "c1", dict(ticket="t1", project="demo", changed=["app"], pins={"app": "a" * 40}))
c.put("ticket", "t2", dict(project="demo", state="integrating"))
c.put("candidate", "c2", dict(ticket="t2", project="demo", changed=["app"], pins={"app": "a" * 40}))
c.put("candidate", "c-orphan", dict(ticket="t-missing", project="demo", changed=["app"]))
c.put("ticket", "t3", dict(project="demo", state="done", review_handoff=dict(done, publication="e-missing")))
c.put("candidate", "c3", dict(ticket="t3", project="demo", changed=["app"], pins={"app": "a" * 40}))
c.unlock()
c.close()
