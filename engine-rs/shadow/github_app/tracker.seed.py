"""Hosted GitHub App bindings for engine-rs/shadow/github_app/tracker.jsonl: disabling one rebinds
its project's tracker only after the curated project page in the knowledge repository matches the
record. Synthetic data only; gateways point at paths that do not exist."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import knowledge  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = dict(branch="main", policy={}, repos={}, mirrors={}, dependencies={})
curated = {}
for name in ("hosted", "edited", "dirty", "nopage", "owned", "linked"):
    p = c.put("project", name, dict(base, project=name))
    if name != "nopage":
        curated[name] = knowledge.curate(c, "project", p)
root = c.home / "intelligence"
(root / "edited" / "project" / "edited.md").write_text("changed by hand\n")
knowledge.git(root, "commit", "-qam", "edited")
(root / "dirty" / "project" / "dirty.md").write_text(
    (root / "dirty" / "project" / "dirty.md").read_text() + "\n")
page = root / "linked" / "project" / "linked.md"
page.rename(root / "linked" / "project" / "real.md")
page.symlink_to(root / "linked" / "project" / "real.md")
p = c.need("project", "owned")
c.put("project", "owned", dict(p, tracker="gh-elsewhere"), p["rev"])
permissions = {"contents": "read", "pull_requests": "read", "checks": "read", "statuses": "read"}
for name in ("hosted", "edited", "dirty", "nopage", "owned", "linked"):
    ident = "gh-" + name
    c.put("github_app", ident, dict(
        id=ident, project=name, repo="app", branch="main",
        github=dict(app_id=7, installation_id=8, repository_id=42, repository="octo/widgets",
                    permissions=permissions),
        repository="octo/widgets", repository_id=42, operation="op1", actions=["sync"],
        gateway="/nonexistent-mw-gateway/gateway.json", enabled=True, identity=None, hosted=True))
    c.put("route", ident, dict(project=name, github_app=ident, enabled=True, provider="github", actions=["sync"]))
c.unlock()
c.close()
