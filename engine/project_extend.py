"""Add one repository to a project that is already here. Everything the project knows, did and allowed stays.

The owner sees first what will happen and approves exactly that source. What a repository of its own would need is then
in place: its mirror, its place in the index and its name in the record. Work under way stops once and goes on by itself.
"""
from pathlib import Path
import tempfile

from core import Error, digest, now, require, safe
from operations import PROJECT_EXTEND as OPS

FIELDS = {"project", "expected", "name", "path", "source", "approve"}
# Versions that cannot do this find it among the gaps of the project. They start nothing in a project with a gap, and that
# is right: its last release would not fit what they expect, and one such ticket could keep them from all other work.
NEWER = "needs_a_newer_version"  # The scripts that enroll and report know this word too.
LANDING = ("integrating", "staging")
MOST = 64  # As many as one enrollment takes.


def unread(p):
    """Repositories of the project that could not be read, and why."""
    return {name: why for name, why in (p.get("gaps") or {}).items() if why != NEWER}


def add(c, a):
    import knowledge

    require(c.role == c.actor == "owner", "denied")
    unknown, lacks = sorted(set(a) - FIELDS), sorted({"project", "expected", "name"} - set(a))
    require(not unknown, "unexpected_arguments", ", ".join(unknown))
    require(not lacks, "missing_arguments", ", ".join(lacks))
    require("approve" not in a or "path" in a, "missing_arguments", "path")
    p, name = c.need("project", safe(a["project"])), safe(a["name"])
    path = str(Path(a["path"]).resolve()) if "path" in a else None
    sources = (p.get("dependencies") or {}).get("sources")
    source = a.get("source")
    require(name not in unread(p), "source_unavailable", "The project knows this repository but could not read it. "
            "Use project.refresh once it is there.")
    if name in p["repos"]:
        # The answer to the first request may have been lost.
        require(path is None or str(Path(p["repos"][name]).resolve()) == path and (sources or {}).get(name) == source,
                "repository_name_taken", "This project has another repository with this name.")
        return dict(applied=True, already=True, project=p["id"], revision=p["rev"], repository=name,
                    repositories=sorted(p["repos"]), head=p["inventory"].get(name, {}).get("head"))
    require(p["rev"] == a["expected"], "stale_revision")
    fits(p, name, path, source, sources)
    free(c, p)
    answer = dict(applied=False, project=p["id"], revision=p["rev"], repository=name, branch=p["branch"],
                  repositories=sorted(p["repos"]), **effects(c, p))
    if path is None:
        return answer
    try:
        seen = knowledge.inspect(path, p["branch"])
    except Error as e:
        raise Error(e.code, f"There has to be a Git repository with the branch {p['branch']}, like in the rest of the project.") from e
    bearable(p, name, seen)
    require(source is None or isinstance(source, dict) and source.get("commit") == seen["head"], "source_changed")
    approval = digest([c.instance, "project.extend", p["id"], p["rev"], name, path, seen["head"], source])
    if "approve" not in a:
        return dict(answer, head=seen["head"], approve=approval)
    require(a["approve"] == approval, "approval_changed", "Read the preview again and approve that.")
    saved, index = join(c, p, name, seen, source)
    return dict(applied=True, project=p["id"], revision=saved["rev"], repository=name, head=seen["head"],
                repositories=sorted(saved["repos"]), index=index["rows"], tickets=answer["tickets"], by_hand=answer["by_hand"])


def fits(p, name, path, source, sources):
    """What a project cannot take in, whatever it is doing at the moment."""
    require(not p["managed"], "example_project", "The example project only has its own source.")
    require("delivery_lane" not in p and "lane_review" not in p, "lane_project",
            "The branch rules of this project are approved for its present repositories. It cannot take in another one yet.")
    require(name.casefold() not in {n.casefold() for n in p["repos"]}, "repository_name_taken",
            "Two names that differ only in capital letters share one folder on some machines.")
    require(len(p["repos"]) < MOST, "too_many_repositories")
    require(path is None or bool(sources) == (source is not None), "source_required" if sources else "unexpected_source",
            "Use millwright enroll --add for a project that was enrolled." if sources else
            "This project does not record where its repositories come from.")
    there = {str(Path(x).resolve()) for x in p["repos"].values()}
    there |= {s[k] for s in (sources or {}).values() for k in ("url", "path") if k in s}
    require(not there & {path, *((source or {}).get(k) for k in ("url", "path"))} - {None}, "repository_already_here",
            "This project has this repository under another name.")


def bearable(p, name, seen):
    """Every ticket works with all repositories together. One that is too much would stop them all, and it cannot leave again."""
    import delivery
    import delivery_inputs

    for _ in delivery_inputs.entries(dict(p, mirrors=dict(p["mirrors"], **{name: seen["path"]})),
                                     dict(delivery.heads(p), **{name: seen["head"]}), delivery.git):
        pass


def free(c, p):
    """A release that is on its way describes the project as it was. Changing that now would leave it to a person."""
    d = c.get("deployment", p["id"], {})
    require(not d.get("pending") and not (d.get("active") and c.need("release", d["active"]).get("restoring")),
            "pending_release", "A release is on its way. Ask again when it is through.")
    landing = sorted(t["id"] for t in c.all("ticket") if t["project"] == p["id"] and t["state"] in LANDING)
    require(not landing, "landing_in_progress", ", ".join(landing[:20]) + ". Ask again when this is through.")


def effects(c, p):
    active = [x for x in c.all("attempt") if x["state"] == "active" and c.need("ticket", x["ticket"])["project"] == p["id"]]
    by_hand = sorted(x["ticket"] for x in active if x["worker"] == "local" and not x.get("automatic"))
    going = sorted({x["ticket"] for x in active} - set(by_hand))
    limited = p["policy"].get("allowed_scope")
    answers = sum(r["project"] == p["id"] for r in c.all("guardrail_answer"))
    return dict(
        tickets=going, by_hand=by_hand, answers=answers,
        effect="The project gets this repository. What it knows, its tickets and its releases stay. "
               + ("Work on " + ", ".join(going[:20]) + " stops once and goes on by itself. " if going else "")
               + ("Somebody works on " + ", ".join(by_hand[:20]) + " by hand and has to start it again. " if by_hand else "")
               + "What a ticket may change stays as it is. New tickets "
               + ("keep to the folders that the project allows now, so they cannot change this repository yet. " if limited else
                  "can change this repository too, under the limits that hold now. ")
               + ("Every readiness answer needs another look. " if answers else "")
               + "Nothing is published from it, and no issue list is read, before you connect them.")


def join(c, p, name, seen, source):
    import intent
    import knowledge

    root = c.home / "repos" / p["id"]
    root.mkdir(exist_ok=True)
    dest = root / (name + ".git")
    require(not root.is_symlink() and not dest.is_symlink(), "existing_mirror")
    with tempfile.TemporaryDirectory(prefix=".join-", dir=root.parent) as stage:
        fresh = Path(stage) / dest.name
        knowledge.git(stage, "clone", "--no-local", "--bare", "--", seen["path"], str(fresh))
        ref = "refs/heads/" + p["branch"]
        require(knowledge.git(fresh, "rev-parse", "--verify", ref + "^{commit}") == seen["head"], "approval_changed")
        if dest.exists():
            # Left by this same request when it was cut off. Nothing has used it, because the project never knew it.
            require(knowledge.git(dest, "config", "--local", "--get-all", "remote.origin.url") == seen["path"]
                    and not (dest / "worktrees").exists(), "existing_mirror")
            dest.rename(Path(stage) / "left")
        fresh.rename(dest)
    record = dict(
        p, repos=dict(p["repos"], **{name: seen["path"]}), mirrors=dict(p["mirrors"], **{name: str(dest)}),
        inventory=dict(p["inventory"], **{name: seen}), gaps=dict(p["gaps"], **{name: NEWER}),
        joined=dict(p.get("joined", {}), **{name: dict(head=seen["head"], at=now())}))
    if source is not None:
        record["dependencies"] = dict(p["dependencies"], sources=dict(p["dependencies"]["sources"], **{name: source}))
        if "relationships" in p["dependencies"]:
            record["dependencies"]["relationships"] = relationships(record)
    saved = c.put("project", p["id"], record, p["rev"])
    knowledge.curate(c, "project", saved)
    intent.reconcile(c, saved)
    return saved, knowledge.index(c, saved)


def relationships(p):
    """Which repository uses a package of which other one. A new one can be the missing half of several."""
    import enroll_inventory
    import quality_git

    manifests = {}
    for name, mirror in p["mirrors"].items():
        _, manifests[name], _ = quality_git.snapshot(mirror, "refs/heads/" + p["branch"], filenames=enroll_inventory.FILES,
                                                     preserved=p.get("preserved_assets", {}).get(name))
    return enroll_inventory.relationships(manifests)


def handle(c, op, a):
    return add(c, a)
