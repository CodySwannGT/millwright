"""Authenticated Git mirroring and compare-and-swap publication of mature branches."""

import base64
import os
import re
import subprocess
import urllib.parse
from pathlib import Path

import delivery
import ops
from core import canonical, digest, require, safe

OPS = {
    "git.connect": "Register private Git boundary {id,project,repo,url,credential?,actions,expected?,zero_charge}",
    "git.fetch": "Observe remote branch {id,expected}, advance private mirror only by fast-forward",
    "git.publish": "Publish verified ticket branch {id,candidate,expected,previous?,route?}",
}


def invoke(c, r, *args):
    path = c.need("project", r["project"])["mirrors"][r["repo"]]
    app = r.get("github_app")
    env = dict(
        PATH=os.environ["PATH"],
        HOME="/nonexistent",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL="/dev/null",
        GIT_TERMINAL_PROMPT="0",
        GIT_ALLOW_PROTOCOL="https" if app or r.get("credential") else "file",
    )
    if app or r.get("credential"):
        if app:
            import github_app
            binding = github_app.binding(c, r)
            require(r["url"] == "https://github.com/" + binding["repository"] + ".git"
                    and r["repo"] == binding["repo"], "github_target_changed")
            token = github_app.token(c, binding, {"contents": "write" if args[0] == "push" else "read"})
        else:
            token = ops.secret(c, r["credential"], "git:" + r["id"], r["project"])
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.extraheader",
            GIT_CONFIG_VALUE_0="Authorization: Basic " + auth,
        )
    proc = subprocess.run(
        [
            "git",
            "-C",
            path,
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "http.followRedirects=false",
            "-c",
            "credential.helper=",
            *args,
        ],
        env=env,
        capture_output=True,
        timeout=60,
    )
    require(proc.returncode == 0, "git_remote_error", args[0])
    return proc.stdout.decode().strip()


def head(c, r, ref):
    row = invoke(c, r, "ls-remote", "--refs", r["url"], ref)
    if not row:
        return ""
    sha, name = row.split()
    require(name == ref and re.fullmatch("[a-f0-9]{40,64}", sha), "git_ref")
    return sha


def observed_base(c, project, repo, base):
    """A mirror alone cannot attest which remote supplied its current tip."""
    seen = c.get("git_observation", digest([project["id"], repo]), {})
    remote = c.get("git_remote", seen.get("remote", ""), {})
    require(remote and "fetch" in remote["actions"] and remote.get("enabled", True)
            and (remote["project"], remote["repo"]) == (project["id"], repo)
            and seen["remote_revision"] == remote["rev"] and seen["project_revision"] == project["rev"]
            and seen["ref"] == "refs/heads/" + project["branch"]
            and seen["pin"] == base == delivery.heads(project)[repo], "untracked_commit")
    return {k: seen[k] for k in ("remote", "remote_revision", "project_revision", "ref", "pin")}


def check_bases(c, remote, branch, candidate, upstream):
    repo = remote["repo"]
    require(head(c, remote, "refs/heads/" + branch) == candidate["bases"][repo], "stale_base")
    for other, seen in upstream.items():
        if other != repo:
            source = c.need("git_remote", seen["remote"])
            require(head(c, source, seen["ref"]) == seen["pin"], "stale_base")


def check_pull_request(c, effect):
    """A confirmed push can precede the first PR send by an arbitrary interval."""
    remote = c.need("git_remote", effect["remote"])
    ident = digest([c.instance, remote["id"], remote["rev"], effect["ref"], effect["sha"]])
    require(ident == effect["id"] and "publish" in remote["actions"], "verified_publication_required")
    candidate = c.need("candidate", effect["candidate"])
    ticket, project, _, manifest, _, key = delivery.preflight(c, candidate, review=True)
    proof = c.need("proof", candidate["id"])
    require(proof["passed"] and proof["key"] == key and proof["run"] == effect["proof"]
            and proof["verifier"] == c.instance, "proof_required")
    require(head(c, remote, effect["ref"]) == effect["sha"], "stale_remote")
    check_bases(c, remote, project["branch"], candidate, manifest["reconciliation"].get("upstream", {}))
    return ticket, remote["repo"]


def handle(c, op, a):
    ident = safe(a["id"])
    if op == "git.connect":
        require(not c.get("github_app", ident), "github_binding_conflict")
        p = c.need("project", a["project"])
        require(a["repo"] in p["mirrors"] and set(a["actions"]) <= set(["fetch", "publish"]), "repository")
        if a.get("credential"):
            u = urllib.parse.urlsplit(a["url"])
            require(
                u.scheme == "https"
                and u.hostname
                and not (u.username or u.password or u.query or u.fragment),
                "git_url",
            )
            grant = c.need("grant", a["credential"])
            require(grant.get("url") == a["url"], "unapproved_target")
        else:
            path = Path(a["url"])
            require(
                path.is_absolute() and path.resolve().is_dir() and not path.resolve().is_relative_to(c.home),
                "git_url",
            )
            a["url"] = str(path.resolve())
        require("publish" not in a["actions"] or a.get("zero_charge") is True, "spend_denied")
        return c.put(
            "git_remote",
            ident,
            {k: a[k] for k in ("url", "repo", "actions", "credential", "zero_charge", "project") if k in a},
            a.get("expected", 0),
        )
    r = c.need("git_remote", ident)
    require(r["rev"] == a["expected"] and op.split(".")[1] in r["actions"], "denied")
    p = c.need("project", r["project"])
    repo = r["repo"]
    if op == "git.fetch":
        ref = "refs/heads/" + p["branch"]
        base = delivery.heads(p)[repo]
        observed = head(c, r, ref)
        require(observed, "missing_remote")
        invoke(c, r, "fetch", "--no-tags", "--no-recurse-submodules", r["url"], ref)
        require(invoke(c, r, "rev-parse", "FETCH_HEAD") == observed, "stale_remote")
        invoke(c, r, "merge-base", "--is-ancestor", base, observed)
        invoke(c, r, "update-ref", ref, observed, base)
        c.event("source.refresh", ident, dict(project=p["id"], repo=repo, prior=base, current=observed))
        result = c.call("ontology.index", dict(project=p["id"]))
        c.put("git_observation", digest([p["id"], repo]),
              dict(project=p["id"], repo=repo, project_revision=p["rev"], remote=ident,
                   remote_revision=r["rev"], ref=ref, pin=observed))
        return result
    cand = c.need("candidate", a["candidate"])
    t, p2, _, manifest, _, key = delivery.preflight(c, cand, review=True)
    require(p2["id"] == p["id"] and repo in cand["changed"], "repository")
    upstream = manifest["reconciliation"].get("upstream", {})
    if repo in upstream:
        require(upstream[repo]["remote"] == ident, "wrong_upstream")
    proof = delivery.report(c, cand["id"], key)
    # Check the disclosure and destination before exposing even a mature branch.
    if a.get("route"):
        from signals import clean
        route = c.need("route", a["route"])
        require(route.get("github_app") == r.get("github_app")
                and route["project"] == p["id"] and route["provider"] == "github"
                and route["enabled"] and "pr" in route["actions"]
                and r["url"].removesuffix(".git").endswith("/" + route["target"]), "route")
        detail = canonical(delivery.disclosure(t, p, cand, proof))
        clean(detail, limit=5000)
        clean(t["id"] + " " + t["title"])
    target = "refs/heads/agent/" + safe(t["id"])
    prior = a.get("previous", "")
    require(not prior or re.fullmatch(r"[a-f0-9]{40,64}", prior), "expected_ref")
    expected = cand["pins"][repo]
    eid = digest([c.instance, ident, r["rev"], target, expected])
    effect = c.get("git_effect", eid)
    if effect:
        require(effect["prior"] == prior, "effect_conflict")
    else:
        effect = c.put(
            "git_effect",
            eid,
            dict(
                prior=prior,
                remote=ident,
                ref=target,
                sha=expected,
                candidate=cand["id"],
                ticket=t["id"],
                state="pending",
                proof=proof["run"],
            ),
        )
        c.commit()
    current = head(c, r, target)
    if current != expected:
        require(current == prior and effect["state"] == "pending", "stale_remote")
        check_bases(c, r, p["branch"], cand, upstream)
        delivery.guard(c, t["id"], cand["attempt"])
        if prior:
            invoke(c, r, "merge-base", "--is-ancestor", prior, expected)
        invoke(
            c,
            r,
            "push",
            "--porcelain",
            "--force-with-lease=" + target + ":" + prior,
            r["url"],
            expected + ":" + target,
        )
        require(head(c, r, target) == expected, "remote_reconciliation")
    if effect["state"] != "confirmed":
        effect = c.put("git_effect", eid, dict(effect, state="confirmed", receipt=expected))
    if a.get("route"):
        args = dict(
            route=a["route"],
            action="pr",
            key=eid,
            body=dict(
                title=t["id"] + " " + t["title"],
                head=target[11:],
                base=p["branch"],
                body=detail,
            ),
        )
        return dict(push=effect, pull_request=c.call("integrations.send", args))
    return effect
