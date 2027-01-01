"""Trusted operator code, run locally or over pinned SSH. Reads only a framed stream of Git bundles."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


class Refused(Exception):
    pass


def require(ok, error):
    if not ok:
        raise Refused(error)


def git(path, *args, data=b"", raw=False):
    env = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0",
               GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                        "-c", "fetch.fsckObjects=true", "-c", "maintenance.auto=false", "-C", path, *args], env=env,
                       input=data, capture_output=True, timeout=600)
    require(not p.returncode, "target_git_failed")
    return p.stdout if raw else p.stdout.decode().strip()


def safe(path):
    require(not path.is_symlink() and (not path.exists() or
            (path.is_dir() and path.stat().st_uid == os.getuid() and not path.stat().st_mode & 0o022)),
            "unsafe_enrollment_path")
    return path


def local_store(store, branch):
    """Reject indirect repositories before reading local recovery evidence."""
    for name in ("", "objects", "refs"):
        require(safe(store / name).is_dir(), "unsafe_enrollment_path")
    for name in ("objects/info", "refs/heads", "refs/heads/" + branch, "HEAD", "config", "index", "packed-refs"):
        require(not (store / name).is_symlink(), "unsafe_enrollment_path")
    for name in ("objects/info/alternates", "objects/info/http-alternates", "commondir", "shallow"):
        require(not os.path.lexists(store / name), "unsafe_enrollment_path")


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def assets_match(repos, assets):
    expected = {k: r["preserved_assets"] for k, r in repos.items() if "preserved_assets" in r}
    actual = {k: dict(files=len(files), sha256=fingerprint(files)) for k, files in assets.items()}
    require(actual == expected, "asset_manifest_mismatch")
    return actual


def sparse_status(ref, expected):
    hidden = {}
    for row in git(ref, "ls-files", "-t", "-s", "-z").split("\0")[:-1]:
        if row.startswith("S "):
            meta, path = row.split("\t", 1)
            _, mode, oid, stage = meta.split()
            require(mode == "100644" and stage == "0" and not os.path.lexists(ref / path), "asset_exposed")
            hidden[path] = oid
    require(hidden == expected, "asset_manifest_mismatch")


def materialize(checkout, source, ref, branch, spec, files):
    checkout.mkdir(mode=0o700)
    git(checkout, "init", "-q", "--template=", "-b", branch)
    git(checkout, "fetch", "--no-tags", "--no-recurse-submodules", source, ref)
    require(git(checkout, "rev-parse", "FETCH_HEAD^{commit}") == spec["commit"], "unexpected_commit")
    if files:
        git(checkout, "update-ref", "HEAD", spec["commit"])
        git(checkout, "read-tree", spec["commit"])
        git(checkout, "update-index", "--skip-worktree", "-z", "--stdin",
            data=b"".join(p.encode() + b"\0" for p in files))
        sparse_status(checkout, files)
        git(checkout, "checkout-index", "--all")
        sparse_status(checkout, files)
    else:
        git(checkout, "checkout", "-q", "-B", branch, spec["commit"])
    if "url" in spec:
        git(checkout, "remote", "add", "origin", spec["url"])


def receive(folder, repos, branch, missing):
    source = sys.stdin.buffer
    line = source.readline(2**20)
    require(line.endswith(b"\n"), "invalid_transfer_header")
    header = json.loads(line)
    require([k for k, _ in header["bundles"]] == sorted(repos), "unexpected_source_set")
    assets = header["assets"]
    assets_match(repos, assets)
    for key, size in header["bundles"]:
        spec = repos[key]
        require(type(size) is int and 0 < size < 2**40, "invalid_bundle_size")
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            pack = Path(tmp) / "source.bundle"
            with pack.open("xb") as out:
                while size:
                    data = source.read(min(size, 1024**2))
                    require(data, "incomplete_transfer")
                    out.write(data)
                    size -= len(data)
            if key not in missing:
                continue
            ref = "refs/heads/" + spec["branch"]
            require(git(tmp, "bundle", "list-heads", pack) == spec["commit"] + " " + ref, "unexpected_bundle")
            checkout = Path(tmp) / "checkout"
            materialize(checkout, pack, ref, branch, spec, assets.get(key))
            dest = safe(folder / key)
            require(not dest.exists() or not any(dest.iterdir()), "reference_path_occupied")
            checkout.rename(dest)
    require(not source.read(1), "unexpected_transfer_data")
    return header["graph"], assets


def recover(rpc, target, request, record, restored, missing, verify):
    """Repair the original reference only. A trusted forward fetch never redefines enrollment."""
    readback = verify()
    project = record["id"]
    repos = record["dependencies"]["sources"]
    pins = {key: spec["commit"] for key, spec in repos.items()}
    plan = dict(schema=1, target=dict(target, controller=readback["controller"]), project=project,
                revision=record["rev"], restore=restored["id"], manifest_commit=readback["manifest_commit"],
                branch=record["branch"], repositories=repos,
                reference_pins=pins, mirror_pins=readback["sources"], references=readback["references"],
                preserved_assets=readback.get("preserved_assets", {}), missing=missing,
                host_sha256=request["host_sha256"],
                effect="Recreate missing original reference checkouts only. No upstream contact or mirror updates.")
    observed = dict(plan, state="references_missing" if missing else "references_verified", paused=True)
    if request["check"]:
        return observed
    digest = fingerprint(plan)
    if request["approve"] is None:
        return dict(plan=plan, observed=observed, plan_sha256=digest)
    require(request["approve"] == digest, "approval_mismatch")
    if not missing:
        return observed
    root = Path(target["home"]) / "projects" / project
    for folder in (root.parent, root):
        safe(folder).mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        for key in missing:
            materialize(Path(tmp) / key, record["mirrors"][key], pins[key], record["branch"], repos[key],
                        record.get("preserved_assets", {}).get(key))
        # Recheck controls and identity after copying the history. No reset, fetch from origin or overwrite.
        instance = rpc("status")["instance"]
        require(instance["paused"] and not instance["autonomous"] and instance["uuid"] == readback["controller"]
                and rpc("record", kind="project", id=project) == record, "changed_controller")
        require(verify() == readback and root == root.resolve(), "changed_controller")
        for key in missing:
            dest = safe(root / key)
            require(not dest.exists(), "reference_path_occupied")
            (Path(tmp) / key).rename(dest)
            require(git(dest, "rev-parse", "HEAD") == pins[key], "reference_changed")
    return dict(observed, state="references_verified", missing=[], recovered=missing)


def neighbors(rpc, project):
    """GitHub sources of the other projects in this factory. None stands for a source without one."""
    return {p["id"]: [dict(repo=s["repo"], private=s.get("private")) if "url" in s else None
                      for s in ((p.get("dependencies") or {}).get("sources") or {}).values()]
            for p in rpc("list", kind="project", workloads=True) if p["id"] != project}


def unread(record):
    """Repositories that could not be read. One that was added later is only marked for versions that cannot handle that."""
    return [name for name, why in record["gaps"].items() if why != "needs_a_newer_version"]


TOLD = ("tickets", "elsewhere", "by_hand", "releases", "answers", "open")


def extend(rpc, home, ctl, project, record, repos, apply, policy, approved):
    """Add one repository to an enrolled project. The engine says whether that fits and keeps everything else."""
    require(record, "project_not_here")
    (name, spec), = repos.items()
    sources = record["dependencies"].get("sources") or {}
    require(sources and set(sources) == set(record["repos"]), "enrolled_project_required")
    require("project.extend" in rpc("help")["operations"], "update_controller")
    about = dict(controller=ctl, project=project, branch=record["branch"],
                 issue_ownership=record.get("issue_ownership", "factory"))
    root, intel = home / "projects" / project, home / "intelligence"
    ref = safe(root / name)
    empty = not ref.exists() or not any(ref.iterdir())

    def readback():
        """The source that was approved, and the project as a whole with it. Its mirrors may have moved on since."""
        record = rpc("record", kind="project", id=project)
        mirrors = {k: str(home / "repos" / project / (k + ".git")) for k in record["repos"]}
        require(all(safe(Path(path)).is_dir() for path in mirrors.values()), "mirror_changed")
        require(record["repos"][name] == str(ref) and safe(ref / ".git").is_dir()
                and git(ref, "rev-parse", "HEAD") == spec["commit"] and not git(ref, "status", "--porcelain"), "reference_changed")
        tips = {k: git(path, "rev-parse", "refs/heads/" + record["branch"] + "^{commit}") for k, path in mirrors.items()}
        require(git(mirrors[name], "merge-base", spec["commit"], tips[name]) == spec["commit"], "mirror_changed")
        return dict(enroll_readback(rpc, ctl, project, record, intel, intel / project / "project" / (project + ".md"), tips, mirrors),
                    repositories=sorted(record["repos"]))

    if name in sources:
        where = lambda s: {k: v for k, v in s.items() if k != "commit"}
        require(where(sources[name]) == where(spec), "repository_name_taken")
        # It was added with another commit. What came after that reaches the project by reading its source again.
        require(sources[name] == spec, "reference_changed")
        # The list of required checks gets one of the factory's own.
        rules = lambda p: {k: v for k, v in p.items() if k != "required"}
        require(policy is None or rules(policy) == rules(record["policy"]), "policy_differs")
        if not empty:
            return readback()
        if apply:
            receive(root, repos, record["branch"], [name])
            return readback()
        return dict(about, state="incomplete", missing=[name], repositories=sorted(sources))
    asked = dict(project=project, expected=record["rev"], name=name, source=spec, **({} if policy is None else {"policy": policy}))
    seen = rpc("project.extend", **asked)
    if not apply:
        return dict(about, state="new", **{k: seen[k] for k in ("repositories", *TOLD, "effect")},
                    others=dict(neighbors(rpc, project), **{project: [
                        dict(repo=s["repo"], private=s.get("private")) if "url" in s else None for s in sources.values()]}))
    # Tickets start and end all the time. What somebody does by hand, and what tickets may change, was part of the decision.
    require(seen["open"] == approved["open"] and all(set(seen[k]) <= set(approved[k]) for k in ("by_hand", "releases")),
            "project_changed")
    if not empty:
        # Left by a request that was cut off. The project never knew it, and what is asked for now may be newer.
        ref.rename(Path(tempfile.mkdtemp(dir=root, prefix=".interrupted-")) / name)
    asked["path"] = str(ref)
    try:
        receive(root, repos, record["branch"], [name])
        seen = rpc("project.extend", **asked)
        if "approve" in seen:
            rpc("project.extend", approve=seen["approve"], **asked)
    finally:
        if ref.exists() and name not in rpc("record", kind="project", id=project)["repos"]:
            shutil.rmtree(ref)  # Made above. Nothing else knows it.
    if "approve" not in seen:
        return dict(about, state="refused", repositories=seen["repositories"], stops=seen["stops"], count=seen["count"],
                    effect=seen["effect"])
    return readback()


def enroll(target, mode, project, repos, issue_ownership=None, recovery=None, policy=None, approved=None):
    home = Path(target["home"])
    require(home.is_absolute() and home == home.resolve(), "unsafe_factory_home")
    os.environ["MW_HOME"] = str(home)
    ctl = target.get("controller")
    adding = mode in ("extend", "inspect-extend")
    apply = mode in ("apply", "extend")
    repairing = mode == "recover"

    def rpc(op, *, request=None, **args):
        query = dict(schema=1, op=op, args=args)
        if request:
            query["request"] = request
        if ctl:
            query["target"] = ctl
        r = subprocess.run([target["cli"], "rpc"], input=json.dumps(query).encode(), capture_output=True, timeout=600)
        response = json.loads(r.stdout)
        if not response["ok"]:
            if op == "record" and response["reason"] == "missing":
                return None
            raise Refused("controller_" + response["reason"])
        return response["result"]

    safe(home)
    fresh = not (home / "state.db").is_file()
    if fresh:
        require(not repairing, "paused_restore_required")
        require(not adding, "project_not_here")
        require(not ctl and target["name"] == "local" and (not home.exists() or not any(home.iterdir())),
                "existing_controller_required")
        if not apply:
            return dict(state="setup_required", controller=None, missing=list(repos))
        # Claim a new home before setup. Never initialize over a controller created since preview.
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not (home / "state.db").is_symlink() and not home.stat().st_mode & 0o077, "unsafe_factory_home")
    lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(lock, fcntl.LOCK_EX if apply or repairing else fcntl.LOCK_SH)
    if fresh:
        require(not any(home.iterdir()), "changed_controller")
        rpc("setup")
    instance = rpc("status")["instance"]
    require(not apply or ctl == instance["uuid"] or fresh, "changed_controller")
    ctl = instance["uuid"]
    record = rpc("record", kind="project", id=project)
    if adding:
        return extend(rpc, home, ctl, project, record, repos, apply, policy, approved)
    if repairing:
        restores = rpc("list", kind="restore")
        require(restores and restores[-1]["instance"] == ctl and instance["paused"]
                and not instance["autonomous"], "paused_restore_required")
        require(record and not record["managed"] and record["id"] == project and not unread(record),
                "managed_references_required")
        repos = record["dependencies"].get("sources")
        require(isinstance(repos, dict) and repos and set(repos) == set(record["repos"]),
                "managed_references_required")
        for key, spec in repos.items():
            require(re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}", key)
                    and re.fullmatch("[a-f0-9]{40}(?:[a-f0-9]{24})?", spec["commit"]),
                    "managed_references_required")
            if "url" in spec:
                require(re.fullmatch("[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", spec["repo"])
                        and spec["url"] == "https://github.com/" + spec["repo"] + ".git",
                        "project_identity_conflict")
    saved = record.get("issue_ownership", "factory") if record else None
    pins = {k: s["commit"] for k, s in repos.items()}
    branches = {s["branch"] for s in repos.values()}
    branch = next(iter(branches)) if len(branches) == 1 else "main"
    if "/" in branch or not branch[0].isalnum() or len(branch) > 100:
        branch = "main"
    if any("preserved_assets" in spec for spec in repos.values()):
        require("preserved_assets?" in rpc("help")["operations"]["project.adopt"], "update_controller")
    root = home / "projects" / project
    refs = {k: str(root / k) for k in repos}
    mirrors = {k: str(home / "repos" / project / (k + ".git")) for k in repos}
    intel = home / "intelligence"
    standard = [home / n for n in ("projects", "intelligence", "repos", "workspaces", "artifacts", "logs", "keys")]
    missing_dirs = [p.name for p in standard if not safe(p).exists()]
    for p in (root, home / "repos" / project, intel / ".git", intel / project, intel / project / "project"):
        safe(p)
    page = intel / project / "project" / (project + ".md")
    require(not page.is_symlink(), "unsafe_enrollment_path")
    if not (intel / ".git").exists():
        require(not record and (not intel.exists() or not any(intel.iterdir())) and
                not rpc("list", kind="project"), "recover_private_intelligence")
    for path in (home, home / "projects", root, home / "repos", home / "repos" / project):
        require(not (path / ".git").exists() and not (path / ".git").is_symlink(), "nested_tracking")
    missing = []
    # Only recover mirrors left by this exact interrupted adoption. Preserve them for inspection.
    pending = root / ".enrolling.json"
    require(not pending.is_symlink(), "unsafe_enrollment_path")
    intent = dict(controller=ctl, project=project, sources=repos)
    if pending.exists():
        require(not repairing, "pending_enrollment_conflict")
        require(pending.is_file(), "pending_enrollment_conflict")
        prior = json.loads(pending.read_bytes())
        choice = prior.pop("issue_ownership", "factory")
        require(prior == intent and (not record or saved == choice), "pending_enrollment_conflict")
        saved = choice
    if apply:
        require(issue_ownership in ("factory", "shared") and (saved is None or issue_ownership == saved),
                "ownership_mismatch")
        if not record:
            require(issue_ownership in rpc("help").get("issue_ownership", {}), "update_controller")
        intent["issue_ownership"] = issue_ownership
    interrupted = []
    tips = {}
    for key, head in pins.items():
        ref = safe(root / key)
        if not ref.exists() or not any(ref.iterdir()):
            require(not repairing or not ref.exists(), "reference_path_occupied")
            missing.append(key)
        else:
            if repairing:
                local_store(ref / ".git", branch)
                require(git(ref, "symbolic-ref", "HEAD") == "refs/heads/" + branch, "reference_changed")
            require(safe(ref / ".git").is_dir() and git(ref, "rev-parse", "refs/heads/" + branch) == head
                    and git(ref, "rev-parse", "HEAD") == head, "reference_changed")
            if not record:
                require(git(ref, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags") ==
                        "refs/heads/" + branch, "unexpected_reference_history")
        mirror = safe(Path(mirrors[key]))
        if record:
            if repairing:
                local_store(mirror, branch)
            require(mirror.is_dir() and git(mirror, "rev-parse", "--is-bare-repository") == "true", "mirror_changed")
            tips[key] = git(mirror, "rev-parse", "refs/heads/" + branch + "^{commit}")
            if repairing:
                require(record["inventory"][key]["head"] == head and record["inventory"][key]["path"] == str(ref)
                        and git(mirror, "config", "--local", "--null", "--get-all", "remote.origin.url", raw=True)
                        == os.fsencode(ref) + b"\0", "project_identity_conflict")
                if tips[key] != head:
                    seen = rpc("record", kind="git_observation", id=fingerprint([project, key]))
                    require(seen and seen["project"] == project and seen["repo"] == key
                            and seen["ref"] == "refs/heads/" + branch and seen["pin"] == tips[key]
                            and git(mirror, "merge-base", head, tips[key]) == head, "unverified_mirror")
            else:
                require(tips[key] == head, "mirror_changed")
        elif mirror.exists():
            require(pending.exists() and git(mirror, "rev-parse", "--is-bare-repository") == "true"
                    and git(mirror, "config", "--local", "remote.origin.url") == str(ref)
                    and git(mirror, "for-each-ref", "--format=%(refname) %(objectname)") ==
                    "refs/heads/" + branch + " " + head, "unregistered_mirror")
            interrupted.append(mirror)
    if record:
        require(record["repos"] == refs and record["branch"] == branch and record["mirrors"] == mirrors
                and record["dependencies"].get("sources") == repos, "project_identity_conflict")
    else:
        require(not page.exists(), "unregistered_project_manifest")
    if repairing:
        def verify():
            local_store(intel / ".git", "main")
            rel = str(page.relative_to(intel))
            require(page.resolve() == page and page.is_file()
                    and page.read_bytes() == git(intel, "cat-file", "blob", "HEAD:" + rel, raw=True)
                    == git(intel, "cat-file", "blob", ":" + rel, raw=True), "unverified_manifest")
            return enroll_readback(rpc, ctl, project, record, intel, page, tips, mirrors, missing=missing)

        return recover(rpc, target, recovery, record, restores[-1], sorted(missing), verify)
    if apply and (missing or missing_dirs or not record):
        for path in [*standard, root]:
            path.mkdir(mode=0o700, exist_ok=True)
        graph, assets = receive(root, repos, branch, missing)
        for key, files in assets.items():
            sparse_status(root / key, files)
        if not record:
            if not pending.exists():
                with tempfile.NamedTemporaryFile(dir=root, mode="w", delete=False) as marker:
                    json.dump(intent, marker)
                    marker.flush()
                    os.fsync(marker.fileno())
                os.replace(marker.name, pending)
            if interrupted:
                previous = Path(tempfile.mkdtemp(dir=root, prefix=".interrupted-"))
                for mirror in interrupted:
                    mirror.rename(previous / mirror.name)
            record = rpc("project.adopt", id=project, repos=refs, branch=branch,
                         issue_ownership=issue_ownership,
                         dependencies=dict(schema=1, sources=repos, relationships=graph),
                         **({"preserved_assets": assets} if assets else {}))
            require(record.get("issue_ownership") == issue_ownership, "ownership_mismatch")
        result = enroll_readback(rpc, ctl, project, record, intel, page, pins, mirrors)
        pending.unlink(missing_ok=True)
        return result
    if not record or missing or missing_dirs:
        return dict(state="incomplete" if record else "new", controller=ctl, project=project, branch=branch,
                    issue_ownership=saved,
                    missing=missing, directories=missing_dirs, references=refs, autonomous=instance["autonomous"],
                    others=neighbors(rpc, project))
    result = enroll_readback(rpc, ctl, project, record, intel, page, pins, mirrors)
    return result if apply else dict(result, others=neighbors(rpc, project))


def enroll_readback(rpc, ctl, project, record, intel, page, pins, mirrors, *, missing=()):
    require(record["mirrors"] == mirrors and not unread(record), "adoption_incomplete")
    assets = record.get("preserved_assets", {})
    summary = assets_match(record["dependencies"]["sources"], assets)
    for key, files in assets.items():
        if key not in missing:
            sparse_status(Path(record["repos"][key]), files)
    index = rpc("record", kind="index", id=project)
    quality = rpc("record", kind="quality_intake", id=project)
    require(index and quality and index["sources"] == quality["pins"] == pins, "inventory_mismatch")
    rel = str(page.relative_to(intel))
    require(page.is_file() and git(intel, "show", "HEAD:" + rel) == page.read_text().strip(), "unverified_manifest")
    body = page.read_text().partition("```json\n")[2].partition("\n```")[0]
    require(body and json.loads(body) == record, "unverified_manifest")
    for k, path in mirrors.items():
        require(git(path, "rev-parse", "refs/heads/" + record["branch"]) == pins[k], "mirror_changed")
    return dict(state="enrolled", controller=ctl, project=project, branch=record["branch"],
                issue_ownership=record.get("issue_ownership", "factory"),
                sources=pins, references=record["repos"], mirrors=mirrors,
                **({"preserved_assets": summary} if summary else {}),
                manifest=rel, manifest_commit=git(intel, "log", "-1", "--format=%H", "--", rel),
                relationships=record["dependencies"]["relationships"], index_rows=index["rows"],
                inventory={k: {field: row[field] for field in ("files", "rules", "skipped")}
                           for k, row in quality["summary"].items()},
                autonomous=rpc("status")["instance"]["autonomous"])


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(dict(ok=True, result=enroll(**json.loads(sys.argv[1])))))
    except Exception as exc:
        print(json.dumps(dict(ok=False, reason=str(exc) if isinstance(exc, Refused) else "enrollment_host_failed")))
