"""Rebuild only missing controller checkouts from the saved files and their Git link."""

from pathlib import Path
import os
import tempfile

import agents
import delivery
import delivery_inputs
from core import Error, digest, require, safe


def link(c, project, w, repo, pin):
    """Find the existing registration behind the original .git digest. Never create a branch."""
    mirror = Path(project["mirrors"][repo])
    require(mirror.resolve() == mirror and mirror.is_relative_to(c.home / "repos"), "workspace_changed")
    group = mirror / "worktrees"
    require(group.is_dir() and not group.is_symlink(), "workspace_changed")
    for entry in group.iterdir():
        raw = f"gitdir: {entry}\n".encode()
        if digest(raw) != w["metadata"][repo]:
            continue
        expected = {
            "commondir": "../..",
            "gitdir": str(Path(w["paths"][repo]) / ".git"),
            "HEAD": "ref: refs/heads/" + w["branch"],
        }
        for name, text in expected.items():
            item = entry / name
            require(item.resolve() == item and item.is_file() and item.read_text().rstrip("\n") == text,
                    "workspace_changed")
        index = entry / "index"
        require(index.resolve() == index and index.is_file() and index.stat().st_size > 0, "workspace_changed")
        require(delivery.git(mirror, "rev-parse", "refs/heads/" + w["branch"]) == pin, "branch_changed")
        return raw
    raise Error("workspace_changed")


def inspect(c, project, w, pins, saved):
    require(set(pins) == set(w["paths"]) == set(delivery_inputs.spoken(project, pins)), "workspace_changed")
    missing = {}
    for repo, path in w["paths"].items():
        dst = c.home / "workspaces" / w["id"] / safe(repo)
        require(str(dst) == path and dst.resolve() == dst, "workspace_changed")
        raw = link(c, project, w, repo, pins[repo])
        if not os.path.lexists(dst):
            missing[repo] = raw
        else:
            # Never overwrite a partial or edited checkout, even when a sibling is missing.
            single = dict(w, paths={repo: path})
            delivery.validate(single)
            files = {n: b for n, b in saved.items() if n.startswith(repo + "/")}
            require(agents.workspace_tree(single) == files, "workspace_changed")
    return missing


def source(c, project, w, pins, key):
    if key is None:
        require(not any(x["attempt"] == w["id"] for x in c.all("checkpoint")), "checkpoint_required")
        data = delivery.source(project, pins)
        files = {name: [digest(content), bool(mode & 0o111)] for name, (mode, content) in data.items()}
        return files, lambda name, ref: data[name][1]
    cp = c.need("checkpoint", safe(key))
    require(cp["attempt"] == w["id"] and cp["ticket"] == w["ticket"] and cp["bases"] == w["bases"]
            and cp.get("candidate") == w.get("candidate") and cp["digest"] == digest(cp["files"]),
            "invalid_checkpoint")
    return cp["files"], lambda name, ref: c.read(ref)


def rebuild(c, a):
    require(c.role == c.actor == "owner" and set(a) <= {"attempt", "checkpoint", "approve"}, "denied")
    attempt, key = safe(a["attempt"]), a.get("checkpoint")
    w = c.need("workspace", attempt)
    require(not w.get("storage"), "workspace_compact")
    job = c.need("attempt", attempt)
    ticket = c.need("ticket", w["ticket"])
    require(job["state"] != "active" and not ticket.get("attempt") and not w.get("removed"), "workspace_busy")
    project = c.need("project", w["project"])
    pins = c.need("candidate", w["candidate"])["pins"] if w.get("candidate") else w["bases"]
    saved, reader = source(c, project, w, pins, key)
    missing = inspect(c, project, w, pins, saved)
    summary = dict(attempt=attempt, checkpoint=key, ticket=ticket["id"], digest=digest(saved),
                   source="checkpoint" if key else "commit", pins=pins, unsaved_changes_unknown=True,
                   missing=sorted(missing), revision=w["rev"])
    plan = digest([c.instance, summary, w["metadata"], ticket["rev"], project["rev"]])
    if "approve" not in a:
        return dict(summary, plan=plan)
    if not missing:
        prior = c.get("workspace_recovery", attempt)
        require(prior and prior["plan"] == a["approve"] and prior["checkpoint"] == key, "stale_recovery")
        return prior
    require(plan == a["approve"], "stale_recovery")

    # Keep each tree private until the entire snapshot has been checked. A retry after a
    # partial publication can preview just the remaining roots. No checkout is removed.
    with tempfile.TemporaryDirectory(dir=c.home) as tmp:
        staged = {}
        for repo, raw in missing.items():
            folder = Path(tmp) / repo
            folder.mkdir()
            (folder / ".git").write_bytes(raw)
            staged[repo] = str(folder)
        files = {n: b for n, b in saved.items() if n.partition("/")[0] in missing}
        agents.sync_files(staged, files, reader, {}, w.get("source_limit", 96 << 20))
        require(inspect(c, project, w, pins, saved) == missing, "workspace_changed")
        for repo, src in staged.items():
            dst = Path(w["paths"][repo])
            dst.parent.mkdir(exist_ok=True)
            require(dst.resolve() == dst and not os.path.lexists(dst), "workspace_changed")
            os.rename(src, dst)
        require(not inspect(c, project, w, pins, saved) and agents.workspace_tree(w) == saved, "workspace_changed")
    c.put("workspace", attempt, w, w["rev"])
    return c.put("workspace_recovery", attempt, dict(summary, plan=plan, restored=sorted(missing)))
