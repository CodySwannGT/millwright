"""GitHub actions on an approved installation. Keep issue text and reviewer comments off the ledger."""

import re
from urllib.parse import quote

import delivery
import delivery_checks
import github_app
from core import Error, digest, require, safe
from signals import clean
from operations import GITHUB_ACTIONS as OPS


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


def reported_name(name):
    try:
        return clean(name)
    except Error:
        return "[redacted check " + digest(name)[:12] + "]"


def check_evidence(app, required, runs, statuses):
    """Separate a result GitHub accepts from a successful run of the intended check."""
    by_source = {}
    green = {x["context"] for x in statuses if x["state"] == "success"}
    successful = set()
    for job in runs:
        source = (job.get("app") or {}).get("id")
        require(source is None or type(source) is int and source > 0, "github_check_source")
        key = (job["name"], source)
        ok = job["status"] == "completed" and job["conclusion"] == "success"
        by_source.setdefault(key, []).append(ok)
        if ok:
            successful.add(key)
            green.add(key[0])
    # If GitHub requires specific checks, an unrelated successful job is not evidence for them.
    # Classic protection duplicates some app-bound names as unqualified contexts.
    pinned = {(name, source) for name, source in required if source not in (None, -1)}
    unqualified = {name for name, _ in required} - {name for name, _ in pinned}
    positive = bool((successful & pinned) or (green & unqualified)) if required else bool(green)
    # A pinned result must be unambiguous. Same-name statuses and other apps cannot fill it.
    policy = github_app.required_success(app.get("required_success", {}))
    unproven = [name for name, source in policy.items() if by_source.get((name, source)) != [True]]

    def reported(outcome):
        return sorted({reported_name(x["name"]) for x in runs if x["conclusion"] == outcome})

    return dict(positive=positive, required_success=policy, unproven=sorted(unproven),
                skipped=reported("skipped"), neutral=reported("neutral"))


def job_proof(c, app, head, run, steps):
    """Resolve only a GitHub job in this binding. Never request a provider-supplied URL."""
    repo = app["repository"]
    url = run.get("details_url")
    matched = isinstance(url, str) and re.fullmatch(
        r"https://github[.]com/" + re.escape(repo) + r"/actions/runs/([1-9][0-9]{0,18})/job/([1-9][0-9]{0,18})", url)
    if not (matched and run["app"].get("slug") == "github-actions" and
            type(run["id"]) is int and run["id"] > 0 and run["head_sha"] == head):
        return None
    workflow, ident = map(int, matched.groups())
    job = get(c, app, f"/actions/jobs/{ident}", "actions")
    if not (isinstance(job, dict) and type(job.get("id")) is int and job["id"] == ident
            and type(job.get("run_id")) is int and job["run_id"] == workflow
            and type(job.get("run_attempt")) is int and job["run_attempt"] > 0
            and job.get("name") == run["name"] and job.get("html_url") == url
            and job.get("check_run_url") == f"https://api.github.com/repos/{repo}/check-runs/{run['id']}"
            and job.get("head_sha") == head and job.get("status") == "completed"
            and job.get("conclusion") == "success" and isinstance(job.get("steps"), list)):
        return None
    # Ignore unrelated steps and all free-form output. A duplicated number or
    # required name makes the result ambiguous, even when both entries are green.
    found, numbers = {}, set()
    for item in job["steps"]:
        if not (isinstance(item, dict) and type(item.get("number")) is int
                and item["number"] > 0 and item["number"] not in numbers):
            return None
        numbers.add(item["number"])
        name = item.get("name")
        if name in steps:
            if name in found or item.get("status") != "completed" or item.get("conclusion") != "success":
                return None
            found[name] = item["number"]
    if len(found) != len(steps):
        return None
    return dict(check=run["id"], job=ident, run=workflow, attempt=job["run_attempt"], numbers=found)


def check_steps(c, app, head, runs, facts):
    policy = github_app.required_steps(app.get("required_steps", {}), facts["required_success"])
    if not policy:
        return
    proofs = {}
    for name, steps in policy.items():
        if name in facts["unproven"]:
            continue
        source = facts["required_success"][name]
        run, = (r for r in runs if r["name"] == name and (r.get("app") or {}).get("id") == source)
        proof = job_proof(c, app, head, run, steps)
        if proof is None:
            facts["unproven"].append(name)
        else:
            proofs[name] = proof
    facts.update(required_steps=policy, step_proofs=proofs, unproven=sorted(facts["unproven"]))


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
    facts = check_evidence(app, required, runs, statuses)
    check_steps(c, app, head, runs, facts)
    approvals = list(decisions.values()).count("APPROVED")
    ready = (pr["state"] == "open" and pr["draft"] is False and pr["merged"] is False
             and pr["mergeable"] is True and pr["mergeable_state"] == "clean" and target["protected"] is True
             and facts["positive"] and not facts["unproven"] and not blocked and not missing and approvals >= minimum
             and "CHANGES_REQUESTED" not in decisions.values())
    # Bind the review to run identities too. A replaced green result requires fresh approval.
    evidence = digest([sorted((x["id"], x["name"], x["status"], x["conclusion"],
                               (x.get("app") or {}).get("id")) for x in runs),
                       sorted((x["id"], x["context"], x["state"]) for x in statuses),
                       [(x["id"], x["state"]) for x in reviews], rules, target.get("protection"), facts["required_success"]])
    if "step_proofs" in facts:
        evidence = digest([evidence, facts["required_steps"], facts["step_proofs"]])
    return dict(number=pr["number"], repository=app["repository"], head=head, base=base,
                branch=pr["base"]["ref"], protected=target["protected"], mergeable_state=pr["mergeable_state"],
                checks=len(runs), statuses=len(statuses), approvals=approvals, required_approvals=minimum,
                changes_requested="CHANGES_REQUESTED" in decisions.values(), checks_sha256=evidence, ready=ready,
                missing=[reported_name(n) for n in missing], blocked=[reported_name(n) for n in blocked], **facts)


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


def published(c, app, pr, baseline=None):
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
    ticket, project, _, manifest, _, key = delivery.preflight(c, candidate, review=baseline is not None)
    require(not ticket.get("review_target"), "git_review_only")
    proof = delivery.report(c, candidate["id"], key)
    require(not proof.get("pending_prd"), "proof_required")
    import code_review
    import publication

    publication.same_proof(proof, effect)
    rights = publication.right(c, remote, ticket, candidate)

    verified = dict(ticket=effect["ticket"], proof=effect["proof"], publication=eid,
                    **code_review.gate(c, project, candidate))
    if ticket["state"] == "integrating" and ticket.get("candidate") == candidate["id"]:
        verified["handoff"] = dict(attempt=candidate["attempt"], candidate=candidate["id"],
                                   acceptance=manifest["acceptance"], ticket=ticket["id"])
    if baseline is not None:
        import delivery_baseline

        verified["upstream"] = delivery_baseline.for_merge(c, project, candidate, manifest, remote, baseline)
    if rights:
        verified["pipeline"] = publication.touched(ticket, candidate, app["repo"])[0]  # Whoever approves the merge sees them.
    return verified


def issue(c, app, number):
    item = get(c, app, f"/issues/{number}", "issues")
    require(isinstance(item, dict) and type(item.get("number")) is int and item["number"] == number
            and "pull_request" not in item
            and item.get("repository_url") == "https://api.github.com/repos/" + app["repository"], "github_target")
    if app.get("label"):
        require(isinstance(item.get("labels"), list)
                and all(isinstance(x, dict) and isinstance(x.get("name"), str) for x in item["labels"])
                and any(x["name"].casefold() == app["label"].casefold() for x in item["labels"]), "github_label")
    return item


def public_text(value):
    clean(value, limit=5000)
    require(not delivery_checks.SECRET.search(value.encode())
            and not re.search(r"github_pat_|gh[osru]_", value), "sensitive")


def edit(item, changes):
    require(isinstance(changes, dict) and changes and set(changes) <= {"title", "body", "state"}
            and changes.get("state", "open") in ("open", "closed"), "github_changes")
    for field in ("title", "body"):
        if field in changes:
            value = changes[field]
            public_text(value)
            if field == "title":
                require(value.strip() and len(value) <= 500 and len(value.splitlines()) == 1, "github_title")
    require(any(item[k] != v for k, v in changes.items()), "unchanged")
    return dict(revision=item["updated_at"], before=digest([item[k] for k in ("title", "body", "state")]),
                state=changes.get("state", item["state"]), fields=sorted(changes), changes_sha256=digest(changes))


def comment_view(c, app, number, marker):
    item = issue(c, app, number)
    require(type(item.get("id")) is int and item["id"] > 0 and type(item["number"]) is int, "github_target")
    rows = pages(c, app, f"/issues/{number}/comments", "issues")
    require(type(item.get("comments")) is int and item["comments"] == len(rows)
            and all(isinstance(r, dict) and type(r.get("id")) is int and r["id"] > 0
                    and isinstance(r.get("body"), str) for r in rows)
            and len(rows) == len({r["id"] for r in rows}), "github_incomplete")
    matches = [r for r in rows if marker in r["body"]]
    return item, matches


def comment(c, app, args, scope):
    """One append per repository event. A missing response permits only readback."""
    require(set(args) - {"approve"} == {"id", "number", "key", "body"}, "github_arguments")
    text, number = args["body"], scope["number"]
    public_text(text)
    require(text.strip() and "\r" not in text and "mw-comment-" not in text, "github_arguments")
    key = digest(["github.comment", app["repository_id"], safe(args["key"])])
    marker = "mw-comment-" + key
    payload = dict(body=text + "\n\n" + marker)
    intent = digest([scope, payload])
    prior = c.get("github_effect", key)
    approval = args.get("approve")
    if prior:
        require(prior["intent"] == intent, "effect_conflict")
        require(approval is None or approval == prior["approval"], "github_approval")
        if prior["state"] == "confirmed" or approval is None:
            return prior
    else:
        def plan():
            item, matches = comment_view(c, app, number, marker)
            require(not matches, "github_existing_comment")
            require(item["state"] == "open" and item["locked"] is False, "github_closed")
            return dict(scope=scope, item=item["id"], key=key, body_sha256=digest(text),
                        before=digest([item[k] for k in ("title", "body", "updated_at", "comments")]))

        preview = plan()
        if approval is None:
            return dict(preview, plan_sha256=digest(preview))
        require(approval == digest(preview), "github_approval")
        prior = c.put("github_effect", key, dict(scope, item=preview["item"], intent=intent,
                      approval=approval, state="uncertain"), 0)
        def checkpoint(effect):
            c.commit()
            require(c.need("github_app", app["id"]) == app and c.need("github_effect", key) == effect,
                    "github_changed")

        checkpoint(prior)
        require(plan() == preview, "github_changed")
        reply = github_app.api(c, app, "POST", f"/issues/{number}/comments", {"issues": "write"}, payload)
        # A transport error leaves no acknowledgement. A returned but malformed
        # receipt is conflicting evidence, never equivalent to a lost reply.
        received = reply.get("id") if isinstance(reply, dict) else None
        acknowledged = received if type(received) is int and received > 0 else None
        prior = c.put("github_effect", key, dict(prior, acknowledged=acknowledged), prior["rev"])
        checkpoint(prior)

    return confirm_comment(c, app, prior, payload)


def confirm_comment(c, app, prior, payload):
    key, number = prior["id"], prior["number"]
    item, matches = comment_view(c, app, number, "mw-comment-" + key)
    require(item["id"] == prior["item"] and len(matches) == 1, "github_uncertain")
    row, = matches
    actor = row.get("performed_via_github_app")
    user = row.get("user")
    require(row["body"] == payload["body"]
            and ("acknowledged" not in prior or row["id"] == prior["acknowledged"])
            and row.get("issue_url") == item["repository_url"] + "/issues/" + str(number)
            and isinstance(actor, dict) and type(actor.get("id")) is int and actor["id"] > 0
            and actor["id"] == app["github"]["app_id"]
            and isinstance(user, dict) and user.get("type") == "Bot", "github_uncertain")
    return c.put("github_effect", key, dict(prior, state="confirmed", receipt=dict(comment=row["id"])), prior["rev"])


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
        if handoff := effect.get("handoff"):
            import work

            # A late provider reply cannot settle a replacement attempt.
            ticket = c.need("ticket", handoff["ticket"])
            if (ticket.get("attempt") == handoff["attempt"] and ticket.get("candidate") == handoff["candidate"]
                    and ticket["state"] == "integrating"):
                work.finish(c, c.need("attempt", handoff["attempt"]), "observing", "external merge confirmed",
                            external_merge=effect["id"])
    return c.put("github_effect", effect["id"], dict(effect, state="confirmed", receipt=receipt))


def delivered(c, app, args):
    """Tie owner-observed production evidence to the exact GitHub merge. Never issue a release."""
    import ticket_refinement
    import work

    require(set(args) == {"id", "number", "merge", "service", "proof"}
            and all(isinstance(args[k], str) and re.fullmatch("[0-9a-f]{64}", args[k])
                    for k in ("merge", "proof")), "github_arguments")
    effect = c.need("github_effect", args["merge"])
    require(effect["operation"] == "github.merge" and effect["state"] == "confirmed"
            and effect["app"] == app["id"] and effect["repository_id"] == app["repository_id"]
            and effect["number"] == args["number"] and effect.get("handoff"), "github_publication")
    handoff = effect["handoff"]
    ticket = c.need("ticket", handoff["ticket"])
    sha, service = effect["receipt"]["commit"], safe(args["service"])
    receipt = dict(merge=effect["id"], commit=sha, service=service, proof=args["proof"])
    if ticket.get("external_delivery") == receipt and ticket["state"] == "completed":
        return receipt
    require(ticket["project"] == app["project"] and ticket.get("external_merge") == effect["id"]
            and ticket["state"] == "observing" and not ticket["attempt"] and not ticket.get("hold")
            and not ticket.get("dispute") and ticket["candidate"] == handoff["candidate"]
            and ticket_refinement.fingerprint(ticket) == handoff["acceptance"], "github_publication")
    row = c.get("metric_rollout", digest([app["project"], service, sha]), {})
    witness = row.get("input", {})
    require(row.get("proof") == args["proof"] == witness.get("proof") and witness.get("failed") is False
            and witness.get("environment") == "production" and witness.get("deployment") == sha
            and witness["deployed"] >= effect["submitted"], "delivery_evidence")
    work.transition(c, ticket, "completed", "external production observed", external_delivery=receipt)
    return receipt


def handle(c, op, a):
    require(c.role == c.actor == "owner" and op in OPS, "denied")
    action = {"github.report": "reports", "github.reports": "reports", "github.issue": "issues",
              "github.comment": "issues", "github.checks": "checks", "github.observe": "checks",
              "github.attempt": "attempts", "github.merge": "merge", "github.delivery": "merge"}[op]
    app = c.need("github_app", safe(a["id"]))
    require(app["enabled"] and action in app["actions"], "denied")
    if action == "attempts":
        import github_attempt
        return github_attempt.observe(c, app, a)
    if action == "reports":
        import github_reports
        return (github_reports.report if op == "github.report" else github_reports.pending)(c, app, a)
    if op == "github.delivery":
        require(type(a.get("number")) is int and a["number"] > 0, "github_arguments")
        return delivered(c, app, a)
    extra = {"issues": {"changes", "approve"}, "checks": set(), "merge": {"method", "approve", "baseline"}}[action]
    if op == "github.comment":
        extra = {"key", "body", "approve"}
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
    if op == "github.comment":
        return comment(c, app, a, scope)
    baseline = a.get("baseline")
    if "baseline" in a:
        require(isinstance(baseline, str) and re.fullmatch("[0-9a-f]{32}", baseline), "upstream_baseline")
        scope["baseline"] = baseline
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
                       **published(c, app, item, baseline))
    plan = dict(scope=scope, item=item["id"], action=preview)
    key = digest(plan)
    if approval is None:
        return dict(plan, plan_sha256=key)
    require(approval == key, "github_approval")
    # Commit intent before the first possible write. New requests after a lost
    # acknowledgement read back the target and never repeat the mutation.
    pending = dict(scope, item=item["id"], intent=intent, head=preview.get("head"), state="uncertain")
    if baseline is not None:
        pending["upstream"] = preview["upstream"]
    if "handoff" in preview:
        from core import now

        pending.update(handoff=preview["handoff"], submitted=now())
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
        verified = published(c, app, fresh, baseline)
        require(all(preview[k] == v for k, v in verified.items()), "github_changed")
        # A successful check or one of its steps can be replaced without a new commit.
        if baseline is not None or preview["required_success"]:
            require(all(preview[k] == v for k, v in checks(c, app, fresh).items()), "github_changed")
        github_app.api(c, app, "PUT", f"/pulls/{number}/merge",
                       {"contents": "write", **({"workflows": "write"} if verified.get("pipeline") else {})},
                       dict(sha=preview["head"], merge_method=method))
    return reconcile(c, app, effect, changes)
