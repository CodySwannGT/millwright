"""Preview or reconcile a project from committed sources. Never grants execution or publishing rights."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factory_common import (ID, NAME, SCRIPTS, Invalid, directory, encode, issue_choices, private, read, require,
                            run, sha, valid, validate)
from factory_login import connection, local_home
import enroll_github
import enroll_placement

sys.path.insert(0, str(SCRIPTS.parent / "engine"))
from core import Error
import quality_assets

HOST = SCRIPTS / "enroll_host.py"
BRANCH = r"[a-zA-Z0-9_][a-zA-Z0-9_./-]{0,199}"


class Stops(Invalid):
    """The controller read the repository after the approval. It took nothing in, and says why."""

    def __init__(self, found):
        super().__init__("would_stop_every_ticket")
        self.found = found


def parse():
    p = argparse.ArgumentParser(prog="millwright enroll", description=__doc__, allow_abbrev=False)
    p.add_argument("sources", nargs="*", metavar="[NAME=]SOURCE",
                   help="GitHub OWNER/REPO, github.com URL, or an explicit local Git path")
    p.add_argument("--workspace", type=Path, help="Discover immediate Git roots in this operator directory")
    p.add_argument("--project", help="Stable project ID. Defaults to first repository or workspace name")
    p.add_argument("--branch", help="Explicit source branch for all selected repositories")
    p.add_argument("--add", action="store_true",
                   help="Add one repository to the project named with --project. What the project knows and did stays")
    p.add_argument("--policy", type=Path,
                   help="With --add, private JSON of the whole policy that the project has from then on")
    p.add_argument("--recover-references", action="store_true",
                   help="Recover original managed checkouts from verified mirrors after a paused restore")
    p.add_argument("--preserve-assets", type=Path,
                   help="Private JSON of pinned archives retained in Git only. Disables artifact deployment.")
    p.add_argument("--issue-ownership", choices=("factory", "shared"),
                   help="Default GitHub intake for this project. Factory takes all issues (default), shared uses a label")
    target = p.add_mutually_exclusive_group()
    target.add_argument("--factory", help="Registered remote factory")
    target.add_argument("--local", action="store_true", help="Use MW_HOME, setting up an empty home on approval")
    p.add_argument("--ssh-config", type=Path, help="Trusted OpenSSH configuration for this factory")
    action = p.add_mutually_exclusive_group()
    action.add_argument("--approve", help="Apply this enrollment digest after reviewing the preview")
    action.add_argument("--check", action="store_true", help="Verify exact source pins, scope and private storage")
    action.add_argument("--branch-rules", action="store_true",
                        help="Read GitHub branch and rule evidence for one NAME=OWNER/REPO. No enrollment.")
    action.add_argument("--create-private", action="store_true", help="Separately preview a new private GitHub repo")
    p.add_argument("--approve-create", help="With --create-private, approve repository creation only")
    return p.parse_args()


def destination(a, base):
    if not a.local and a.factory is None:
        choices = [p.name for p in base.iterdir() if valid(NAME, p.name) and not p.is_symlink()
                   and (p / "deployment.json").is_file() and (p / "factory.json").is_file()]
        local = (local_home() / "state.db").is_file()
        require(len(choices) + int(local) == 1, "specify_local_or_factory")
        a.local = local
        if not local:
            a.factory = choices[0]
    if a.local:
        require(not a.ssh_config, "local_has_no_ssh")
        home = local_home()
        cli = SCRIPTS.parent / "bin/millwright"
        if not cli.exists():
            cli = SCRIPTS.parent / "target/release/millwright"
        return dict(name="local", home=str(home), cli=str(cli)), []
    require(valid(NAME, a.factory), "invalid_factory_name")
    path = base / a.factory
    private(path)
    c = validate(read(path / "factory.json"))
    receipt = read(path / "deployment.json")
    require(receipt.get("config") == sha(encode(c)) and receipt.get("name") == a.factory
            and valid("[a-f0-9]{32}", receipt.get("controller")), "run_factory_status")
    ssh, alias = connection(path, c, a.ssh_config)
    cli = c["prefix"] + "/current/bin/millwright" if c["provider"] == "ssh" else "/usr/local/bin/millwright"
    return dict(name=a.factory, controller=receipt["controller"], cli=cli,
                home=c.get("home", "/srv/millwright/home")), [*ssh, "-T", "-oServerAliveInterval=15", alias]


def git(path, *args, github=False):
    env = dict(PATH=os.environ["PATH"], HOME="/nonexistent", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_ALLOW_PROTOCOL="https" if github else "file", GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", LC_ALL="C")
    flags = ["-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "maintenance.auto=false"]
    if github:
        env.update({k: os.environ[k] for k in ("HOME", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN") if k in os.environ})
        env.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
        flags += ["-c", "credential.helper=", "-c", "credential.https://github.com.helper=!gh auth git-credential",
                  "-c", "http.followRedirects=false", "-c", "fetch.fsckObjects=true"]
    return run(["git", *flags, "-C", path, *args], "source_unavailable", env=env, timeout=600).decode().strip()


def github_name(value):
    return re.sub(r"^(?:https://)?github\.com/", "", value).removesuffix("/").removesuffix(".git")


def sources(a):
    entries = list(a.sources)
    if a.workspace:
        root = a.workspace.resolve(strict=True)
        require(not entries and root.is_dir(), "use_workspace_or_explicit_sources")
        entries = [str(p) for p in sorted(root.iterdir()) if not p.name.startswith(".") and p.is_dir()
                   and not p.is_symlink() and (p / ".git").exists()]
    require(0 < len(entries) <= 64, "select_one_to_64_repositories")
    repos = {}
    for item in entries:
        name, sep, value = item.partition("=")
        if not sep or item.startswith(("/", "./", "../", "~/")):
            name, value = "", item
        local = value.startswith(("/", "./", "../", "~/"))
        if local:
            path = Path(value).expanduser().resolve(strict=True)
            require(path.is_dir() and not git(path, "rev-parse", "--show-prefix"), "repository_root_required")
            branch = a.branch or git(path, "symbolic-ref", "--short", "HEAD")
            name = name or path.name.removesuffix(".git")
            spec = dict(path=str(path))
        else:
            spec = enroll_github.resolve(github_name(value))
            branch = a.branch or spec.pop("branch")
            name = name or spec["repo"].split("/")[1]
        require(valid(ID, name) and name.lower() not in {n.lower() for n in repos}, "invalid_or_duplicate_repo_name")
        require(valid(BRANCH, branch) and not branch.endswith(("/", ".", ".lock")) and "//" not in branch and
                "/." not in branch, "invalid_branch")
        ref = "refs/heads/" + branch
        if local:
            pin = git(path, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        else:
            tip = git("/", "ls-remote", "--exit-code", "--refs", spec["url"], ref, github=True).split()
            require(len(tip) == 2 and tip[1] == ref, "unconfirmed_branch")
            pin = tip[0]
        require(valid(r"[0-9a-f]{40}|[0-9a-f]{64}", pin), "invalid_commit")
        repos[name] = dict(spec, branch=branch, commit=pin)
    project = a.project or (root.name if a.workspace else next(iter(repos)))
    require(valid(ID, project), "invalid_project")
    return project, repos


def packet(folder, repos, assets):
    # Keep the operator's Git configuration, credentials, hooks, untracked files and other refs off the wire.
    import enroll_inventory
    import quality_git
    manifests, bundles = {}, []
    for name, spec in sorted(repos.items()):
        ref = "refs/heads/" + spec["branch"]
        if "url" in spec:
            tree = folder / (name + ".git")
            git(folder, "clone", "--bare", "--single-branch", "--no-tags", "--branch", spec["branch"],
                "--", spec["url"], tree, github=True)
        else:
            tree = Path(spec["path"])
        bundle = folder / (name + ".bundle")
        git(tree, "bundle", "create", bundle, ref)
        require(git(folder, "bundle", "list-heads", bundle) == spec["commit"] + " " + ref, "source_changed")
        _, manifests[name], _ = quality_git.snapshot(tree, spec["commit"], filenames=enroll_inventory.FILES,
                                                     preserved=assets.get(name))
        bundles.append((name, bundle))
    graph = enroll_inventory.relationships(manifests)
    stream = (folder / "transfer").open("w+b")
    header = encode(dict(graph=graph, assets=assets, bundles=[[n, f.stat().st_size] for n, f in bundles]))
    require(len(header) < 2**20, "transfer_header_too_large")
    stream.write(header + b"\n")
    import shutil
    for _, bundle in bundles:
        with bundle.open("rb") as reader:
            shutil.copyfileobj(reader, stream)
        bundle.unlink()
    stream.seek(0)
    return stream


def host(target, transport, mode, project, repos, stream=None, issue_ownership=None, recovery=None, **more):
    payload = encode(dict(target=target, project=project, repos=repos, mode=mode, issue_ownership=issue_ownership,
                          recovery=recovery, **more)).decode()
    if transport:
        args = [*transport, shlex.join(["python3", "-IB", "-c", HOST.read_text(), payload])]
    else:
        args = [sys.executable, "-IB", HOST, payload]
    raw = run(args, "enrollment_transport_failed", stdin=stream or subprocess.DEVNULL, timeout=1800)
    data = json.loads(raw)
    require(data.get("ok"), data.get("reason", "enrollment_failed"))
    return data["result"]


def extend(a, base):
    """Preview or add one repository to an existing project."""
    require(valid(ID, a.project) and len(a.sources) == 1 and not (a.workspace or a.issue_ownership or a.preserve_assets
            or a.recover_references or a.create_private), "add_requires_project_and_one_repository")
    target, transport = destination(a, base)
    project, repos = sources(a)
    policy = read(a.policy) if a.policy else None
    require(policy is None or isinstance(policy, dict), "invalid_policy")
    observed = host(target, transport, "inspect-extend", project, repos, policy=policy)
    others = observed.pop("others", {})
    if a.check:
        return observed
    target["controller"] = observed["controller"]
    plan = dict(schema=1, target=target, project=project, add=repos, host_sha256=sha(HOST.read_bytes()),
                effect="Add a private checkout, a Git mirror and the inventory of this repository. No publishing grants. "
                       "A repository that would stop every ticket is refused, and then nothing of it stays.")
    if policy is not None:
        plan["policy"] = policy
    # A replay comes after the fact, when these no longer say anything.
    shown = {k: observed[k] for k in ("open", "by_hand", "releases")} if observed["state"] == "new" else None
    if shown:
        plan["approved"] = shown
    digest = sha(encode(plan))
    if a.approve is None:
        place = {} if observed["state"] == "enrolled" else dict(
            placement=enroll_placement.advise(next(iter(repos)), repos, others))
        return dict(place, plan=plan, observed=observed, plan_sha256=digest)
    if observed["state"] == "enrolled":
        # The controller has exactly this source, so an approval has nothing left to do.
        return dict(observed, replayed=True)
    require(a.approve == digest, "approval_mismatch")
    with tempfile.TemporaryDirectory(dir=base) as tmp, packet(Path(tmp), repos, {}) as stream:
        result = host(target, transport, "extend", project, repos, stream, policy=policy, approved=shown)
    if result["state"] == "refused":
        raise Stops({k: result[k] for k in ("stops", "count", "effect")})
    return result


def enroll(a):
    if getattr(a, "branch_rules", False):
        require(len(a.sources) == 1 and not any([a.workspace, a.project, a.factory, a.local, a.ssh_config, a.branch,
                a.preserve_assets, a.recover_references, a.issue_ownership, a.approve_create is not None]),
                "rules_require_one_github_repo")
        name, sep, url = a.sources[0].partition("=")
        require(sep and valid(ID, name) and not url.startswith((".", "/", "~")), "rules_require_one_github_repo")
        result = enroll_github.branch_rules(github_name(url))
        return dict(component=name, repository=result["repository"], heads=result["heads"],
                    rules={name: result["rules"]}, authorized=False)
    base = directory()
    if getattr(a, "add", False):
        return extend(a, base)
    require(not getattr(a, "policy", None), "policy_requires_add")
    require(a.create_private or a.approve_create is None, "creation_requires_create_private")
    if a.recover_references:
        require(valid(ID, a.project) and not (a.sources or a.workspace or a.branch or a.issue_ownership
                or a.preserve_assets or a.create_private), "reference_recovery_requires_project_only")
        target, transport = destination(a, base)
        return host(target, transport, "recover", a.project, {},
                    recovery=dict(approve=a.approve, check=a.check, host_sha256=sha(HOST.read_bytes())))
    if a.create_private:
        require(len(a.sources) == 1 and not (a.workspace or a.branch or a.project or a.factory or a.local or
                a.ssh_config or a.issue_ownership or a.preserve_assets) and not a.sources[0].startswith((".", "/", "~")),
                "creation_requires_one_github_repo")
        return enroll_github.create(base, github_name(a.sources[0]), requested=True, approve=a.approve_create)
    target, transport = destination(a, base)
    project, repos = sources(a)
    assets = {}
    if a.preserve_assets:
        assets = read(a.preserve_assets)
        quality_assets.validate(assets, repos)
        for name, summary in quality_assets.summary(assets).items():
            repos[name]["preserved_assets"] = summary
    observed = host(target, transport, "inspect", project, repos)
    others = observed.pop("others", {})
    saved = observed.get("issue_ownership")
    require(not saved or not a.issue_ownership or saved == a.issue_ownership, "ownership_mismatch")
    if a.check:
        return observed
    target["controller"] = observed["controller"]
    plan = dict(schema=1, target=target, project=project, repositories=repos, host_sha256=sha(HOST.read_bytes()),
                effect="Prepare private checkouts, Git mirrors, intelligence and inventory. No job or publishing grants.")
    if assets:
        plan["effect"] += " Archives stay in Git only. Reduced check inputs cannot be deployed."
    for ownership in issue_choices(project, saved or a.issue_ownership, a.approve):
        plan["issue_ownership"] = ownership
        digest = sha(encode(plan))
        if a.approve is None:
            # Outside the digest: who can open a project may change before the approval.
            return dict(placement=enroll_placement.advise(project, repos, others), plan=plan, observed=observed,
                        plan_sha256=digest)
        if observed["state"] == "enrolled":
            # A local bootstrap preview has no controller UUID. Permit only an exact readback.
            if a.approve == digest or a.local and a.approve == sha(encode(dict(plan, target=dict(target, controller=None)))):
                return dict(observed, replayed=True)
        elif a.approve == digest:
            with tempfile.TemporaryDirectory(dir=base) as tmp, packet(Path(tmp), repos, assets) as stream:
                return host(target, transport, "apply", project, repos, stream, ownership)
    raise Invalid("approval_mismatch")


if __name__ == "__main__":
    os.umask(0o077)
    try:
        result = enroll(parse())
        print(json.dumps(dict(schema=1, ok=True, result=result), indent=2))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, Invalid) else (
            exc.code if isinstance(exc, Error) else "operator_input_or_transport_error")
        print(json.dumps(dict(schema=1, ok=False, reason=reason, **getattr(exc, "found", {}))))
        sys.exit(2)
