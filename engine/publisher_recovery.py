"""Read existing publication outcomes after a restore. No provider writes or new approvals."""

import json

from core import digest, require, safe


def historical(c, kind, ident, matches):
    # Older snapshots identify the binding by revision or by a digest that
    # includes it. A reconnected binding need not have the original revision.
    rows = c.db.execute("select data from events where kind=? and id=? order by seq", (kind, ident))
    records = (json.loads(row["data"])["body"] for row in rows)
    selected = [r for r in records if "rev" in r and matches(r["rev"])]
    require(len(selected) == 1, "publication_history")
    return selected[0]


def git(c, effect, args):
    import publication

    require(not args, "publication_arguments")
    remote, ref, sha = effect["remote"], effect["ref"], effect["sha"]
    current = c.need("git_remote", remote)
    require(current.get("enabled", True) and "fetch" in current["actions"], "publication_disabled")
    prior = historical(c, "git_remote", remote,
                       lambda rev: digest([c.instance, remote, rev, ref, sha]) == effect["id"])
    require("publish" in prior["actions"] and all(current.get(k) == prior.get(k) for k in
            ("project", "repo", "url", "github_app")), "publication_target")
    if effect["state"] == "confirmed":
        return effect
    require(effect["state"] == "pending" and ref == "refs/heads/agent/" + safe(effect["ticket"]),
            "publication_target")
    require(publication.head(c, current, ref) == sha, "remote_reconciliation")
    return c.put("git_effect", effect["id"], dict(effect, state="confirmed", receipt=sha), effect["rev"])


def github(c, effect, args):
    import github_actions

    operation = effect["operation"]
    require(operation in ("github.issue", "github.comment", "github.merge"), "publication_operation")
    app = c.need("github_app", effect["app"])
    action = "merge" if operation == "github.merge" else "issues"
    reader = "checks" if operation == "github.merge" else "sync"
    require(app["enabled"] and reader in app["actions"], "publication_disabled")
    prior = historical(c, "github_app", effect["app"], lambda rev: rev == effect["revision"])
    require(effect["instance"] == c.instance and type(app["repository_id"]) is int
            and effect["repository_id"] == app["repository_id"]
            and effect["repository"] == app["repository"] and action in prior["actions"]
            and all(app[k] == prior[k] for k in ("project", "repo", "branch", "repository", "repository_id"))
            and all(type(app.get("github", {}).get(k)) is int and type(prior.get("github", {}).get(k)) is int
                    and app["github"][k] == prior["github"][k] for k in ("app_id", "installation_id")),
            "publication_target")
    require(effect["state"] in ("confirmed", "uncertain"), "publication_operation")
    fields = ("instance", "app", "revision", "repository", "repository_id", "operation", "number", "baseline")
    scope = {k: effect[k] for k in fields if k in effect}
    if operation == "github.comment":
        require(set(args) == {"body"} and isinstance(args["body"], str), "publication_arguments")
        payload = dict(body=args["body"] + "\n\nmw-comment-" + effect["id"])
        require(digest([scope, payload]) == effect["intent"], "effect_conflict")
        if effect["state"] == "confirmed":
            return effect
        return github_actions.confirm_comment(c, app, effect, payload)
    require((operation == "github.issue" and set(args) == {"changes"})
            or (operation == "github.merge" and set(args) <= {"method"}), "publication_arguments")
    changes = args.get("changes")
    require(digest([scope, changes, args.get("method", "merge")]) == effect["intent"], "effect_conflict")
    if effect["state"] == "confirmed":
        return effect
    return github_actions.reconcile(c, app, effect, changes)


def readback(c, a):
    require(c.role == c.actor == "owner", "denied")
    kind = a["kind"]
    require(kind in ("git_effect", "github_effect"), "publication_operation")
    effect = c.need(kind, safe(a["effect"]))
    arguments = {k: v for k, v in a.items() if k not in ("kind", "effect")}
    return (git if kind == "git_effect" else github)(c, effect, arguments)
