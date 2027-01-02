"""Authenticated Git mirroring and compare-and-swap publication of mature branches."""

import base64
import os
import re
import subprocess
import urllib.parse
from pathlib import Path

import delivery
import ops
import scopes
import upstream
from core import Error, canonical, digest, require, safe
from operations import PUBLICATION as OPS


PIPELINE = ".github/workflows/"  # What GitHub takes only with a right of its own.
WHY = dict(
    no_agent="start.set names no agent for this project, so nobody would look at such a change",
    ask="tickets need their own approval here", look_off="start.set has look false, so nobody would look at such a change",
    not_approved="the agent in start.set may not be used any more", off="start.set does not have pipeline true",
    regulated="the chosen level wants a proof that no check was removed, and another agent's word is none",
    no_right="the connection to the code host does not have that right. Add pipeline to its actions, preview github.setup, and "
             "have a person accept the new right on the code host",
    not_named="the scope of the ticket does not name these files. A wider pattern around them is not enough",
    not_looked="no other agent has looked at this change as it is now and found it fine")


def invoke(c, r, *args, rights=None, apart=False, limit=60):
    """`apart`: others may write while this waits for the other machine. Whoever asks for it looks again afterwards."""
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
            token = github_app.token(c, binding, {"contents": "write" if args[0] == "push" else "read", **(rights or {})})
        else:
            token = ops.secret(c, r["credential"], "git:" + r["id"], r["project"])
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        env.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.extraheader",
            GIT_CONFIG_VALUE_0="Authorization: Basic " + auth,
        )
    if apart:
        c.unlock()
    try:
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
            timeout=limit,
        )
    except subprocess.TimeoutExpired:
        raise Error("git_remote_error", args[0] + " took too long")
    finally:
        if apart:
            c.lock()
    require(proc.returncode == 0, "git_remote_error", args[0])
    return proc.stdout.decode().strip()


def _sends(c, project):
    """The connections that send changes out, for each repository."""
    found = {}
    for r in c.all("git_remote"):
        if r["project"] == project and r.get("enabled", True) and "publish" in r["actions"]:
            found.setdefault(r["repo"], []).append(r)
    return sorted(found.items())


def _has_right(c, r):
    app = c.get("github_app", r["github_app"], {})
    return bool(app.get("enabled") and "pipeline" in app.get("actions", ()))


def pipeline(c, project):
    """Why agents may not change here how the project is built, checked and released. None when the owner allowed it."""
    import faster_checks
    import second_look

    rule, why = second_look.setting(c, project)
    return ("look_off" if why == "off" else why) or ("off" if rule.get("pipeline") is not True else
                                                     "regulated" if faster_checks.strict(c, c.need("project", project)) else None)


def closed(c, project):
    """Files that the factory cannot send out by itself. GitHub takes them only with a right of its own, and that is used only
    where the owner allowed it."""
    shut = pipeline(c, project)
    return [f"{repo}/{PIPELINE}*" for repo, ways in _sends(c, project)
            if all(r.get("github_app") and (shut or not _has_right(c, r)) for r in ways)]


def touched(t, cand, repo):
    """The pipeline files that this change touches, and whether the ticket names each of them."""
    files = [path for path in cand["changed"].get(repo, ()) if path.startswith(PIPELINE)]
    named = [s for s in t["scope"] if s.startswith(f"{repo}/{PIPELINE}")] if files else []
    return files, bool(named) and all(scopes.matches(f"{repo}/{path}", named) for path in files)


def guarded(c, t, cand):
    """Whether this change would go out with the right for pipeline files. Then another agent has to find it fine first."""
    if pipeline(c, t["project"]) or t.get("release_request") or t.get("lane_source"):
        return False
    return any(all(touched(t, cand, repo)) and any(r.get("github_app") and _has_right(c, r) for r in ways)
               for repo, ways in _sends(c, t["project"]))


def right(c, r, t, cand):
    """What this change needs on top to be sent or merged through this connection: nothing for nearly all of them. It is asked
    for anew each time, so that an owner who turns it off stops what is under way."""
    import second_look

    files, named = touched(t, cand, r["repo"])
    if not files or not r.get("github_app"):
        return {}
    why = pipeline(c, t["project"]) or (
        "no_right" if not _has_right(c, r) else "not_named" if not named else
        "not_looked" if not guarded(c, t, cand) or second_look.missing(c, t) else None)
    if why:
        raise Error("pipeline_closed", next=f"This change touches {', '.join(files[:5])}. The factory may not send that: {WHY[why]}.")
    return dict(workflows="write")


def opened(c, project):
    """For start.show: whether it is allowed, and what is missing."""
    why = pipeline(c, project)
    lacks = [repo for repo, ways in _sends(c, project) if all(r.get("github_app") and not _has_right(c, r) for r in ways)]
    return dict(on=not why, **({"why": WHY[why]} if why else {}), closed=closed(c, project),
                **({"right_missing": lacks, "next": WHY["no_right"]} if lacks and not why else {}))


def head(c, r, ref, **how):
    row = invoke(c, r, "ls-remote", "--refs", r["url"], ref, **how)
    if not row:
        return ""
    sha, name = row.split()
    require(name == ref and re.fullmatch("[a-f0-9]{40,64}", sha), "git_ref")
    return sha


def observed_base(c, project, repo, base, *, behind=False):
    """A mirror alone cannot attest which remote supplied its current tip."""
    seen = c.get("git_observation", digest([project["id"], repo]), {})
    remote = c.get("git_remote", seen.get("remote", ""), {})
    require(remote and "fetch" in remote["actions"] and remote.get("enabled", True)
            and (remote["project"], remote["repo"]) == (project["id"], repo)
            and seen["remote_revision"] == remote["rev"] and seen["project_revision"] == project["rev"]
            and seen["ref"] == "refs/heads/" + project["branch"]
            and seen["pin"] == delivery.heads(project)[repo], "untracked_commit")
    # What was merged there since does not take away where this one began.
    require(base == seen["pin"] or behind and delivery.within(project["mirrors"][repo], base, seen["pin"]), "untracked_commit")
    return dict({k: seen[k] for k in ("remote", "remote_revision", "project_revision", "ref")}, pin=base)


def check_bases(c, remote, branch, candidate, upstream, *, behind=False):
    """`behind`: for a change that waits to be sent or merged, others may have merged something meanwhile. A pull request
    bears that as long as both still go together."""
    repo = remote["repo"]
    tip, base = head(c, remote, "refs/heads/" + branch), candidate["bases"][repo]
    if behind and tip != base:
        project = c.need("project", candidate["project"])
        mirror = project["mirrors"][repo]
        require(tip == delivery.heads(project)[repo] and delivery.within(mirror, base, tip), "stale_base", "fetch first")
        require(delivery.joined(mirror, tip, candidate["pins"][repo]) != "conflict", "rebase_required", "somebody changed the same lines")
    else:
        require(tip == base, "stale_base")
    for other, seen in upstream.items() if not behind else ():
        if other != repo:
            source = c.need("git_remote", seen["remote"])
            require(head(c, source, seen["ref"]) == seen["pin"], "stale_base")


AGAIN = ("The change was checked again after its push. Send it again with git.publish, with the same arguments as before. "
         "Then the push and the text of the pull request name the check that counts.")


def same_proof(proof, push):
    if proof["run"] != push["proof"]:
        raise Error("proof_required", next=AGAIN)


def check_pull_request(c, effect):
    """A confirmed push can precede the first PR send by an arbitrary interval."""
    remote = c.need("git_remote", effect["remote"])
    ident = digest([c.instance, remote["id"], remote["rev"], effect["ref"], effect["sha"]])
    require(ident == effect["id"] and "publish" in remote["actions"], "verified_publication_required")
    candidate = c.need("candidate", effect["candidate"])
    ticket, project, _, manifest, _, key = delivery.preflight(c, candidate, review=True)
    proof = c.need("proof", candidate["id"])
    require(proof["passed"] and proof["key"] == key and proof["verifier"] == c.instance, "proof_required")
    same_proof(proof, effect)
    require(head(c, remote, effect["ref"]) == effect["sha"], "stale_remote")
    check_bases(c, remote, project["branch"], candidate, manifest["reconciliation"].get("upstream", {}), behind=upstream.waiting(ticket))
    return ticket, remote["repo"]


def review_target(c, ticket, target):
    """Bind the review destination before any attempt spends its reservation."""
    import github_app
    import scopes

    require(isinstance(target, dict) and set(target) == {"remote", "revision", "route", "route_revision"}
            and type(target["revision"]) == type(target["route_revision"]) == int, "review_target")
    remote = c.need("git_remote", safe(target["remote"]))
    route = c.need("route", safe(target["route"]))
    require(ticket["scope"] and scopes.within(ticket["scope"], [remote["repo"] + "/**"])
            and not ticket.get("prd") and ticket["project"] == route["project"] == remote["project"]
            and remote["rev"] == target["revision"] and "publish" in remote["actions"]
            and route["rev"] == target["route_revision"] and "pr" in route["actions"]
            and route["enabled"] and route["provider"] == "github"
            and remote.get("github_app") == route.get("github_app") == route["id"] == remote["id"]
            and remote["url"].removesuffix(".git").endswith("/" + route["target"]), "review_target")
    app = github_app.binding(c, remote)
    source = github_app.repository(c.need("project", ticket["project"]), remote["repo"])
    require(app["repo"] == remote["repo"] and app["repository"] == route["target"] == source["repo"]
            and app["repository_id"] == source["id"] and app["branch"] == source["branch"]
            and "publish" in app["actions"], "review_target")
    return app


def review_plan(c, a, t, cand, proof, app, eid, body):
    """Pin this attempt and disclosure before the first possible remote write."""
    require(c.actor == c.role == "owner" and set(a) - {"approve", "previous"} ==
            {"id", "route", "candidate", "expected"}, "authority")
    require(t["state"] == "integrating" and t["candidate"] == cand["id"]
            and not proof.get("pending_prd") and proof["plan"].get("review_only"), "review_proof")
    submitted = t.get("review_submission")
    request = digest([c.instance, a["route"], "pr", eid])
    if submitted and submitted["proof"] != proof["run"]:
        # It was approved together with its proof, so another proof needs another approval.
        # Once a pull request may be out there, it cannot be taken back, and nothing is approved for a second time.
        if c.get("effect", request, dict(state="retry"))["state"] != "retry":
            raise Error("review_changed", next="The change was checked again after its pull request was approved and sent. "
                                               "Settle that pull request by hand.")
        submitted = None
    plan = dict(instance=c.instance, ticket=t["id"], revision=t["rev"] - int(bool(submitted)),
                attempt=t["attempt"], candidate=cand["id"], proof=proof["run"], target=t["review_target"],
                repository=app["repository"], repository_id=app["repository_id"], previous=a.get("previous", ""),
                head=cand["pins"][app["repo"]], base=cand["bases"][app["repo"]], disclosure=body,
                publication=eid, pull_request=request)
    plan["plan_sha256"] = digest(plan)
    require(not submitted or submitted == plan, "review_changed")
    return plan


def confirm_review(c, plan, push, pr):
    """Credit only a fresh, exact recipient witness. Keep a lost witness unscored."""
    import github_actions
    import work

    route = c.need("route", plan["target"]["route"])
    number = pr.get("number")
    require(push["id"] == plan["publication"] and push["state"] == "confirmed"
            and push["receipt"] == push["sha"] == plan["head"] and push["proof"] == plan["proof"]
            and push["candidate"] == plan["candidate"] and push["ticket"] == plan["ticket"]
            and pr["project"] == route["project"] and pr["revision"] == route["rev"]
            and pr["route"] == route["id"] and pr["action"] == "pr" and pr["id"] == plan["pull_request"]
            and pr["state"] == "delivered" and type(number) is int and number > 0
            and type(pr["receipt"]) is int and pr["fingerprint"] == digest(plan["disclosure"]), "review_evidence")
    ticket = c.need("ticket", plan["ticket"])
    require(ticket.get("review_submission") == plan and ticket["rev"] == plan["revision"] + 1, "review_changed")
    app = review_target(c, ticket, plan["target"])
    live = github_actions.pull(c, app, number)
    head, base = live["head"], live["base"]
    require(live["id"] == pr["receipt"] and live["state"] == "open" and live["draft"] is False
            and live["auto_merge"] is None and (head.get("repo") or {}).get("id") == app["repository_id"]
            and head["sha"] == plan["head"] and base["sha"] == plan["base"]
            and isinstance(live.get("body"), str), "review_request")
    sent = dict(head=head["ref"], base=base["ref"], title=live["title"], body=live["body"].replace("\r\n", "\n"))
    require(pr["precondition"] == digest(["/repos/" + route["target"] + "/pulls", sent]), "review_disclosure")
    check_pull_request(c, push)
    receipt = dict(plan, number=number, item=pr["receipt"])
    work.finish(c, work.current(c, ticket["id"]), "observing", "awaiting external review",
                hold=True, authorized=False, review_handoff=receipt)
    return receipt


def requested(c, p, push):
    """Whether a pull request was sent for this push, through any of the project's routes."""
    return any(c.get("effect", digest([c.instance, r["id"], "pr", push])) for r in c.all("route") if r["project"] == p["id"])


def pull_body(t, p, cand, proof, target):
    return dict(title=t["id"] + " " + t["title"], head=target[11:], base=p["branch"],
                body=canonical(delivery.disclosure(t, p, cand, proof)))


def fetch(c, r, p, **how):
    """Take in what was merged there. Only forward: what this copy has alone is never overwritten."""
    repo, ref = r["repo"], "refs/heads/" + p["branch"]
    base = delivery.heads(p)[repo]
    observed = head(c, r, ref, **how)
    require(observed, "missing_remote")
    invoke(c, r, "fetch", "--no-tags", "--no-recurse-submodules", r["url"], ref, **how)
    if how:
        require(c.get("git_remote", r["id"]) == r and c.need("project", p["id"]) == p, "stale_revision")
    require(invoke(c, r, "rev-parse", "FETCH_HEAD") == observed, "stale_remote")
    try:
        invoke(c, r, "merge-base", "--is-ancestor", base, observed)
    except Error as e:
        raise Error(e.code, e.message, next="The factory's copy has commits that the project's repository lacks, for example because a "
                    "change that landed here was squashed there. docs/factory-github.md says how to bring both together") from e
    if files := p.get("preserved_assets", {}).get(repo):
        import quality_assets

        quality_assets.verify(p["mirrors"][repo], observed, files, delivery.git)
    invoke(c, r, "update-ref", ref, observed, base)
    c.event("source.refresh", r["id"], dict(project=p["id"], repo=repo, prior=base, current=observed))
    result = c.call("ontology.index", dict(project=p["id"]))
    c.put("git_observation", digest([p["id"], repo]),
          dict(project=p["id"], repo=repo, project_revision=p["rev"], remote=r["id"],
               remote_revision=r["rev"], ref=ref, pin=observed))
    return result


def mark(c, r, ref, sha):
    return digest([c.instance, r["id"], r["rev"], ref, sha])


def pulls(c, route, ticket):
    """Every pull request from the branch of this ticket, as the code host has it now."""
    import signals

    branch = "agent/" + safe(ticket)
    rows = signals.http(c, route, f"/repos/{route['target']}/pulls?state=all&head={route['target'].split('/')[0]}:{branch}&per_page=100")
    require(isinstance(rows, list) and all(isinstance(x, dict) and type(x.get("number")) is int for x in rows), "invalid_page")
    found = []
    for x in rows:
        if x["head"]["ref"] != branch:
            continue
        sign = re.search(" mw-([a-f0-9]{64})", str(x.get("body")))
        found.append(dict(number=x["number"], receipt=x["id"], sha=x["head"]["sha"], open=x["state"] == "open", merged=bool(x.get("merged_at")),
                          commit=x.get("merge_commit_sha"), mark=sign[1] if sign else None))
    return found


def request(c, route, effect, args):
    """Open the pull request for a change that waited, or bring the text of the open one up to date.

    What the code host has counts. So a lost answer leads to no second one, and a change that was checked again stays in
    the pull request that people already look at."""
    import signals

    eid = digest([c.instance, route["id"], "pr", effect["id"]])
    found, old = pulls(c, route, effect["ticket"]), c.get("effect", eid)
    there = next((x for x in found if x["open"]), None) or next((x for x in found if x["sha"] == effect["sha"]), None)
    if not there:
        if old and old["state"] == "uncertain":
            c.put("effect", eid, dict(old, state="retry", after=0, reason="not_there"), old["rev"])
        return c.call("integrations.send", args)
    mine = c.get("effect", there["mark"] or "", {})
    if mine.get("action") == "pr" and mine["route"] == route["id"]:
        if mine["state"] != "delivered" or "number" not in mine:
            mine = c.put("effect", mine["id"], dict(mine, state="delivered", number=there["number"], receipt=there["receipt"]), mine["rev"])
        return signals.reword(c, route, mine, args["body"]) if there["open"] and mine["fingerprint"] != digest(args["body"]) else mine
    # Somebody else opened it for this branch. Its text is theirs.
    return old if old and old["state"] == "delivered" else c.put("effect", eid, dict(
        route=route["id"], revision=route["rev"], project=route["project"], state="delivered", action="pr", text="not ours",
        fingerprint=digest(args["body"]), number=there["number"], receipt=there["receipt"]))


def own(c, r, ref, sha):
    """Whether the factory itself put this commit on its own branch. Then nobody else's work is lost when it is replaced."""
    return bool(sha) and any(e["remote"] == r["id"] and e["ref"] == ref and e["state"] == "confirmed" and e["sha"] == sha
                             for e in c.all("git_effect"))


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
    if op == "git.disconnect":
        require(r["rev"] == a["expected"], "stale_revision")
        # An older version sees from the missing actions that this has ended.
        return c.put("git_remote", ident, dict({k: v for k, v in r.items() if k != "enabled"}, actions=[], ended=True))
    require(r["rev"] == a["expected"] and op.split(".")[1] in r["actions"], "denied")
    p = c.need("project", r["project"])
    repo = r["repo"]
    if op == "git.fetch":
        import follow

        result = fetch(c, r, p)
        follow.settle(c, p["id"])
        return result
    cand = c.need("candidate", a["candidate"])
    ticket = c.need("ticket", cand["ticket"])
    if done := ticket.get("review_handoff"):
        require(c.actor == c.role == "owner" and done["candidate"] == cand["id"]
                and done["target"]["remote"] == ident and a.get("route") == done["target"]["route"]
                and done["previous"] == a.get("previous", "") and done["plan_sha256"] == a.get("approve"),
                "review_approval")
        return dict(push=c.need("git_effect", done["publication"]), pull_request=c.need("effect", done["pull_request"]),
                    review_handoff=done)
    require(ticket.get("review_target") or "approve" not in a, "review_target")
    t, p2, _, manifest, _, key = delivery.preflight(c, cand, review=True)
    require(p2["id"] == p["id"] and repo in cand["changed"], "repository")
    if target_review := t.get("review_target"):
        app = review_target(c, t, target_review)
        require(ident == target_review["remote"] and a.get("route") == target_review["route"]
                and set(cand["changed"]) == {repo}, "review_target")
    behind, others = upstream.waiting(t), manifest["reconciliation"].get("upstream", {})
    if repo in others:
        require(others[repo]["remote"] == ident, "wrong_upstream")
    proof = delivery.report(c, cand["id"], key)
    target = "refs/heads/agent/" + safe(t["id"])
    # Check the disclosure and destination before exposing even a mature branch.
    if a.get("route"):
        from signals import clean
        route = c.need("route", a["route"])
        require(route.get("github_app") == r.get("github_app")
                and route["project"] == p["id"] and route["provider"] == "github"
                and route["enabled"] and "pr" in route["actions"]
                and r["url"].removesuffix(".git").endswith("/" + route["target"]), "route")
        body = pull_body(t, p, cand, proof, target)
        try:
            clean(body["body"], limit=5000)
            clean(t["id"] + " " + t["title"])
        except Error:
            if not upstream.waiting(t):
                raise
            # Nobody is there to choose other words. What does not fit or may not be shown stays in the factory.
            import signals
            body.update(title=t["id"] + " " + signals.heading(t["title"]),
                        body=canonical(dict(claims=[], ticket=t["id"], evidence=proof["run"], pins=cand["pins"], shortened=True)))
    prior = a.get("previous", "")
    require(not prior or re.fullmatch(r"[a-f0-9]{40,64}", prior), "expected_ref")
    expected = cand["pins"][repo]
    eid = mark(c, r, target, expected)
    effect = c.get("git_effect", eid)
    if target_review:
        plan = review_plan(c, a, t, cand, proof, app, eid, body)
        if "approve" not in a:
            return plan
        if a["approve"] != plan["plan_sha256"]:
            raise Error("review_approval", next="The approval is for another plan. Repeat the call without `approve` to see "
                                                "the plan as it is now, and have that one approved.")
        require(bool(effect) == bool(t.get("review_submission")), "effect_conflict")
        if not effect:
            check_bases(c, r, p["branch"], cand, others)
            require(head(c, r, target) == prior, "stale_remote")
        if t.get("review_submission") != plan:
            c.put("ticket", t["id"], dict(t, review_submission=plan), t["rev"])
    if effect:
        require(effect["prior"] == prior, "effect_conflict")
        if effect["proof"] != proof["run"]:  # The same commit, checked again. The record keeps both.
            if not a.get("route") and requested(c, p, eid):
                raise Error("route_required", next="A pull request was opened for this push. Name its `route` as well, "
                                                   "so that its text names the check that counts.")
            effect = c.put("git_effect", eid, dict(effect, proof=proof["run"],
                                                   earlier_proofs=[*effect.get("earlier_proofs", []), effect["proof"]]))
    else:
        right(c, r, t, cand)  # Before anything is written down that then never happens.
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
        check_bases(c, r, p["branch"], cand, others, behind=behind)
        delivery.guard(c, t["id"], cand["attempt"], waiting=behind)
        if prior and not (behind and own(c, r, target, prior)):
            invoke(c, r, "merge-base", "--is-ancestor", prior, expected)
        invoke(
            c,
            r,
            "push",
            "--porcelain",
            "--force-with-lease=" + target + ":" + prior,
            r["url"],
            expected + ":" + target,
            **({"rights": more} if (more := right(c, r, t, cand)) else {}),
        )
        require(head(c, r, target) == expected, "remote_reconciliation")
    if effect["state"] != "confirmed":
        effect = c.put("git_effect", eid, dict(effect, state="confirmed", receipt=expected))
    if a.get("route"):
        args = dict(route=a["route"], action="pr", key=eid, body=body)
        sent = c.get("effect", digest([c.instance, a["route"], "pr", eid]))
        if effect.get("earlier_proofs") and sent and sent["state"] != "retry" and not target_review:
            import signals
            result = dict(push=effect, pull_request=signals.reword(c, route, sent, body))
        elif behind:
            result = dict(push=effect, pull_request=request(c, route, effect, args))
            upstream.went(c, c.need("ticket", t["id"]), cand)
        else:
            result = dict(push=effect, pull_request=c.call("integrations.send", args))
        if target_review:
            c.commit()  # Preserve the recipient response even if the independent read fails.
            result["review_handoff"] = confirm_review(c, plan, effect, result["pull_request"])
        return result
    upstream.went(c, c.need("ticket", t["id"]), cand)
    return effect
