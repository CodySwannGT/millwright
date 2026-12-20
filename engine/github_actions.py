"""GitHub actions on an approved installation. Keep issue text and reviewer comments off the ledger."""

import re
from urllib.parse import quote

import delivery
import delivery_checks
import github_app
from core import Error, digest, require, safe
from signals import clean

OPS = {
    "github.issue": "Preview or apply an issue edit {id,number,changes:{title?,body?,state?},approve?}",
    "github.checks": "Inspect GitHub checks, statuses, reviews and base protection {id,number}",
    "github.observe": "Read PR timing metadata and optionally record local metrics {id,number,record?}",
    "github.merge": "Preview or merge a verified factory branch {id,number,method?,approve?}",
}


def get(c, app, path, permission):
    return github_app.api(c, app, "GET", path, {permission: "read"})


def pages(c, app, path, permission, field=None, *, limit=100, timeline=False):
    """Never base a decision on an incomplete or overlapping set of check results."""
    result = []
    total = None
    sep = "&" if "?" in path else "?"
    for page in range(1, limit+1):
        data = get(c, app, f"{path}{sep}per_page=100&page={page}", permission)
        if field:
            if total is None:
                total = data["total_count"]
            require(type(total) is int and total == data["total_count"], "github_incomplete")
            if field == "statuses":
                require(path == f"/commits/{data['sha']}/status", "github_check_head")
        items = data[field] if field else data
        require(isinstance(items, list) and len(items) <= 100, "github_page")
        result.extend(items)
        if len(items) < 100:
            require(not field or data["total_count"] == len(result), "github_incomplete")
            if field or (permission == "pull_requests" and not timeline):
                require(len({x["id"] for x in result}) == len(result), "github_incomplete")
            return result
    raise Error("page_budget")


def commit(sha):
    require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{40}", sha), "github_sha")
    return sha


def pull(c, app, number):
    pr = get(c, app, f"/pulls/{number}", "pull_requests")
    require(pr["number"] == number and pr["base"]["repo"]["id"] == app["repository_id"], "github_target")
    return pr


def checks(c, app, pr):
    head, base = commit(pr["head"]["sha"]), commit(pr["base"]["sha"])
    branch = quote(pr["base"]["ref"], safe="")
    target = get(c, app, "/branches/" + branch, "contents")
    require(target["name"] == pr["base"]["ref"] and target["commit"]["sha"] == base, "stale_base")
    runs = pages(c, app, f"/commits/{head}/check-runs?filter=latest", "checks", "check_runs")
    statuses = pages(c, app, f"/commits/{head}/status", "statuses", "statuses")
    reviews = pages(c, app, f"/pulls/{pr['number']}/reviews", "pull_requests")
    rules = pages(c, app, "/rules/branches/" + branch, "contents")
    classic = (target.get("protection") or {}).get("required_status_checks") or {}
    required = {(name, None) for name in classic.get("contexts") or []}
    required.update((x["context"], x.get("app_id")) for x in classic.get("checks") or [])
    minimum = 0
    for rule in rules:
        if rule["type"] == "required_status_checks":
            required.update((x["context"], x.get("integration_id"))
                            for x in rule["parameters"]["required_status_checks"])
        if rule["type"] == "pull_request":
            minimum = max(minimum, rule["parameters"].get("required_approving_review_count", 0))
    decisions = {}
    for review in reviews:
        if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            decisions[review["user"]["id"]] = review["state"]
    require(all(x["head_sha"] == head for x in runs), "github_check_head")
    names = {x["name"] for x in runs} | {x["context"] for x in statuses}
    sources = {(x["name"], (x.get("app") or {}).get("id")) for x in runs}
    # A named check from another App cannot stand in for an explicitly required integration.
    missing = sorted({name for name, source in required if name not in names or
                      (source not in (None, -1) and (name, source) not in sources)})
    blocked = [x["name"] for x in runs if x["status"] != "completed"
               or x["conclusion"] not in ("success", "neutral", "skipped")]
    blocked += [x["context"] for x in statuses if x["state"] != "success"]
    positive = any(x["conclusion"] == "success" for x in runs) or any(x["state"] == "success" for x in statuses)
    approvals = list(decisions.values()).count("APPROVED")
    ready = (pr["state"] == "open" and pr["draft"] is False and pr["merged"] is False
             and pr["mergeable"] is True and pr["mergeable_state"] == "clean" and target["protected"] is True
             and positive and not blocked and not missing and approvals >= minimum
             and "CHANGES_REQUESTED" not in decisions.values())
    # Bind the review to run identities too. A replaced green result requires fresh approval.
    evidence = digest([sorted((x["id"], x["name"], x["conclusion"]) for x in runs),
                       sorted((x["id"], x["context"], x["state"]) for x in statuses),
                       [(x["id"], x["state"]) for x in reviews], rules, target.get("protection")])
    return dict(number=pr["number"], repository=app["repository"], head=head, base=base,
                branch=pr["base"]["ref"], protected=target["protected"], mergeable_state=pr["mergeable_state"],
                checks=len(runs), statuses=len(statuses), approvals=approvals, required_approvals=minimum,
                changes_requested="CHANGES_REQUESTED" in decisions.values(), checks_sha256=evidence, ready=ready,
                missing=[clean(n) for n in missing], blocked=[clean(n) for n in blocked])


def observe(c, app, number, record):
    """An explicit observation cannot alter the PR, its reviews or its merge gate."""
    import metric_ci

    require(type(record) is bool, "github_arguments")
    pr = pull(c, app, number)
    sha = commit(pr["head"]["sha"])
    # Timeline entries include commits without event IDs. Validate the timing
    # transitions in the reducer instead of treating commit SHAs as review IDs.
    timeline = pages(c, app, f"/issues/{number}/timeline", "pull_requests", timeline=True, limit=5)
    reviews = pages(c, app, f"/pulls/{number}/reviews", "pull_requests", limit=5)
    jobs = pages(c, app, f"/commits/{sha}/check-runs?filter=latest", "checks", "check_runs", limit=5)
    again = pull(c, app, number)
    require(again["head"]["sha"] == sha and again["id"] == pr["id"]
            and again["updated_at"] == pr["updated_at"], "github_changed")
    events, info = metric_ci.review(app["project"], app["repository_id"], pr, timeline, reviews, jobs)
    complete = not info["incomplete"] and all(e["amount"] is not None for e in events)
    result = dict(info, recorded=False, complete=complete, events=len(events))
    if record:
        import metrics
        events=metrics.review_snapshot(c,app["project"],app["repository_id"],number,events)
        batches = [events[i:i+500] for i in range(0, len(events), 500)] or [[]]
        receipts = []
        for i, batch in enumerate(batches):
            receipts.append(c.call("metrics.record", dict(project=app["project"], source="github-review",
                feed="pr-{}-{}".format(app["repository_id"], number), events=batch,
                complete=complete and i == len(batches)-1)))
        result.update(recorded=True, receipts=receipts)
    return result


def published(c, app, pr):
    """Bind both branches to the same installation and recheck the exact verified candidate."""
    require(pr["head"]["repo"] and pr["head"]["repo"]["id"] == app["repository_id"]
            and pr["base"]["ref"] == app["branch"], "github_target")
    remote = c.need("git_remote", app["id"])
    require(remote.get("github_app") == app["id"] and remote.get("enabled")
            and remote["project"] == app["project"] and remote["repo"] == app["repo"]
            and remote["url"] == "https://github.com/" + app["repository"] + ".git"
            and "publish" in remote["actions"], "github_remote")
    head = pr["head"]["sha"]
    ref = "refs/heads/" + pr["head"]["ref"]
    eid = digest([c.instance, remote["id"], remote["rev"], ref, head])
    effect = c.need("git_effect", eid)
    candidate = c.need("candidate", effect["candidate"])
    require(effect.get("remote") == remote["id"] and effect["state"] == "confirmed"
            and ref == effect["ref"] == "refs/heads/agent/" + safe(effect["ticket"])
            and effect["ticket"] == candidate["ticket"] and candidate["project"] == app["project"]
            and head == effect["sha"] == effect["receipt"] == candidate["pins"][app["repo"]]
            and candidate["bases"][app["repo"]] == pr["base"]["sha"], "github_publication")
    proof = delivery.report(c, candidate["id"], delivery.preflight(c, candidate)[-1])
    require(proof["run"] == effect["proof"] and not proof.get("pending_prd"), "proof_required")
    return dict(ticket=effect["ticket"], proof=effect["proof"], publication=eid)


def issue(c, app, number):
    item = get(c, app, f"/issues/{number}", "issues")
    require(item["number"] == number and "pull_request" not in item
            and item["repository_url"] == "https://api.github.com/repos/" + app["repository"], "github_target")
    if app.get("label"):
        require(any(x["name"].casefold() == app["label"].casefold() for x in item["labels"]), "github_label")
    return item


def edit(item, changes):
    require(isinstance(changes, dict) and changes and set(changes) <= {"title", "body", "state"}
            and changes.get("state", "open") in ("open", "closed"), "github_changes")
    for field in ("title", "body"):
        if field in changes:
            value = changes[field]
            clean(value, limit=5000)
            require(not delivery_checks.SECRET.search(value.encode())
                    and not re.search(r"github_pat_|gh[osru]_", value), "sensitive")
            if field == "title":
                require(value.strip() and len(value) <= 500 and len(value.splitlines()) == 1, "github_title")
    require(any(item[k] != v for k, v in changes.items()), "unchanged")
    return dict(revision=item["updated_at"], before=digest([item[k] for k in ("title", "body", "state")]),
                state=changes.get("state", item["state"]), fields=sorted(changes), changes_sha256=digest(changes))


def reconcile(c, app, effect, changes):
    number = effect["number"]
    if effect["operation"] == "github.issue":
        item = issue(c, app, number)
        require(item["id"] == effect["item"] and all(item[k] == v for k, v in changes.items()),
                "github_uncertain")
        receipt = dict(revision=item["updated_at"], issue_state=item["state"])
    else:
        item = pull(c, app, number)
        require(item["id"] == effect["item"] and item["merged"] is True and item["state"] == "closed"
                and item["head"]["sha"] == effect["head"] and item["base"]["ref"] == app["branch"],
                "github_uncertain")
        receipt = dict(commit=commit(item["merge_commit_sha"]))
    return c.put("github_effect", effect["id"], dict(effect, state="confirmed", receipt=receipt))


def handle(c, op, a):
    require(c.role == c.actor == "owner" and op in OPS, "denied")
    action = {"github.issue": "issues", "github.checks": "checks", "github.observe": "checks", "github.merge": "merge"}[op]
    app = c.need("github_app", safe(a["id"]))
    require(app["enabled"] and action in app["actions"], "denied")
    extra = {"issues": {"changes", "approve"}, "checks": set(), "merge": {"method", "approve"}}[action]
    if op == "github.observe":
        extra = {"record"}
    number = a.get("number")
    require(set(a) <= {"id", "number"} | extra and type(number) is int and number > 0, "github_arguments")
    if op == "github.observe":
        return observe(c, app, number, a.get("record", False))
    if action == "checks":
        return checks(c, app, pull(c, app, number))

    changes, method = a.get("changes"), a.get("method", "merge")
    scope = dict(instance=c.instance, app=app["id"], revision=app["rev"], repository=app["repository"],
                 repository_id=app["repository_id"], operation=op, number=number)
    intent = digest([scope, changes, method])
    approval = a.get("approve")
    if approval is not None:
        require(isinstance(approval, str) and re.fullmatch("[a-f0-9]{64}", approval), "github_approval")
        prior = c.get("github_effect", approval)
        if prior:
            require(prior["intent"] == intent, "effect_conflict")
            return prior if prior["state"] == "confirmed" else reconcile(c, app, prior, changes)

    if action == "issues":
        item = issue(c, app, number)
        preview = edit(item, changes)
    else:
        require(method in ("merge", "squash", "rebase"), "github_method")
        item = pull(c, app, number)
        preview = checks(c, app, item)
        require(preview["ready"], "github_not_ready")
        preview.update(method=method, description_sha256=digest([item["title"], item.get("body")]),
                       **published(c, app, item))
    plan = dict(scope=scope, item=item["id"], action=preview)
    key = digest(plan)
    if approval is None:
        return dict(plan, plan_sha256=key)
    require(approval == key, "github_approval")
    # Commit intent before the first possible write. New requests after a lost
    # acknowledgement read back the target and never repeat the mutation.
    pending = dict(scope, item=item["id"], intent=intent, head=preview.get("head"), state="uncertain")
    effect = c.put("github_effect", key, pending, 0)
    c.commit()
    require(c.need("github_app", app["id"]) == app, "github_changed")
    if action == "issues":
        fresh = issue(c, app, number)
        require(fresh["id"] == item["id"] and edit(fresh, changes) == preview, "github_changed")
        github_app.api(c, app, "PATCH", f"/issues/{number}", {"issues": "write"}, changes)
    else:
        fresh = pull(c, app, number)
        require(fresh["id"] == item["id"] and fresh["state"] == "open" and fresh["draft"] is False
                and preview["description_sha256"] == digest([fresh["title"], fresh.get("body")])
                and fresh["mergeable"] is True and fresh["mergeable_state"] == "clean"
                and fresh["head"]["sha"] == preview["head"] and fresh["base"]["sha"] == preview["base"],
                "github_changed")
        published(c, app, fresh)
        github_app.api(c, app, "PUT", f"/pulls/{number}/merge", {"contents": "write"},
                       dict(sha=preview["head"], merge_method=method))
    return reconcile(c, app, effect, changes)
