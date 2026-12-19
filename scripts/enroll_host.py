"""Trusted operator code, run locally or over pinned SSH. Reads only a framed stream of Git bundles."""

import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


class Refused(Exception):
    pass


def require(ok, error):
    if not ok:
        raise Refused(error)


def git(path, *args):
    env = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0",
               GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")
    p = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                        "-c", "fetch.fsckObjects=true", "-C", path, *args], env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
    require(not p.returncode, "target_git_failed")
    return p.stdout.decode().strip()


def safe(path):
    require(not path.is_symlink() and (not path.exists() or
            (path.is_dir() and path.stat().st_uid == os.getuid() and not path.stat().st_mode & 0o022)),
            "unsafe_enrollment_path")
    return path


def receive(folder, repos, branch, missing):
    source = sys.stdin.buffer
    line = source.readline(2**20)
    require(line.endswith(b"\n"), "invalid_transfer_header")
    header = json.loads(line)
    require([k for k, _ in header["bundles"]] == sorted(repos), "unexpected_source_set")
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
            checkout.mkdir(mode=0o700)
            git(checkout, "init", "-q", "--template=", "-b", branch)
            git(checkout, "fetch", "--no-tags", "--no-recurse-submodules", pack, ref)
            require(git(checkout, "rev-parse", "FETCH_HEAD^{commit}") == spec["commit"], "unexpected_commit")
            git(checkout, "checkout", "-q", "-B", branch, spec["commit"])
            if "url" in spec:
                git(checkout, "remote", "add", "origin", spec["url"])
            dest = safe(folder / key)
            require(not dest.exists() or not any(dest.iterdir()), "reference_path_occupied")
            checkout.rename(dest)
    require(not source.read(1), "unexpected_transfer_data")
    return header["graph"]


def enroll(target, mode, project, repos, issue_ownership=None):
    home = Path(target["home"])
    require(home.is_absolute() and home == home.resolve(), "unsafe_factory_home")
    os.environ["MW_HOME"] = str(home)
    ctl = target.get("controller")
    apply = mode == "apply"
    pins = {k: s["commit"] for k, s in repos.items()}
    branches = {s["branch"] for s in repos.values()}
    branch = next(iter(branches)) if len(branches) == 1 else "main"
    if "/" in branch or not branch[0].isalnum() or len(branch) > 100:
        branch = "main"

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
        require(not ctl and target["name"] == "local" and (not home.exists() or not any(home.iterdir())),
                "existing_controller_required")
        if not apply:
            return dict(state="setup_required", controller=None, missing=list(repos))
        # Claim a new home before setup. Never initialize over a controller created since preview.
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
    require(not (home / "state.db").is_symlink() and not home.stat().st_mode & 0o077, "unsafe_factory_home")
    lock = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(lock, fcntl.LOCK_EX if apply else fcntl.LOCK_SH)
    if fresh:
        require(not any(home.iterdir()), "changed_controller")
        rpc("setup")
    instance = rpc("status")["instance"]
    require(not apply or ctl == instance["uuid"] or fresh, "changed_controller")
    ctl = instance["uuid"]
    record = rpc("record", kind="project", id=project)
    saved = record.get("issue_ownership", "factory") if record else None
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
    for key, head in pins.items():
        ref = safe(root / key)
        if not ref.exists() or not any(ref.iterdir()):
            missing.append(key)
        else:
            require(safe(ref / ".git").is_dir() and git(ref, "rev-parse", "refs/heads/" + branch) == head
                    and git(ref, "rev-parse", "HEAD") == head, "reference_changed")
            if not record:
                require(git(ref, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/tags") ==
                        "refs/heads/" + branch, "unexpected_reference_history")
        mirror = safe(Path(mirrors[key]))
        if record:
            require(mirror.is_dir() and git(mirror, "rev-parse", "--is-bare-repository") == "true" and
                    git(mirror, "rev-parse", "refs/heads/" + branch) == head, "mirror_changed")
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
    if apply and (missing or missing_dirs or not record):
        for path in [*standard, root]:
            path.mkdir(mode=0o700, exist_ok=True)
        graph = receive(root, repos, branch, missing)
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
                         dependencies=dict(schema=1, sources=repos, relationships=graph))
            require(record.get("issue_ownership") == issue_ownership, "ownership_mismatch")
        result = enroll_readback(rpc, ctl, project, record, intel, page, pins, mirrors)
        pending.unlink(missing_ok=True)
        return result
    if not record or missing or missing_dirs:
        return dict(state="incomplete" if record else "new", controller=ctl, project=project, branch=branch,
                    issue_ownership=saved,
                    missing=missing, directories=missing_dirs, references=refs, autonomous=instance["autonomous"])
    return enroll_readback(rpc, ctl, project, record, intel, page, pins, mirrors)


def enroll_readback(rpc, ctl, project, record, intel, page, pins, mirrors):
    require(record["mirrors"] == mirrors and not record["gaps"], "adoption_incomplete")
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
