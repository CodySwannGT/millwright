"""One approved issue or comment per incident, including after controller rollback."""

import re

from core import digest, require, safe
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
        held = [dict(key=x["key"], topic=x["topic"], action=x["action"], number=x.get("number"))
                for x in state.values() if x["state"] != "confirmed"]
        return dict(pending=held, confirmed=len(state) - len(held))


def report(c, app, a):
    require(set(a) - {"approve", "labels"} == {"id", "key", "title", "body"}, "github_arguments")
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
    topic = digest(title)
    with report_writer.journal(c, app) as (state, append):
        prior = state.get(key)
        local = c.get("github_effect", key)

        def record(row):
            append(row)
            return c.put("github_effect", key, row)

        if prior:
            require(prior["intent"] == intent, "effect_conflict")
            require(approval is None or approval == prior["approval"], "github_approval")
            if prior["state"] == "confirmed" or approval is None:
                return prior
        else:
            require(not local, "report_history")
            previous = None
            for event in state.values():
                if event["topic"] == topic:
                    require(event["state"] == "confirmed", "github_uncertain")
                    previous = event["receipt"]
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
