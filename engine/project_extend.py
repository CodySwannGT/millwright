"""Add one repository to a project that is already here. Everything the project knows, did and allowed stays.

The owner sees first what will happen and approves exactly that source. What a repository of its own would need is then
in place: its mirror, its place in the index and its name in the record. Work under way stops once and goes on by itself.
"""
from pathlib import Path
import shutil
import tempfile

from core import Error, digest, now, require, safe
import scopes
from operations import PROJECT_EXTEND as OPS

FIELDS = {"project", "expected", "name", "path", "source", "policy", "approve"}
# Versions that cannot do this find it among the gaps of the project. They start nothing in a project with a gap, and that
# is right: its last release would not fit what they expect, and one such ticket could keep them from all other work.
NEWER = "needs_a_newer_version"  # The scripts that enroll and report know this word too.
LANDING = ("integrating", "staging")
MOST = 64  # As many as one enrollment takes.
SHOWN = 40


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
    # The policy that counts from then on. A new repository can need something in it, such as the name of a hook it has.
    then = knowledge.ruled(c, p, a["policy"]) if "policy" in a else p
    answer = dict(applied=False, project=p["id"], revision=p["rev"], repository=name, branch=p["branch"],
                  repositories=sorted(p["repos"]), **effects(c, then, name))
    if path is None:
        return answer
    try:
        seen = knowledge.inspect(path, p["branch"])
    except Error as e:
        raise Error(e.code, f"There has to be a Git repository with the branch {p['branch']}, like in the rest of the project.") from e
    require(source is None or isinstance(source, dict) and source.get("commit") == seen["head"], "source_changed")
    if stops := stumbles(c, p, then, name, seen):
        require("approve" not in a, "would_stop_every_ticket", "; ".join(row["what"] for row in stops)[:600])
        return dict(answer, head=seen["head"], stops=stops[:SHOWN], count=len(stops), effect="It cannot be added like this. Every ticket of the project works "
                    "with all its repositories, and each one would fail because of what `stops` lists. Change that in the "
                    "repository, or send the policy that allows it along.")
    approval = digest([c.instance, "project.extend", p["id"], p["rev"], name, path, seen["head"], source,
                       *([then["policy"]] if "policy" in a else [])])
    if "approve" not in a:
        return dict(answer, head=seen["head"], approve=approval)
    require(a["approve"] == approval, "approval_changed", "Read the preview again and approve that.")
    unpack(c, p)
    saved, index = join(c, p, then, name, seen, source)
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


def stumbles(c, p, then, name, seen):
    """What in this repository every ticket would fail on, asked of the checks that judge a ticket later. They look at all
    repositories together, and this one cannot leave the project again. Commands of the policy are not run here."""
    import delivery
    import delivery_checks
    import delivery_inputs
    import quality

    def conflicts(project, pins):
        # Hooks of the source folder are in its inventory. Its mirror, which does not exist yet, has none.
        there = {k: p["mirrors"].get(k, str(c.home / "repos" / p["id"] / "none")) for k in project["mirrors"]}
        spec = delivery.plan(dict(project, mirrors=there))
        return delivery.inventory_controls(project, dict(spec, pins=pins, version_clients=[]))["conflicts"]

    heads = delivery.heads(p)
    pins = dict(heads, **{name: seen["head"]})
    q = dict(then, mirrors=dict(p["mirrors"], **{name: seen["path"]}), inventory=dict(p["inventory"], **{name: seen}))
    try:
        new = {row[1] for row in delivery_inputs.entries(q, pins, delivery.git) if row[1].partition("/")[0] == name}
        files = delivery_inputs.source(q, pins, delivery.git, include=new)
    except Error as e:
        return [dict(why=e.code, what=e.message)]
    before = conflicts(p, heads)
    found = [dict(why="control_conflict", what=text) for text in conflicts(q, pins) if text not in before]
    # Mistakes it comes with are old ones for every later ticket.
    here = delivery_checks.scan(files, q["policy"])["findings"]
    found += [dict(why=f["rule"], what=f"{f['path']}:{f['line']} {f['observed']}")
              for f in delivery_checks.stops(files, here, files, here, q["policy"])]
    if quality.plan(q)["packs"]:
        # What the quality rules find today stays allowed, as at the first look at a project, except for the protected ones.
        found += [dict(why=f["rule"], what=f"{f['path']}:{f['line']} {f['message']}")
                  for f in quality.scan(c, q, files, pins, pins, edit=True, intake=True)["blocking"]]
    return found


def free(c, p):
    """A release that is on its way describes the project as it was. Changing that now would leave it to a person."""
    d = c.get("deployment", p["id"], {})
    require(not d.get("pending") and not (d.get("active") and c.need("release", d["active"]).get("restoring")),
            "pending_release", "A release is on its way. Ask again when it is through.")
    landing = sorted(t["id"] for t in c.all("ticket") if t["project"] == p["id"] and t["state"] in LANDING)
    require(not landing, "landing_in_progress", ", ".join(landing[:20]) + ". Ask again when this is through.")


def effects(c, p, name):
    active = [x for x in c.all("attempt") if x["state"] == "active" and c.need("ticket", x["ticket"])["project"] == p["id"]]
    by_hand = sorted(x["ticket"] for x in active if x["worker"] == "local" and not x.get("automatic"))
    away = sorted(x["ticket"] for x in active if x["worker"] != "local")
    going = sorted({x["ticket"] for x in active} - {*by_hand, *away})
    asked = sorted(t["id"] for t in c.all("ticket") if t["project"] == p["id"] and t.get("release_request")
                   and t["state"] not in ("completed", "cancelled", "rejected", "superseded"))
    small = sum(w["project"] == p["id"] and bool(w.get("storage")) and not w.get("removed") for w in c.all("workspace"))
    limited = p["policy"].get("allowed_scope")
    limited = bool(limited) and not scopes.overlaps([name + "/**"], limited)
    answers = sum(r["project"] == p["id"] for r in c.all("guardrail_answer"))
    return dict(
        tickets=going, elsewhere=away, by_hand=by_hand, releases=asked, answers=answers, open=not limited,
        effect="The project gets this repository. What it knows, its tickets and its releases stay. "
               + ("Work on " + ", ".join(going[:20]) + " stops once and goes on by itself. " if going else "")
               + ("A remote worker has " + ", ".join(away[:20]) + ". What it did since it last saved is lost, and it goes on from "
                  "there. " if away else "")
               + ("Somebody works on " + ", ".join(by_hand[:20]) + " by hand and has to start it again. " if by_hand else "")
               + ("The release asked for in " + ", ".join(asked[:20]) + " has to be asked for again. " if asked else "")
               + (f"{small} compacted folders of finished work are unpacked first. " if small else "")
               + "What a ticket may change stays as it is. New tickets "
               + ("keep to the folders that the project allows now, so they cannot change this repository yet. " if limited else
                  "can change this repository too, under the limits that hold now. ")
               + ("Every readiness answer needs another look. " if answers else "")
               + "Nothing is published from it, and no issue list is read, before you connect them.")


def unpack(c, p):
    """An older version has no backup of the whole factory while a compacted folder lacks a repository of its project."""
    import workspace_storage

    for w in c.all("workspace"):
        if w["project"] == p["id"] and w.get("storage") and not w.get("removed"):
            asked = dict(attempt=w["id"], mode="expanded")
            try:
                workspace_storage.change(c, dict(asked, approve=workspace_storage.change(c, asked)["plan"]))
            except Error as e:
                raise Error(e.code, f"The compacted folder of {w['ticket']} ({w['id']}) cannot be unpacked. That comes first, so that "
                            "an older version can still back up the factory. " + e.message) from e
    # That lets others write in between.
    require(c.need("project", p["id"]) == p, "stale_revision")
    free(c, p)


def mirror(c, p, name, path, head=None):
    """Copy a repository into the factory. The copy is in its place only when it is whole."""
    import knowledge

    root = c.home / "repos" / p["id"]
    root.mkdir(exist_ok=True)
    for left in root.parent.glob(".join-*"):
        shutil.rmtree(left)  # Only one process at a time gets here, so this one was killed.
    dest = root / (name + ".git")
    require(not root.is_symlink() and not dest.is_symlink(), "existing_mirror")
    with tempfile.TemporaryDirectory(prefix=".join-", dir=root.parent) as stage:
        fresh = Path(stage) / dest.name
        knowledge.git(stage, "clone", "--no-local", "--bare", "--", path, str(fresh))
        ref = "refs/heads/" + p["branch"]
        require(knowledge.git(fresh, "rev-parse", "--verify", ref + "^{commit}") == head or head is None, "approval_changed")
        if dest.exists():
            # Left by this same request when it was cut off or failed. Nothing has used it, because the project never knew it.
            require(knowledge.git(dest, "config", "--local", "--get-all", "remote.origin.url") == path
                    and not (dest / "worktrees").exists(), "existing_mirror")
            dest.rename(Path(stage) / "left")
        fresh.rename(dest)
    return str(dest)


def join(c, p, then, name, seen, source):
    import intent
    import knowledge

    dest = mirror(c, p, name, seen["path"], seen["head"])
    record = dict(
        then, repos=dict(p["repos"], **{name: seen["path"]}), mirrors=dict(p["mirrors"], **{name: dest}),
        inventory=dict(p["inventory"], **{name: seen}), gaps=dict(p["gaps"], **{name: NEWER}),
        joined=dict(p.get("joined", {}), **{name: dict(head=seen["head"], at=now())}))
    if source is not None:
        record["dependencies"] = dict(p["dependencies"], sources=dict(p["dependencies"]["sources"], **{name: source}))
        if "relationships" in p["dependencies"]:
            record["dependencies"]["relationships"] = relationships(record)
    saved = c.put("project", p["id"], record, p["rev"])
    if then is not p:
        knowledge.index_links(c, saved)
    intent.reconcile(c, saved, {*p["policy"].get("intent", {}), *saved["policy"].get("intent", {})})
    index = knowledge.index(c, saved)
    # Its page is no part of the store, so it comes last.
    knowledge.curate(c, "project", saved)
    return saved, index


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
