"""Read GitHub.com metadata or explicitly propose and approve one private repository."""
import json
import os
from pathlib import Path
import re
import subprocess

from factory_common import Invalid, encode, lock, private, read, require, save, sha, unique, valid

LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,37}[A-Za-z0-9])?"


def _parts(repo):
    require(isinstance(repo, str) and repo.count("/") == 1, "invalid_github_repository")
    owner, name = repo.split("/")
    require(valid(LOGIN, owner) and valid(r"[A-Za-z0-9_.-]{1,100}", name)
            and not name.lower().endswith((".git", ".")), "invalid_github_repository")
    return owner, name


def _api(endpoint, *, body=None, absent=False, shape=dict):
    # Never forward gh diagnostics, headers or unfiltered response objects to the operator.
    cmd = ["gh", "api", "--hostname", "github.com", "--include", "--method", "GET" if body is None else "POST",
           "-H", "Accept: application/vnd.github+json", endpoint]
    if body is not None:
        cmd.extend(["--input", "-"])
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1",
               GH_DEBUG="", GH_FORCE_TTY="", NO_COLOR="1")
    try:
        p = subprocess.run(cmd, input=encode(body) if body is not None else b"", capture_output=True,
                           env=env, cwd="/", timeout=30)
        heads, raw = p.stdout.replace(b"\r\n", b"\n").split(b"\n\n", 1)
        first, *fields = heads.decode("latin1").splitlines()
        status = int(first.split()[1])
        headers = {k.lower(): v.strip() for k, v in (line.split(":", 1) for line in fields)}
        data = json.loads(raw, object_pairs_hook=unique)
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, RecursionError, Invalid):
        raise Invalid("github_cli_or_response_unavailable") from None
    require(isinstance(data, shape) and "x-github-sso" not in headers, "github_access_unverified")
    if status == 404 and absent and p.returncode == 1 and data.get("message") == "Not Found":
        return None, headers
    require(not p.returncode and status == (200 if body is None else 201),
            "github_repository_missing_or_inaccessible" if status == 404 else "github_request_failed")
    return data, headers


def _id(row):
    value = row.get("id")
    require(type(value) is int and value > 0, "github_identity_unverified")
    return value


def _metadata(repo, row, owner_id=None):
    full = row.get("full_name")
    canonical, name = _parts(full)
    account = row.get("owner")
    require(full.lower() == repo.lower() and row.get("name") == name and isinstance(account, dict)
            and account.get("login") == canonical, "github_repository_changed")
    actual_owner = _id(account)
    require(owner_id is None or actual_owner == owner_id, "github_repository_changed")
    require(row.get("archived") is False and row.get("disabled") is False
            and not account.get("suspended_at") and not account.get("disabled"), "github_repository_inactive")
    branch, hidden = row.get("default_branch"), row.get("private")
    require(valid(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}", branch)
            and not branch.endswith(("/", ".", ".lock")) and "//" not in branch and "/." not in branch,
            "invalid_github_default_branch")
    require(type(hidden) is bool and (owner_id is None or (hidden and row.get("visibility") == "private")),
            "github_private_repository_required")
    return dict(repo=full, id=_id(row), branch=branch, private=hidden, url=f"https://github.com/{full}.git")


def resolve(repo: str) -> dict:
    """No proposal, creation or administrative permission implied by this lookup."""
    _parts(repo)
    row, _ = _api("repos/" + repo)
    return _metadata(repo, row)


def people(repo: str) -> set | None:
    """Account IDs that can open a repository, for a comparison. None when the list may be longer than one page."""
    _parts(repo)
    rows, _ = _api(f"repos/{repo}/collaborators?affiliation=all&per_page=100", shape=list)
    require(all(isinstance(row, dict) for row in rows), "github_access_unverified")
    return {_id(row) for row in rows} if len(rows) < 100 else None


def _pages(endpoint):
    # Do not follow supplied URLs or accept the first page as the full set.
    result = []
    for page in (1, 2):
        rows, headers = _api(f"{endpoint}?per_page=100&page={page}", shape=list)
        require(len(rows) <= 100 and all(isinstance(row, dict) for row in rows), "github_inventory_unconfirmed")
        result.extend(rows)
        if 'rel="next"' not in headers.get("link", ""):
            return result
    raise Invalid("github_inventory_too_large")


def branch_rules(repo):
    """Collect only visible branch rules. No Git checkout, enrollment, or write."""
    from urllib.parse import quote

    identity = resolve(repo)
    base = "repos/" + identity["repo"]
    branches, pins = {}, {}
    initial = _pages(base + "/branches")
    for row in initial:
        name = row.get("name")
        commit = row.get("commit")
        protected = row.get("protected")
        require(valid(r"[A-Za-z0-9_][A-Za-z0-9_./-]{0,199}", name)
                and all(x not in ("", ".", "..") for x in name.split("/")) and name not in branches
                and type(protected) is bool and isinstance(commit, dict)
                and valid("[a-f0-9]{40}|[a-f0-9]{64}", commit.get("sha")), "github_inventory_unconfirmed")
        pins[name] = commit["sha"]
        ref = quote(name, safe="")
        active = _pages(base + "/rules/branches/" + ref)
        require(all(valid("[a-z_]+", r.get("type")) for r in active), "github_inventory_unconfirmed")
        classic = None
        if protected:
            # A ruleset can protect a branch without a classic rule. Missing
            # protection data may also reflect access. Do not guess which.
            classic, _ = _api(base + "/branches/" + ref + "/protection")
            require(classic.get("url") and any(k in classic for k in
                    ("required_status_checks", "required_pull_request_reviews", "enforce_admins",
                     "restrictions", "required_linear_history")), "github_inventory_unconfirmed")
        evidence = [identity["id"], name, protected, row.get("protection"), sorted(active, key=encode), classic]
        branches[name] = dict(protected=protected, rules=sha(encode(evidence)))
    require(identity["branch"] in branches and resolve(repo) == identity and
            _pages(base + "/branches") == initial, "github_inventory_changed")
    return dict(repository=identity["id"], heads=pins, rules=dict(default=identity["branch"], branches=branches))


def _actor():
    actor, headers = _api("user")
    require(valid(LOGIN, actor.get("login")) and actor.get("type") == "User"
            and not actor.get("suspended_at") and not actor.get("disabled"), "github_actor_unverified")
    require("repo" in (s.strip() for s in headers.get("x-oauth-scopes", "").split(",")),
            "github_private_visibility_unverified_use_existing_repo")
    return actor["login"], _id(actor)


def _proposal(repo, auto_init):
    owner, name = _parts(repo)
    actor, actor_id = _actor()
    if owner.lower() == actor.lower():
        owner, owner_id, endpoint = actor, actor_id, "user/repos"
    else:
        membership, _ = _api("user/memberships/orgs/" + owner)
        org = membership.get("organization")
        require(membership.get("state") == "active" and membership.get("role") == "admin"
                and isinstance(org, dict) and valid(LOGIN, org.get("login"))
                and org["login"].lower() == owner.lower(), "github_org_owner_required")
        owner, owner_id = org["login"], _id(org)
        info, _ = _api("orgs/" + owner)
        require(info.get("login") == owner and _id(info) == owner_id and not info.get("suspended_at")
                and not info.get("disabled") and type(info.get("owned_private_repos")) is int,
                "github_organization_visibility_unverified")
        endpoint = "orgs/" + owner + "/repos"
    canonical = owner + "/" + name
    # GitHub masks inaccessible private repos with 404. Require owner visibility first.
    found, _ = _api("repos/" + canonical, absent=True)
    require(found is None, "github_repository_exists")
    p = dict(action="create_private_repository", host="github.com", actor=actor, actor_id=actor_id,
             owner=owner, owner_id=owner_id, repo=canonical, endpoint=endpoint, absent=True,
             private=True, auto_init=auto_init)
    return dict(p, plan_sha256=sha(encode(p)))


def create(path: Path, repo: str, *, requested=False, approve=None, auto_init=True) -> dict:
    """Persist intent before POST. A lost creation response never licenses adoption by name."""
    require(requested is True and type(auto_init) is bool, "explicit_private_creation_required")
    _parts(repo)
    private(path)
    folder = path / ".github-enroll"
    folder.mkdir(mode=0o700, exist_ok=True)
    private(folder)
    receipt = folder / (sha(repo.lower().encode()) + ".json")
    fd = lock(folder)

    def persist(data):
        save(receipt, data)
        os.fsync(fd)

    try:
        state = read(receipt) if receipt.exists() else {}
        if approve is None:
            require(not state.get("pending"), "github_creation_unknown_check_github")
            require("created" not in state, "github_repository_already_created")
            p = _proposal(repo, auto_init)
            persist(dict(plan=p))
            return p
        p = state.get("plan", {})
        require(valid("[a-f0-9]{64}", approve) and approve == p.get("plan_sha256")
                and approve == sha(encode({k: v for k, v in p.items() if k != "plan_sha256"}))
                and p["repo"].lower() == repo.lower() and p["auto_init"] is auto_init, "approval_mismatch")
        if state.get("pending"):
            # Observe the result for reconciliation. An unconfirmed name has no trustworthy ID.
            require(_actor() == (p["actor"], p["actor_id"]), "github_actor_changed")
            found, _ = _api("repos/" + p["repo"], absent=True)
            raise Invalid("github_creation_unconfirmed_repository_exists" if found is not None
                          else "github_creation_unknown_check_github")
        if "created" not in state:
            require(_proposal(repo, auto_init) == p, "github_proposal_changed")
            require(_actor() == (p["actor"], p["actor_id"]), "github_actor_changed")
            persist(dict(plan=p, pending=True))
            try:
                row, _ = _api(p["endpoint"], body=dict(name=p["repo"].split("/")[1], private=True, auto_init=auto_init))
                created = _metadata(p["repo"], row, p["owner_id"])
            except Invalid:
                raise Invalid("github_creation_unknown_check_github") from None
            state = dict(plan=p, created=created)
            persist(state)
        else:
            require(_actor() == (p["actor"], p["actor_id"]), "github_actor_changed")
        row, _ = _api("repos/" + p["repo"])
        result = _metadata(p["repo"], row, p["owner_id"])
        require(result == state["created"], "github_repository_changed")
        return result
    finally:
        os.close(fd)
