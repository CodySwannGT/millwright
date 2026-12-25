"""One approved issue or comment per incident, including after controller rollback."""

import re

from core import Error, digest, require, safe
import github_actions as actions
import github_app
import report_writer


def positive(value):
    return type(value) is int and value > 0


def issues(c, app, state):
    rows = actions.pages(c, app, f"/issues?state={state}&sort=created&direction=asc", "issues")
    require(all(isinstance(r, dict) and positive(r.get("id")) and positive(r.get("number"))
                and r.get("repository_url") == github_app.ORIGIN + "/repos/" + app["repository"]
                and r.get("state") in ("open", "closed") and (state == "all" or r["state"] == state)
                and isinstance(r.get("title"), str)
                and (r.get("body") is None or isinstance(r["body"], str)) for r in rows)
            and len({r["id"] for r in rows}) == len({r["number"] for r in rows}) == len(rows),
            "github_incomplete")
    return [r for r in rows if "pull_request" not in r]


def labels(app, values):
    require(isinstance(values, list) and len(values) <= 20, "github_labels")
    unique = {}
    for value in values:
        actions.public_text(value)
        require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_ .:-]{0,49}", value)
                and value.strip() == value and value.casefold() not in unique, "github_labels")
        unique[value.casefold()] = value
    if app.get("label"):
        unique[app["label"].casefold()] = app["label"]
    return [unique[name] for name in sorted(unique)]


def plan(c, app, scope, payload, marker, previous):
    title = payload["title"]
    rows = issues(c, app, "open")
    opened = [r for r in rows if r["title"] == title]
    require(len(opened) <= 1, "github_ambiguous")
    # Ordinary appends need only the active set and the complete target thread. Before
    # creating or changing threads, reconcile closures against the full history.
    if not opened or previous and previous["issue"] != opened[0]["id"]:
        rows = issues(c, app, "all")
        require([(r["id"], r["number"]) for r in rows if r["state"] == "open" and r["title"] == title]
                == [(r["id"], r["number"]) for r in opened], "github_incomplete")
        if previous:
            require(any(r["id"] == previous["issue"] and r["number"] == previous["number"]
                        and r["title"] == title and r["state"] == "closed" for r in rows), "github_uncertain")
    elif previous:
        require(previous["number"] == opened[0]["number"], "github_uncertain")
    require(not any(marker in (r.get("body") or "") for r in rows), "github_existing_report")
    preview = dict(scope=scope, title_sha256=digest(title), event_sha256=digest(payload))
    if not opened:
        wanted = payload["labels"]
        if wanted:
            known = actions.pages(c, app, "/labels", "issues")
            require(all(isinstance(r, dict) and positive(r.get("id")) and isinstance(r.get("name"), str)
                        for r in known), "github_labels")
            pins = {r["name"].casefold(): r["id"] for r in known}
            require(len(pins) == len(set(pins.values())) == len(known)
                    and all(x.casefold() in pins for x in wanted), "github_labels")
            preview["label_ids"] = [pins[x.casefold()] for x in wanted]
        return dict(preview, action="create")
    item, matches = actions.comment_view(c, app, opened[0]["number"], marker)
    require(not matches, "github_existing_report")
    require(item["id"] == opened[0]["id"] and item["title"] == title and item["state"] == "open"
            and item.get("locked") is False, "github_changed")
    return dict(preview, action="append", number=item["number"], issue=item["id"],
                before=digest([item[k] for k in ("body", "updated_at", "comments")]))


def receipt(c, app, prior, payload, marker):
    if prior["action"] == "create":
        rows = [r for r in issues(c, app, "all") if marker in (r.get("body") or "")]
        require(len(rows) == 1, "github_uncertain")
        item = row = actions.issue(c, app, rows[0]["number"])
        require(item["id"] == rows[0]["id"] and item["title"] == payload["title"]
                and isinstance(item.get("labels"), list) and len(item["labels"]) == len(payload["labels"])
                and all(isinstance(x, dict) and positive(x.get("id"))
                        and isinstance(x.get("name"), str) for x in item["labels"])
                and sorted((x["name"].casefold(), x["id"]) for x in item["labels"]) ==
                    list(zip((x.casefold() for x in payload["labels"]), prior["label_ids"])), "github_uncertain")
        result = dict(issue=item["id"], number=item["number"])
    else:
        item, matches = actions.comment_view(c, app, prior["number"], marker)
        require(item["id"] == prior["issue"] and len(matches) == 1, "github_uncertain")
        row, = matches
        require(row.get("issue_url") == item["repository_url"] + "/issues/" + str(item["number"]),
                "github_uncertain")
        result = dict(issue=item["id"], number=item["number"], comment=row["id"])
    actor, user = row.get("performed_via_github_app"), row.get("user")
    require(positive(item["id"]) and positive(item["number"]) and row["body"] == payload["body"]
            and isinstance(actor, dict) and positive(actor.get("id")) and actor["id"] == app["github"]["app_id"]
            and isinstance(user, dict) and user.get("type") == "Bot"
            and ("acknowledged" not in prior or prior["acknowledged"] == result), "github_uncertain")
    return result


def acknowledgment(reply, prior):
    if not isinstance(reply, dict) or not positive(reply.get("id")):
        return None
    if prior["action"] == "create":
        if positive(reply.get("number")):
            return dict(issue=reply["id"], number=reply["number"])
        return None
    return dict(issue=prior["issue"], number=prior["number"], comment=reply["id"])


def authority(c, app):
    # Restore disables routes even if the snapshot still knows the previous App.
    require(c.need("github_app", app["id"]) == app, "github_changed")
    route = c.need("route", app["id"])
    require(github_app.binding(c, route) == app and "sync" in route["actions"], "github_disabled")
    owner = c.need("report_writer", str(app["repository_id"]))["owner"]
    require(owner == report_writer.location(c, app)[1], "report_writer_conflict")
    return owner


def pending(c, app, a):
    require(set(a) == {"id"}, "github_arguments")
    authority(c, app)
    with report_writer.journal(c, app) as (state, _):
        result = dict(pending=[], confirmed=0)
        for event in state.values():
            if event["state"] == "confirmed":
                result["confirmed"] += 1
                continue
            item = dict(key=event["key"], topic=event["topic"], action=event["action"], number=event.get("number"))
            if event["state"] == "withheld":
                result.setdefault("withheld", []).append(dict(item, reason=event["reason"]))
            else:
                result["pending"].append(item)
        return result


def observation(a):
    """Keep job names, workflow paths and provider metadata out of the writer journal."""
    if "observed_attempt" not in a:
        return None
    import github_attempt

    data = a["observed_attempt"]
    require(isinstance(data, dict) and set(data) == {"query", "evidence_sha256"}
            and isinstance(data["evidence_sha256"], str) and re.fullmatch("[0-9a-f]{64}", data["evidence_sha256"])
            and isinstance(data["query"], dict), "github_arguments")
    github_attempt.arguments(data["query"])
    safe(data["query"]["id"])
    return data


def recheck_attempt(c, app, observed):
    query = observed["query"]
    observer = c.need("github_app", query["id"])
    fields = ("project", "repo", "repository", "repository_id", "branch")
    require(all(app.get(k) and observer.get(k) == app[k] for k in fields), "github_attempt_target")
    # Use the observer's own grants, including when the writer can only access Issues.
    facts = c.call("github.attempt", query)
    require(facts["evidence_sha256"] == observed["evidence_sha256"], "github_attempt_changed")


def report(c, app, a):
    require(set(a) - {"approve", "labels", "observed_attempt"} == {"id", "key", "title", "body"}, "github_arguments")
    observed = observation(a)
    key = digest(["github.report", app["repository_id"], safe(a["key"])])
    title, text, approval = a["title"], a["body"], a.get("approve")
    for value in (title, text):
        actions.public_text(value)
        require(value.strip() and "\r" not in value and "mw-report-" not in value, "github_arguments")
    require(len(title) <= 250 and title.strip() == title and len(title.splitlines()) == 1, "github_title")
    marker = "mw-report-" + key
    payload = dict(title=title, body=text + "\n\n" + marker, labels=labels(app, a.get("labels", [])))
    owner = authority(c, app)
    scope = dict(instance=c.instance, app=app["id"], revision=app["rev"], repository=app["repository"],
                 repository_id=app["repository_id"], operation="github.report", key=key)
    intent = digest([owner, payload])
    if observed:
        scope["observed_attempt"] = digest(observed)
        intent = digest([intent, observed["query"]])
    topic = digest(title)
    with report_writer.journal(c, app) as (state, append):
        prior = state.get(key)
        local = c.get("github_effect", key)

        def record(row):
            append(row)
            return c.put("github_effect", key, row)

        retry = prior is not None and prior["state"] == "withheld"
        if prior:
            require(prior["intent"] == intent, "effect_conflict")
        if prior and not retry:
            require(prior.get("observed_attempt") == scope.get("observed_attempt"), "effect_conflict")
            require(approval is None or approval == prior["approval"], "github_approval")
            # Reconciliation can only read the receiver. A disconnected observer must not block it.
            if prior["state"] == "confirmed" or approval is None:
                return prior
        else:
            if retry:
                require(observed is not None, "effect_conflict")
                scope["retry_after"] = prior["approval"]
            else:
                require(not local, "report_history")
            previous = None
            for event in state.values():
                if event["topic"] == topic and event["state"] != "withheld":
                    require(event["state"] == "confirmed", "github_uncertain")
                    previous = event["receipt"]
            if observed:
                recheck_attempt(c, app, observed)
            preview = plan(c, app, scope, payload, marker, previous)
            if approval is None:
                return dict(preview, plan_sha256=digest(preview))
            require(approval == digest(preview), "github_approval")
            prior = dict(scope, intent=intent, topic=topic, action=preview["action"],
                         approval=approval, state="uncertain")
            if prior["action"] == "append":
                prior.update(number=preview["number"], issue=preview["issue"])
            else:
                prior["label_ids"] = preview.get("label_ids", [])
            saved = record(prior)
            c.commit()
            require(authority(c, app) == owner and c.need("github_effect", key) == saved, "github_changed")
            require(preview == plan(c, app, scope, payload, marker, previous), "github_changed")
            if observed:
                # The intent is durable but no write has been attempted. Only a failed
                # read here can establish that a new preview is safe for the same key.
                try:
                    recheck_attempt(c, app, observed)
                except Error as exc:
                    record(dict(prior, state="withheld", reason=exc.code))
                    c.commit()
                    raise
            create = prior["action"] == "create"
            path = "/issues" if create else f"/issues/{prior['number']}/comments"
            reply = github_app.api(c, app, "POST", path, {"issues": "write"},
                                   payload if create else dict(body=payload["body"]))
            prior = dict(prior, acknowledged=acknowledgment(reply, prior))
            record(prior)
            c.commit()
            require(authority(c, app) == owner, "github_changed")
        confirmed = dict(prior, state="confirmed", receipt=receipt(c, app, prior, payload, marker))
        record(confirmed)
        return confirmed
