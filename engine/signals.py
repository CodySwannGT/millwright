"""Narrow provider transports, tracker reconciliation and durable signal disposition."""

import hmac
from http.client import HTTPException
import json
import re
import urllib.error
import urllib.parse
import urllib.request

import delivery_checks
import faults
import ops
import ticket_investigation
import ticket_issue
import ticket_start
import ticket_voice
import trackers
from core import Error, canonical, digest, now, require, safe
from operations import SIGNALS as OPS


CHAT = {"slack", "telegram", "teams"}
TRACKERS = {"github", "linear", "jira"}
OBS = {"cloudwatch", "datadog", "dynatrace", "newrelic", "posthog", "sentry", "generic"}
ACTIONS = {
    "read",
    "intake",
    "sync",
    "chat",
    "evidence",
    "notify",
    "issue",
    "pr",
    "check",
    "review",
    "deployment",
    "actions",
    "contain",
    "relay",
}


def quote(x):
    return urllib.parse.quote(str(x), safe="")


def plan(c, a):
    p = c.need("project", a["project"])
    id = safe(a["id"])
    provider = a["provider"]
    require(provider in CHAT | TRACKERS | OBS and set(a["actions"]) <= ACTIONS, "provider")
    origin = a.get("origin", "").rstrip("/")
    if origin:
        u = urllib.parse.urlsplit(origin)
        require(
            not (u.username or u.password or u.query or u.fragment)
            and u.hostname
            and (u.scheme == "https" or (u.hostname == "127.0.0.1" and u.scheme == "http")),
            "insecure_origin",
        )
    target = a.get("target", "")
    if provider == "github":
        require(re.fullmatch(r"[\w.-]+/[\w.-]+", target) and ".." not in target, "repository")
    require(a.get("auth") != "github-app" and not c.get("github_app", id), "github_binding_conflict")
    if a.get("auth") == "public":
        require(
            provider == "github" and origin == "https://api.github.com"
            and a["actions"] == ["sync"] and not a.get("credential"), "public_read_only"
        )
    if provider in ("linear", "jira"):
        safe(target)
    if provider in CHAT:
        require(target and a.get("members") and a.get("channel"), "chat_scope")
        require(a.get("preference", "decisions") in ("decisions", "digest", "off"), "preference")
    if a.get("hosted"):
        require(
            provider in TRACKERS and "sync" in a["actions"],
            "authority_conflict",
        )
        trackers.single(c, p, dict(id=id, provider=provider, origin=origin, target=target))
    if "repo" in a:
        require(provider in TRACKERS and a["repo"] in p["mirrors"], "route_repository",
                "repo names the repository of this project that the issue list belongs to.")
    route = {
        k: a[k]
        for k in (
            "project",
            "provider",
            "credential",
            "signing",
            "target",
            "channel",
            "members",
            "actions",
            "creator",
            "hosted",
            "interval",
            "auth",
            "preference",
            "nonproduction",
            "source",
            "cost",
            "audience",
            "service",
            "ticket",
            "thread",
            "repo",
        )
        if k in a
    }
    route.update(
        id=id,
        origin=origin,
        enabled=a.get("consent") is True,
        creator=a.get("creator", "local"),
        owned=True,
        disclosure="minimized event metadata and explicit actions only",
        delay=a.get("interval", "manual"),
        cost=a.get("cost", "unknown"),
    )
    old = c.get("route", id)
    require(not old or not old.get("replaced_by"), "route_retired")
    if provider == "github":
        from github_app import issue_scope
        route.update(issue_scope(p, a, old or {}))
    else:
        require("issue_ownership" not in a and "label" not in a, "github_issues_only")
    if old:
        require(all(old.get(k) == route.get(k) for k in
                    ("project", "provider", "origin", "target", "source", "channel", "hosted")),
                "route_identity", "Choose a fresh ID for a different destination or authority.")
    require(route["creator"] in ("local", "tracker", "evidence"), "creator")
    if a.get("source"):
        for other in c.all("route"):
            if (
                other["id"] != id
                and other["enabled"]
                and other["project"] == p["id"]
                and other.get("source") == a["source"]
            ):
                require(other["creator"] == "evidence" or route["creator"] == "evidence", "duplicate_creator")
    if a.get("interval"):
        require(a["interval"] >= 10, "rate")
    return route


def save_route(c, route, expected=None):
    ident = route["id"]
    old = c.get("route", ident)
    saved = c.put("route", ident, route, expected)
    if old and old["provider"] == "github" and "sync" in old["actions"] and (
            "sync" not in route["actions"] or old.get("label") != route.get("label")):
        # Keep stable source IDs. No prior snapshot can prove membership in the new selection.
        c.put("sync", ident, dict(complete=False, reason="issue_scope_changed"))
        for link in c.all("source"):
            if link["route"] == ident:
                ticket = c.need("ticket", link["ticket"])
                c.put("ticket", ticket["id"], dict(ticket, dispute=True))
    return saved


def http(c, r, path, body=None, key=None, method=None):
    require(r["enabled"] and r["origin"] and path.startswith("/"), "disabled")
    headers = {"Accept": "application/json", "Content-Type": "application/json", "User-Agent": "Millwright/1"}
    if r.get("github_app"):
        import github_app
        return github_app.tracker(c, r, path, body, method)
    if r.get("auth") == "public":
        require(r["provider"] == "github" and r["origin"] == "https://api.github.com"
                and body is None and method in (None, "GET")
                and re.fullmatch("/repos/" + re.escape(r["target"]) + r"/issues(\?.*|/\d+(/comments\?per_page=100(&page=\d+)?)?)", path),
                "public_read_only")
        headers["Accept"] = "application/vnd.github+json"
    else:
        token = ops.secret(c, r["credential"], "integration:" + r["id"], r["project"])
        if r["provider"] == "telegram" and path.startswith("/bot/"):
            path = "/bot" + quote(token) + path[4:]
        else:
            headers["Authorization"] = ({"raw": "", "basic": "Basic "}.get(r.get("auth"), "Bearer ")) + token
    if key:
        headers["Idempotency-Key"] = key
    request = urllib.request.Request(
        r["origin"] + path,
        headers=headers,
        method=method,
        data=canonical(body).encode() if body is not None else None,
    )
    try:
        with urllib.request.build_opener(ops.NoRedirect, urllib.request.ProxyHandler({})).open(
            request, timeout=5
        ) as resp:
            raw = resp.read((4 << 20) + 1)
            require(len(raw) <= 4 << 20, "oversize")
            data = json.loads(raw) if raw else {}
            if isinstance(data, dict):
                require(not data.get("errors") and data.get("ok", True) is not False, "provider_error")
            return data
    except urllib.error.HTTPError as e:
        failure = Error("http_" + str(e.code))
        retry = e.headers.get("Retry-After", "")
        if e.code == 429:
            from email.utils import parsedate_to_datetime
            try:
                delay = int(retry) if retry.isdecimal() else int(parsedate_to_datetime(retry).timestamp()) - now()
            except (ValueError, TypeError, OverflowError, OSError):
                delay = 60
            failure.retry = max(1, delay)
        e.close()
        raise failure
    except (OSError, ValueError, HTTPException):
        raise Error("unavailable")


FIXED = {"done", "fixed", "complete", "completed", "resolved", "closed", "released", "deployed", "shipped"}


def tracked(c, r, *, facts=False):
    """Every issue. With facts, also its status or labels, whether somebody outside opened it, and whether it was done."""
    provider = r["provider"]
    target = r["target"]
    cursor = None
    rows = []
    seen = set()
    for page in range(1, 101):
        if provider == "github":
            path = f"/repos/{target}/issues?state=all&sort=created&direction=asc&per_page=100&page={page}"
            label = r.get("label")
            if label and not r.get("github_app"):
                path += "&labels=" + quote(label)
            data = http(c, r, path)
            require(isinstance(data, list), "invalid_page")
            for x in data:
                require(isinstance(x, dict), "invalid_page")
                if "pull_request" in x:
                    continue
                require(x["state"] in ("open", "closed"), "invalid_page")
                if label and not any(isinstance(item, dict) and isinstance(item.get("name"), str)
                                     and item["name"].casefold() == label.casefold() for item in x["labels"]):
                    continue
                rows.append(
                    (
                        str(x["number"]),
                        x["updated_at"],
                        x["title"],
                        x["state"] == "closed",
                        0,
                        x.get("body") or "",
                        *([dict(finished=x["state"] == "closed" and x.get("state_reason") not in ("not_planned", "duplicate"),
                                marks=[item["name"] for item in x["labels"]], author=(x.get("user") or {}).get("login"), default=False,
                                outside=x.get("author_association") not in ("OWNER", "MEMBER", "COLLABORATOR"))]
                          if facts else []),
                    )
                )
            if len(data) < 100:
                return rows
        elif provider == "linear":
            data = http(
                c,
                r,
                "/graphql",
                dict(
                    query="query($id:String!,$after:String){team(id:$id){" + ("defaultIssueState{name} " if facts else "")
                    + "issues(first:100,after:$after){nodes{id title description updatedAt priority "
                    + ("state{name type} externalUserCreator{id}" if facts else "state{type}")
                    + "} pageInfo{hasNextPage endCursor}}}}",
                    variables=dict(id=target, after=cursor),
                ),
            )["data"]["team"]
            default = (data.get("defaultIssueState") or {}).get("name")
            data = data["issues"]
            info = data["pageInfo"]
            require(isinstance(data["nodes"], list) and type(info["hasNextPage"]) is bool, "invalid_page")
            for x in data["nodes"]:
                state = x["state"]["type"]
                require(state in ("triage", "backlog", "unstarted", "started", "completed", "canceled"),
                        "unsupported_tracker_state")
                rows.append(
                    (
                        x["id"],
                        x["updatedAt"],
                        x["title"],
                        state in ("completed", "canceled"),
                        5 - (x.get("priority") or 5),
                        x.get("description") or "",
                        *([dict(finished=state == "completed", marks=[x["state"]["name"]], author=None, outside=bool(x.get("externalUserCreator")),
                                default=x["state"]["name"] == default, triage=state == "triage")] if facts else []),
                    )
                )
            if not info["hasNextPage"]:
                return rows
            cursor = info["endCursor"]
        else:
            query = dict(
                jql=f'project = "{target}" ORDER BY created ASC',
                fields=["summary", "updated", "status", "priority", "description", *(["creator", "reporter", "resolution"] if facts else [])],
                maxResults=100,
            )
            if cursor:
                query.update(nextPageToken=cursor)
            data = http(c, r, "/rest/api/3/search/jql", query)
            require(isinstance(data["issues"], list) and type(data.get("isLast", False)) is bool, "invalid_page")
            for x in data["issues"]:
                f = x["fields"]
                state = f["status"]["statusCategory"]["key"]
                require(state in ("new", "indeterminate", "done"), "unsupported_tracker_state")
                require(isinstance(f.get("priority") or {}, dict), "invalid_page")
                rows.append(
                    (
                        x["key"],
                        f["updated"],
                        f["summary"],
                        state == "done",
                        -int((f.get("priority") or {}).get("id", 0)),
                        canonical(f.get("description")),
                        # "Won't Do" or "Canceled" says that somebody decided against it. Projects have names of their own, so an
                        # unknown one counts as that too. Either of the two may be the only one that says it.
                        *([dict(finished=state == "done" and {f["status"]["name"].casefold(),
                                                              ((f.get("resolution") or {}).get("name") or "Done").casefold()} <= FIXED,
                                marks=[f["status"]["name"]], author=None, default=None,
                                outside=any((f.get(who) or {}).get("accountType") == "customer" for who in ("creator", "reporter")))]
                          if facts else []),
                    )
                )
            if data.get("isLast") is True:
                return rows
            cursor = data.get("nextPageToken")
        if provider != "github":
            require(isinstance(cursor, str) and cursor.strip() and cursor not in seen, "pagination_gap")
            seen.add(cursor)
    raise Error("page_budget")


def plain(node):
    """The words of a Jira document, one line for each paragraph or list item."""
    if isinstance(node, dict):
        inner = "".join(plain(child) for child in node.get("content") or [])
        attrs = node.get("attrs") or {}
        if node.get("type") == "blockquote":
            return "".join("> " + line + "\n" for line in inner.splitlines())
        own = node.get("text") or ("\n" if node.get("type") == "hardBreak" else "") or str(attrs.get("text") or attrs.get("url") or "")
        return own + inner + ("\n" if node.get("type") in ("paragraph", "heading", "codeBlock", "tableRow") else "")
    return node if isinstance(node, str) else ""


def read_ticket(c, r, key):
    """One issue as people wrote it, with every comment. For the moment only: nothing here is stored.

    A comment is from the team only when the tracker says so. A name proves nothing, and what is unclear is outside.
    """
    require("sync" in r["actions"] and r["enabled"], "denied")
    if r["provider"] == "github":
        require(re.fullmatch("[0-9]{1,12}", key), "invalid_ticket")
        base = f"/repos/{r['target']}/issues/{key}"
        x, notes = http(c, r, base), []
        for page in range(1, 11):
            more = http(c, r, base + "/comments?per_page=100" + (f"&page={page}" if page > 1 else ""))
            notes += more
            if len(more) < 100:
                break
        else:
            raise Error("page_budget")
        rows = [dict(id=str(n.get("id")), at=n["created_at"], bot=(who := n.get("user") or {}).get("type") == "Bot", by=who.get("login"),
                     outside=who.get("type") != "User" or n.get("author_association") not in ("OWNER", "MEMBER", "COLLABORATOR"),
                     text=n.get("body") or "") for n in notes]
        return dict(title=x["title"], text=x.get("body") or "", comments=rows)
    if r["provider"] == "linear":
        rows, after = [], None
        for page in range(10):
            x = http(c, r, "/graphql", dict(query="query($id:String!,$after:String){issue(id:$id){title description "
                     "comments(first:100,after:$after){nodes{id body createdAt user{id app} externalUser{id} botActor{id}} "
                     "pageInfo{hasNextPage endCursor}}}}", variables=dict(id=key, after=after)))["data"]["issue"]
            rows += [dict(id=str(n.get("id")), at=n["createdAt"], by=(who := n.get("user") or {}).get("id"),
                          bot=bool(n.get("botActor") or who.get("app")),
                          outside=bool(who.get("app") is not False or n.get("externalUser") or n.get("botActor")),
                          text=n["body"])
                     for n in x["comments"]["nodes"]]
            after = x["comments"]["pageInfo"]["endCursor"]
            if not x["comments"]["pageInfo"]["hasNextPage"]:
                break
        else:
            raise Error("page_budget")
        return dict(title=x["title"], text=x.get("description") or "", comments=sorted(rows, key=lambda n: n["at"]))
    require(r["provider"] == "jira" and re.fullmatch("[A-Za-z][A-Za-z0-9_]*-[0-9]+", key), "invalid_ticket")
    f = http(c, r, f"/rest/api/3/issue/{key}?fields=summary,description,comment")["fields"]
    notes = f.get("comment") or {}
    rows = notes.get("comments", [])
    if notes.get("total", len(rows)) > len(rows):
        rows = []
        for page in range(10):
            more = http(c, r, f"/rest/api/3/issue/{key}/comment?maxResults=100&startAt={len(rows)}")
            rows += more["comments"]
            if len(rows) >= more["total"] or not more["comments"]:
                break
        else:
            raise Error("page_budget")
    rows = [dict(id=str(n.get("id")), at=n["created"], outside=(who := n.get("author") or {}).get("accountType") != "atlassian" or who.get("active") is False,
                 bot=who.get("accountType") == "app", by=who.get("accountId"), text=plain(n["body"]).strip())
            for n in rows]
    return dict(title=f["summary"], text=plain(f.get("description")).strip(), comments=sorted(rows, key=lambda n: n["at"]),
                body_hash=digest(canonical(f.get("description"))))


def clean(text, *, limit=500):
    require(
        isinstance(text, str)
        and len(text) < 5000
        and not re.search(r"(?i)(bearer |password[=:]|secret://|ghp_|(?<![a-z0-9])sk-|@everyone|<!)", text)
        and not delivery_checks.INSIDE_A_WORD.search(text.encode(errors="replace")),
        "sensitive",
    )
    return " ".join(text.split())[:limit]


LEFT_OUT, NO_TITLE = "[title left out, it seems to hold a credential ", "[no title]"


def heading(title):
    """The title of one ticket. One that is blank or seems to hold a credential gets a note, and stops no other ticket."""
    require(isinstance(title, str), "invalid_page")
    try:
        return clean(title) or NO_TITLE
    except Error:
        return _note(title)


def _note(title):
    return LEFT_OUT + digest(title)[:12] + "]"


def same_title(kept, title):
    """Whether an unchanged issue explains the title kept here. Which titles get a note depends on the rules of each version.

    The digest in a note is short, so two titles can share one. This never keeps an approval.
    """
    return (kept or NO_TITLE) in (heading(title), _note(title), " ".join(title.split())[:500])


def stands_in(title):
    """Whether this is exactly such a note. A real title may begin with the same words."""
    return title == NO_TITLE or bool(re.fullmatch(re.escape(LEFT_OUT) + r"[0-9a-f]{12}\]", title))


def github_links(c, route):
    """Detect overlapping issue numbers, including a bridge to the same named repository.

    A match is a reason to stop, never permission to trust another connector.
    """
    routes = {r["id"] for r in c.all("route") if r["provider"] == "github"
              and r["project"] == route["project"] and r["target"].casefold() == route["target"].casefold()
              and (r["origin"] == route["origin"] or
                   "127.0.0.1" in (urllib.parse.urlsplit(x["origin"]).hostname for x in (route, r)))}
    return [s for s in c.all("source") if s["route"] in routes]


def handoff(c, r, a):
    """Retire a dedicated reader without granting authority or importing unrelated issues."""
    require(c.actor == c.role == "owner" and set(a) <= {"from_route", "id", "approve"}, "denied")
    prior = c.need("route", safe(a["from_route"]))
    require(prior["id"] != r["id"] and prior["provider"] == r["provider"] == "github"
            and prior["project"] == r["project"] and prior["target"].casefold() == r["target"].casefold()
            and prior.get("owned") and not prior.get("github_app") and not prior.get("hosted")
            and not prior.get("replaced_by") and prior["actions"] == ["sync"]
            and r["enabled"] and "sync" in r["actions"] and "relay" not in r["actions"]
            and (prior["origin"] == r["origin"] or
                 urllib.parse.urlsplit(prior["origin"]).hostname == "127.0.0.1" and r.get("github_app")),
            "incompatible_handoff")
    links = github_links(c, r)
    moving = [s for s in links if s["route"] == prior["id"]]
    occupied = {s["external"].split("/", 1)[1] for s in links if s["route"] != prior["id"]}
    require(moving, "no_issue_links")
    rows = tracked(c, r)
    current = {row[0]: row for row in rows}
    require(len(current) == len(rows), "overlap")
    changes = []
    project = r["project"]
    for link in sorted(moving, key=lambda s: s["external"]):
        number = link["external"].split("/", 1)[1]
        require(number in current and number not in occupied, "handoff_membership")
        _, revision, title, closed, priority, body = current[number]
        ticket = c.need("ticket", link["ticket"])
        require(not ticket.get("attempt") and ticket["project"] == project
                and link["id"] == digest([project, link["external"]]) == ticket["dedup"]
                and ticket["external"] == link["external"] == prior["id"] + "/" + number
                and revision == link["revision"] == ticket["tracker_revision"]
                and same_title(ticket["title"], title) and closed == ticket["external_closed"]
                and priority == ticket["priority"] and digest(body) == link.get("body_hash"),
                "handoff_mismatch")
        changes.append(dict(number=number, ticket=ticket["id"], ticket_rev=ticket["rev"],
                            source=link["id"], source_rev=link["rev"], revision=revision))
    proposal = dict(instance=c.instance, project=project, repository=r["target"], from_route=prior["id"],
                    from_rev=prior["rev"], destination=r["id"], destination_rev=r["rev"], transfers=changes,
                    effect="Retire the previous reader, preserve tickets and require a fresh sync.")
    approval = digest(proposal)
    if "approve" not in a:
        return dict(proposal, plan_sha256=approval)
    require(a["approve"] == approval, "handoff_plan_changed")
    for item in changes:
        link = c.need("source", item["source"])
        ticket = c.need("ticket", item["ticket"])
        external = r["id"] + "/" + item["number"]
        key = digest([project, external])
        c.put("source", key, dict(link, route=r["id"], external=external), 0)
        c.put("ticket", ticket["id"], dict(ticket, external=external, dedup=key), item["ticket_rev"])
        # Signed alerts may still carry the historic external ID.
        c.put("source_alias", link["id"], dict(ticket=ticket["id"], replacement=external), 0)
        c.delete("source", link["id"])
    c.put("route", prior["id"], dict(prior, enabled=False, replaced_by=r["id"]), prior["rev"])
    c.put("sync", prior["id"], dict(complete=False, reason="route_retired"))
    c.put("sync", r["id"], dict(complete=False, reason="sync_required"))
    return c.put("tracker_handoff", approval, proposal, 0)


def sync(c, r, *, open_only=False):
    require("sync" in r["actions"] and r["enabled"], "denied")
    snapshot = False
    rule = ticket_start.watched(c, r["project"])
    try:
        rows = tracked(c, r, facts=bool(rule))
        c.db.execute("SAVEPOINT tracker_snapshot")
        snapshot = True
        require(len(rows) == len({x[0] for x in rows}), "overlap")
        options = {}
        if open_only:
            # Keep closing and reopening known issues. Filtering on the server loses closure evidence.
            known = {s["external"] for s in c.all("source") if s["route"] == r["id"]}
            count = len(rows)
            rows = [x for x in rows if not x[3] or r["id"] + "/" + x[0] in known]
            options.update(open_only=True, excluded_closed=count - len(rows))
        if r["provider"] == "github":
            taken = {s["external"].split("/", 1)[1] for s in github_links(c, r) if s["route"] != r["id"]}
            require(not any(row[0] in taken for row in rows), "github_handoff_required")
        seen = set()
        for key, rev, title, closed, priority, body, *fact in rows:
            title, given = heading(title), title
            require(isinstance(rev, str) and rev, "source_revision")
            ext = r["id"] + "/" + key
            seen.add(ext)
            source = digest([r["project"], ext])
            old = c.get("source", source, {})
            require(old.get("revision", "") <= rev, "stale_source")
            t, sent = (None, None) if old else ticket_issue.found(c, r, key, body)
            edited = bool(t and (ticket_issue.edited(r, body, sent) or t["title"] != title))
            if t:
                t = ticket_issue.connect(c, t, sent, ext)
            elif not old:
                t = c.call(
                    "ticket.submit",
                    dict(
                        project=r["project"],
                        title=title,
                        priority=priority,
                        source=r["provider"],
                        external=ext,
                        dedup=source,
                        tracker_revision=rev,
                    ),
                )
            else:
                t = c.need("ticket", old["ticket"])
            body_hash, again = digest(body), bool(old and t.get("external_closed") and not closed)
            if old and old["revision"] == rev:
                require(same_title(t["title"], given) and old.get("body_hash", body_hash) == body_hash
                        and t.get("external_closed") == closed and t["priority"] == priority,
                        "conflicting_revision")
            # Preserve only the digest. Changes to free-form requirements need
            # reconciliation; text from the tracker cannot authorize work.
            body_changed = edited or bool(old and old.get("body_hash") != body_hash and
                                          ("body_hash" in old or body or old["revision"] != rev))
            if (
                t["title"],
                t["priority"],
                t.get("tracker_revision"),
                t.get("external_closed"),
                t.get("dispute"),
            ) != (title, priority, rev, closed, False) or body_changed:
                # Before 1.40.52 a blank title was kept as it was. Its note is no other title.
                changed = (t["title"] or NO_TITLE) != title or closed or body_changed
                # A new ticket takes its purpose from its title. A note stands there only until there is a real one.
                follow = stands_in(t["title"]) and t.get("value") == t["title"]
                t = c.put(
                    "ticket",
                    t["id"],
                    dict(
                        t,
                        title=title,
                        value=title if follow else t.get("value"),
                        priority=priority,
                        external_closed=closed,
                        tracker_revision=rev,
                        dispute=False,
                        # While an issue says what the factory wrote there, nobody has asked for anything else.
                        **({} if t.get("own_issue") and not body_changed and "tracker_body_hash" not in t else {"tracker_body_hash": body_hash}),
                        source_changed=bool(t.get("source_changed") or ((old or edited) and changed)),
                        version=t.get("version", 0) + int(changed),
                        authorized=False if changed else t["authorized"],
                    ),
                )
            if fact and t.get("own_issue"):
                # The factory's account may look like a stranger's. It opened this one.
                fact[0].update(outside=False, own=True, unmoved=ticket_voice.unmoved(c, t, fact[0]["marks"]))
            noted = dict(seen=ticket_start.observe(rule, old, title, body_hash, fact[0], lambda marks: ticket_voice.placed(c, t, r, marks), closed, again)) if rule else {}
            if old.get("revision") != rev or "body_hash" not in old or noted and old.get("seen") != noted["seen"]:
                c.put("source", source, dict(route=r["id"], revision=rev, ticket=t["id"],
                                             external=ext, body_hash=body_hash, **noted))
            ticket_start.mirror(c, t, bool(noted and noted["seen"]["hold"]))
            for marker in re.findall("mw-([a-f0-9]{64})", body):
                e = c.get("effect", marker)
                if e and e["route"] == r["id"] and e["action"] == "issue" and e["state"] == "uncertain":
                    c.put("effect", marker, dict(e, state="delivered", receipt=key))
        for link in c.all("source"):
            if link["route"] == r["id"] and link["external"] not in seen:
                t = c.need("ticket", link["ticket"])
                c.put("ticket", t["id"], dict(t, dispute=True))
        # A signed alert can precede the issue it references. Reconcile by scoped ID only.
        for signal in c.all("signal"):
            if signal["project"] == r["project"] and signal.get("pending_source"):
                link = c.get("source", signal["pending_source"])
                if link and link["route"] == r["id"] and link["external"] in seen:
                    ticket_investigation.linked(c, c.put("signal", signal["id"], dict(
                        signal, ticket=link["ticket"], disposition="linked", pending_source=None)))
        if rule and rule["tickets"] != "ask":
            ticket_start.first_read(c, rule, r["id"])
        c.db.execute("RELEASE tracker_snapshot")
        return c.put("sync", r["id"], dict(complete=True, count=len(seen), cursor=digest(rows), failures=0, **options))
    except (Error, KeyError, ValueError, TypeError) as e:
        if snapshot:
            c.db.execute("ROLLBACK TO tracker_snapshot")
            c.db.execute("RELEASE tracker_snapshot")
        failures = c.get("sync", r["id"], {}).get("failures", 0) + 1
        return c.put(
            "sync",
            r["id"],
            dict(
                complete=False,
                **({"open_only": True} if open_only else {}),
                reason=getattr(e, "code", "invalid_page"),
                failures=failures,
                retry=now() + max(getattr(e, "retry", 0), min(3600, 2 ** min(failures, 11))),
            ),
        )


def outbound(r, action, b, key):
    p = r["provider"]
    target = r.get("target")
    marker = "mw-" + key
    if action == "notify":
        text = clean(b["text"], limit=4000)  # Whoever answers has to see all of the question, and its number at the end.
        thread = b.get("thread")
        if p == "slack":
            payload = dict(channel=r["channel"], text=text, mrkdwn=False, unfurl_links=False)
            if thread:
                payload.update(thread_ts=thread)
            return "/api/chat.postMessage", payload
        if p == "teams":
            path = "/teams/" + quote(target) + "/channels/" + quote(r["channel"]) + "/messages"
            return path + ("/" + quote(thread) + "/replies" if thread else ""), dict(
                body=dict(contentType="text", content=text)
            )
        if p == "telegram":
            payload = dict(chat_id=r["channel"], text=text)
            if thread:
                payload.update(message_thread_id=thread)
            return "/bot/sendMessage", payload
    if action == "issue":
        title = clean(b["title"])
        detail = clean(b.get("body", "")) + " " + marker
        if "text" in b:  # With its lines, as in a comment.
            clean(b["text"])
            require(len(b["text"]) <= 4500, "oversize")
            detail = b["text"] + "\n\n" + marker
        if p == "github":
            data = dict(title=title, body=detail)
            if r.get("label"):
                data["labels"] = [r["label"]]
            return "/repos/" + target + "/issues", data
        if p == "linear":
            return "/graphql", dict(
                query="mutation($input:IssueCreateInput!){issueCreate(input:$input){success issue{id}}}",
                variables=dict(input=dict(teamId=target, title=title, description=detail)),
            )
        if p == "jira":
            return "/rest/api/3/issue", dict(
                fields=dict(
                    project=dict(key=target),
                    summary=title,
                    issuetype=dict(name="Task"),
                    description=dict(
                        type="doc",
                        version=1,
                        content=[dict(type="paragraph", content=[dict(type="text", text=line)]) for line in detail.splitlines() if line],
                    ),
                )
            )
    if action == "comment":
        # Keep the lines of a list. The marker shows later whether an unanswered request arrived.
        clean(b["text"])
        require(len(b["text"]) <= 4500, "oversize")
        body, ident = b["text"] + "\n\n" + marker, b["ticket"]
        if p == "github":
            return f"/repos/{target}/issues/{int(ident)}/comments", dict(body=body)
        if p == "linear":
            return "/graphql", dict(query="mutation($input:CommentCreateInput!){commentCreate(input:$input){success comment{id}}}",
                                    variables=dict(input=dict(issueId=ident, body=body)))
        require(re.fullmatch("[A-Za-z][A-Za-z0-9_]*-[0-9]+", ident), "invalid_ticket")
        return f"/rest/api/3/issue/{ident}/comment", dict(body=dict(type="doc", version=1, content=[
            dict(type="paragraph", content=[dict(type="text", text=line)]) for line in body.splitlines() if line]))
    require(p == "github", "unsupported")
    base = "/repos/" + target
    if action == "pr":
        return base + "/pulls", dict(
            title=clean(b["title"]), head=b["head"], base=b["base"], body=clean(b["body"], limit=5000) + " " + marker
        )
    if action == "check":
        return base + "/check-runs", dict(
            name="Millwright",
            head_sha=b["sha"],
            status="completed",
            conclusion=b["conclusion"],
            external_id=marker,
        )
    if action == "review":
        return base + "/pulls/" + str(int(b["number"])) + "/reviews", dict(
            commit_id=b["sha"], event="COMMENT", body=clean(b["body"]) + " " + marker
        )
    if action == "deployment":
        require(r.get("nonproduction") and b["environment"] == r["nonproduction"], "target")
        return base + "/deployments", dict(
            ref=b["sha"],
            environment=r["nonproduction"],
            description=marker,
            auto_merge=False,
            production_environment=False,
        )
    if action == "actions":
        require(r.get("cost") == "zero" and r.get("nonproduction"), "spend_denied")
        return base + "/actions/workflows/" + quote(safe(b["workflow"])) + "/dispatches", dict(
            ref=b["ref"], inputs=b.get("inputs", {})
        )
    raise Error("unsupported")


def effect(c, r, action, key):
    """What is sent is known by this from the beginning, also when nobody hears whether it arrived."""
    return digest([c.instance, r["id"], action, key])


def send(c, r, action, key, b, *, question=None):
    require({"comment": "issue"}.get(action, action) in r["actions"] and r["enabled"], "denied")
    eid = effect(c, r, action, key)
    fp = digest(b)
    old = c.get("effect", eid)
    if old:
        # A pull request that the provider refused was never opened, so its text may still change.
        require(fp == old["fingerprint"] or action == "pr" and old["state"] == "retry", "effect_conflict")
        if old["state"] != "retry" or now() < old.get("after", 0):
            return old
    trailer = ""
    if r.get("github_app") and action == "pr":
        from github_app import work_item
        from publication import check_pull_request

        applied = c.need("git_effect", safe(key))
        require(applied.get("remote") == r["id"] and applied["state"] == "confirmed"
                and applied["ref"] == "refs/heads/" + b["head"]
                and b["base"] == c.need("github_app", r["id"])["branch"], "verified_publication_required")
        ticket, repo = check_pull_request(c, applied)
        if ticket.get("review_target"):
            plan = ticket.get("review_submission", {})
            require(plan.get("publication") == key and plan["pull_request"] == eid
                    and plan["disclosure"] == b and ticket["rev"] == plan["revision"] + 1, "review_changed")
        trailer = work_item(c, ticket, repo)
    path, body = outbound(r, action, b, eid)
    if trailer:
        # Append the controller's trailer after normalizing user text and adding the retry marker.
        body["body"] += "\n\n" + trailer
    intent = c.put(
        "effect",
        eid,
        dict(
            route=r["id"],
            revision=r["rev"],
            project=r["project"],
            state="uncertain",
            action=action,
            fingerprint=fp,
            attempt=(old or {}).get("attempt", 0) + 1,
            precondition=digest([path, body]),
        ),
    )
    c.commit()
    # The reservation yields the writer. Another operator can answer or revise
    # an individual question before this controller hands it to the transport.
    if question is not None and c.get("question", question["id"]) != question:
        return c.put("effect", eid, dict(intent, state="superseded", reason="question_changed"), intent["rev"])
    try:
        require(c.need("route", r["id"])["rev"] == r["rev"], "route_changed")
        if r.get("github_app") and action == "pr" and ticket.get("review_target"):
            from delivery import guard
            require(guard(c, ticket["id"], ticket["attempt"]) == ticket, "review_changed")
        result = http(c, r, path, body, eid)
        if r["provider"] == "linear":
            record = result["data"]["commentCreate" if action == "comment" else "issueCreate"]
            require(record["success"], "provider_error")
            result = record["comment" if action == "comment" else "issue"]
        if r["provider"] == "telegram":
            result = result["result"]
        receipt = next((result[k] for k in ("id", "key", "message_id", "ts") if k in result), None)
        require(receipt or action == "actions", "ambiguous")
        if action == "pr" and type(result.get("number")) is int:
            intent["number"] = result["number"]
        if action == "issue":  # As the list will call it.
            intent["issue"] = str(result.get("number") or result.get("key") or receipt)
        return c.put(
            "effect",
            eid,
            dict(intent, state="delivered", receipt=receipt or "dispatch accepted", response=digest(result)),
        )
    except (Error, KeyError, TypeError) as e:
        code = getattr(e, "code", "invalid_response")
        return c.put(
            "effect",
            eid,
            dict(
                intent,
                state="retry" if code in ("http_429", "http_401", "CREDENTIAL_SCOPE") else "uncertain",
                after=now() + max(15, getattr(e, "retry", 0)),
                reason=code,
            ),
        )


def reword(c, r, sent, b):
    """Bring the factory's own part of a pull request's text up to date. What people wrote around it stays.

    It reads before it writes, and the same text twice changes nothing. So a lost answer needs only another try."""
    if sent["state"] != "delivered":
        return sent  # Nobody knows yet whether it was opened.
    c.commit()  # The push is settled, whatever becomes of the text.
    try:
        number = sent.get("number")
        require(type(number) is int, "number_unknown")
        path = f"/repos/{r['target']}/pulls/{number}"
        live = http(c, r, path)
        text = live["body"] or ""
        require(live["number"] == number and isinstance(text, str), "invalid_response")
        end = text.find(" mw-" + sent["id"])
        start = text.rfind('{"claims":', 0, max(end, 0))
        try:
            json.loads(text[start:end])  # Nothing at all, where one of the two marks is missing.
        except (ValueError, RecursionError):
            raise Error("changed_by_hand") from None
        wanted = text[:start] + clean(b["body"], limit=5000) + text[end:]
        if wanted != text:
            http(c, r, path, dict(body=wanted), method="PATCH")
        result = dict({k: v for k, v in sent.items() if k != "reason"}, text="current", fingerprint=digest(b))
    except (Error, KeyError, TypeError) as e:
        result = dict(sent, text="outdated", reason=getattr(e, "code", "invalid_response"))
    return sent if result == sent else c.put("effect", sent["id"], result, sent["rev"])


def mapped(provider, x):
    if provider == "cloudwatch":
        return x["detail"]["alarmName"], x["detail"]["state"]["value"]
    if provider == "datadog":
        return x["alert_id"], x["transition"]
    if provider == "dynatrace":
        return x["problemId"], x["status"]
    if provider == "newrelic":
        return x["issueId"], x["state"]
    if provider == "posthog":
        return x["event"], "measurement"
    if provider == "sentry":
        return x["data"]["issue"]["id"], x["action"]
    if provider == "github":
        # A deployment status may carry a null or unrelated associated check.
        # Its status is the observation, even when that check succeeded.
        if "deployment_status" in x:
            status = x["deployment_status"]
            return status["id"], status["state"]
        obj = x.get("check_run") or x.get("workflow_run", {})
        return obj["id"], obj.get("conclusion") or obj.get("state") or obj["status"]
    return x["subject"], x["state"]


def reconcile_holds(c, candidate):
    """Project independent findings together. A green check can clear only its own cause."""
    cand = c.need("candidate", candidate)
    t = c.need("ticket", cand["ticket"])
    workspace = c.need("workspace", cand["attempt"])
    if workspace.get("candidate") != candidate or t.get("candidate", candidate) != candidate:
        return
    if t.get("attempt") and t["attempt"] != cand["attempt"]:
        return
    gates = sorted(g["id"] for g in c.all("gate") if g["candidate"] == candidate and g["failed"])
    episodes = sorted(e["id"] for e in c.all("episode") if not e["recovered"]
                      and (candidate in e.get("candidates", []) or e["id"] == t.get("blocked_by")))
    c.put("ticket", t["id"], dict(t, signal_hold=bool(gates or episodes),
                                 blocked_by=episodes[0] if episodes else None,
                                 blocking_signals=gates + episodes))


def deployment_order(route, deployment, status):
    """Keep the provider clock separate from the relay receipt time."""
    from datetime import datetime, timezone

    number = status.get("id")
    if type(number) is not int or number <= 0:
        number = None
    created = status.get("created_at")
    stamp = None
    if isinstance(created, str):
        try:
            source = datetime.fromisoformat(created)
            if source.tzinfo is not None:
                stamp = source.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (ValueError, OverflowError):
            stamp = None
    return dict(source=digest([route["origin"], route["target"], deployment]), number=number, created=stamp)


def latest_observation(episode, order, at, actionable):
    prior = episode.get("deployment_order")
    # A shared incident can span deployments or repositories. Their status IDs
    # do not order each other. An older writer may have changed the latest signal.
    if order and prior and prior["signal"] == episode.get("latest"):
        decided = provider_order(order, prior)
        if decided is not None:
            return decided
    return at > episode["at"] or (at == episode["at"] and actionable)


def provider_order(order, prior):
    """Whether a status is newer by the provider's own record, or None when it cannot say.
    Creation times order statuses of any deployment of one route; status IDs only within the
    same deployment. Without either, the relay clock decides."""
    fields = ("created", "number") if prior["source"] == order["source"] else ("created",)
    for field in fields:
        current, previous = order[field], prior[field]
        if current is not None and previous is not None and current != previous:
            return current > previous
    return None


def episode_key(r, x, obj, subject, fault, scoped=None):
    """The incident a signal belongs to.

    A provider's own identifier means something only within its route: Datadog alert 777 and
    Sentry issue 777 are unrelated. Only an explicit ``group`` joins signals across routes, and
    it never matches a bare identifier. ``scoped`` is an identity the route already qualified."""
    scope = [obj["project"], obj.get("environment"), obj.get("service"), obj.get("release")]
    explicit = x.get("group") is not None
    if explicit:
        part = ["group", x["group"]]
    elif scoped is not None:
        return digest(scope + [scoped, fault])
    else:
        part = ["route", r["id"], subject]
    # Records from before 1.40.24 cannot show whether their key was a group or a bare identifier,
    # so they are never continued here: an old open incident stays open until it is closed,
    # instead of being closed or merged by a signal it may not belong to.
    return digest(scope + [part, fault])


def legacy_superseded(c, route, obj, x, fault, order):
    """The 1.40.23 incident an explicit group's signal supersedes nothing in, or None.

    1.40.23 kept an explicit group's incident under ``digest(scope + [group, fault])``, which 1.40.24
    never continues (see ``episode_key``). A signal already in flight at the upgrade would otherwise
    start a fresh incident with no history: an old failure after a recorded success could open a
    ticket and contain a healthy release. When the provider's own clock shows the signal is older
    than what that record last saw from this same route, return its key: the signal is kept as a
    receipt only. Another route's signal in the group says nothing about this route's own state, so
    it never makes this one stale. Without provider time on both sides nothing is decided here."""
    if x.get("group") is None or not order:
        return None
    scope = [obj["project"], obj.get("environment"), obj.get("service"), obj.get("release")]
    key = digest(scope + [x["group"], fault])
    old = c.get("episode", key, None) or {}
    prior = old.get("deployment_order")
    if not prior or prior.get("signal") != old.get("latest"):
        return None
    seen = c.get("signal", prior["signal"], None) or {}
    if seen.get("route") != route or seen.get("deployment_kind", "deployment") != "deployment":
        return None
    if any(seen.get(k) != obj.get(k) for k in ("project", "environment", "service", "release")):
        return None
    # 1.40.23 kept a provider order only for stable GitHub deployments, and keyed those by a
    # scoped list unless an explicit group was given, so this record is that explicit group even
    # when the group's text equals a status or deployment ID.
    return key if provider_order(order, prior) is False else None


def alert(route, signal):
    """One alert of one route. A route's GitHub deployments are one alert: a newer deployment
    replaces an older one, so a failed deployment is over once a later one succeeds. Statuses
    order each other only within their own deployment (see ``alert_newer``). A status ID used
    when the deployment is missing is its own alert and never stands for a deployment. 1.40.23
    recorded no kind; its deployment signals count as stable deployments."""
    if signal.get("deployment"):
        if signal.get("deployment_kind", "deployment") == "deployment":
            return ":".join([route, "deployment"])
        return ":".join([route, "deployment_status", signal["deployment"]])
    return ":".join([route, "subject", signal["subject"]])


def source_states(c, episode):
    """Each alert's latest state in an episode, by route and subject.

    1.40.23 records only the episode's latest signal, also after a downgrade to it. That signal's
    own alert takes it when it is newer than what that alert holds; no other alert is changed."""
    sources = dict(episode.get("sources", {}))
    latest = episode.get("latest")
    signal = c.get("signal", latest, {}) if latest is not None else {}
    if not signal.get("route"):
        return sources
    state = dict(at=episode["at"], recovered=bool(episode.get("recovered")), signal=latest)
    prior = episode.get("deployment_order")
    if prior and prior.get("signal") == latest:
        state["order"] = {k: prior[k] for k in ("source", "number", "created")}
    name = alert(signal["route"], signal)
    own = sources.get(name)
    if own is None or (own.get("signal") != latest
                       and alert_newer(own, state.get("order"), state["at"], not state["recovered"])):
        sources[name] = state
    return sources


def alert_newer(own, order, at, actionable):
    """Whether an observation is newer than its own alert's last one. Another route's later
    signal in the same incident never makes this alert's observation stale."""
    prior = own.get("order")
    if order and prior:
        decided = provider_order(order, prior)
        if decided is not None:
            return decided
    return at > own["at"] or (at == own["at"] and actionable)


def ingest(c, r, id, x, at):
    import work

    key = digest([r["id"], id])
    prior = c.get("signal", key)
    if prior:
        require(prior["fingerprint"] == digest(x), "delivery_conflict")
        return prior
    provider = r["provider"]
    project = r["project"]
    require(type(at) == int and at <= now() + 300 and at >= 0, "timestamp")
    require(x.get("project", project) == project, "wrong_project")
    if provider == "github":
        require(x["repository"]["full_name"] == r["target"], "wrong_repository")
    try:
        subject, state = mapped(provider, x)
    except (KeyError, TypeError):
        return c.put(
            "signal",
            key,
            dict(
                project=project,
                route=r["id"],
                state="poison",
                fingerprint=digest(x),
                disposition="repair mapping",
            ),
        )
    state = safe(str(state).lower())
    obj = dict(
        route=r["id"],
        provider=provider,
        project=project,
        subject=digest(subject),
        state=state,
        at=at,
        fingerprint=digest(x),
        disposition="observation",
    )
    for name in ("service", "environment", "release", "trace", "metric", "candidate", "commit"):
        if x.get(name):
            obj[name] = safe(str(x[name]))
    if type(x.get("value")) in (float, int):
        obj["value"] = x["value"]
    severity = x.get("severity")
    if isinstance(severity, str) and severity.lower() in ("critical", "high", "medium", "low", "warning", "info"):
        obj["severity"] = severity.lower()
    if provider == "generic" and isinstance(subject, str) and re.fullmatch(r"CVE-[0-9]{4}-[0-9]{4,91}", subject):
        obj["advisory"] = subject
    if x.get("origin") == c.instance:
        return c.put("signal", key, dict(obj, disposition="echo"))
    recovery = state in ("success", "ok", "resolved", "recovered", "closed", "recovery", "normal")
    actionable = state in (
        "failed",
        "failure",
        "alarm",
        "alert",
        "activated",
        "open",
        "created",
        "triggered",
        "error",
        "uncertain",
        "unavailable",
        "regression",
    )
    if not (recovery or actionable):
        return c.put("signal", key, obj)
    deployment = x.get("deployment_status")
    fault = x.get("fault", "deployment" if deployment else "assertion")
    if deployment:
        reference = x.get("deployment")
        deployment_id = reference.get("id") if isinstance(reference, dict) else None
        stable = type(deployment_id) in (str, int) and bool(deployment_id)
        obj["deployment"] = safe(str(deployment_id if stable else deployment["id"]))
        obj["deployment_kind"] = "deployment" if stable else "deployment_status"
    if fault == "deployment" and obj.get("release"):
        release = c.get("release", obj["release"])
        if release:
            require(release["project"] == project, "wrong_project")
            obj.update(manifest=digest(release["manifest"]), delivery_ticket=release["manifest"]["ticket"])
    if r.get("creator") == "tracker":
        external = x.get("external")
        source_key = digest([project, external]) if isinstance(external, str) and external else None
        link = (c.get("source", source_key) or c.get("source_alias", source_key)) if source_key else None
        return ticket_investigation.linked(c, c.put(
            "signal",
            key,
            dict(obj, disposition="linked" if link else "pending sync", ticket=(link or {}).get("ticket"),
                 pending_source=None if link else source_key),
        ))
    if r.get("creator") == "evidence":
        return c.put("signal", key, obj)
    check = None if provider == "github" and deployment else x.get("check_run") or x.get("workflow_run")
    sha = check["head_sha"] if check else x.get("commit")
    cand = c.get("candidate", x.get("candidate"))
    if sha:
        obj["commit"] = safe(sha)
        if not cand and not x.get("candidate") and fault != "deployment":
            # An unchanged repo tip can occur on many candidates. Never guess which ticket owns it.
            matches = [k for k in c.all("candidate") if k["project"] == project and sha in k["pins"].values()]
            cand = matches[0] if len(matches) == 1 else None
        if check:
            obj["pulls"] = [pr["number"] for pr in check.get("pull_requests", [])[:10]
                            if isinstance(pr, dict) and type(pr.get("number")) is int]
            obj["ownership"] = "matched" if cand else "unassigned"
    if cand:
        require(cand["project"] == project, "wrong_project")
        t = c.need("ticket", cand["ticket"])
        w = c.need("workspace", cand["attempt"])
        if (
            (sha and sha not in cand["pins"].values())
            or w.get("candidate") != cand["id"]
            or t.get("candidate", cand["id"]) != cand["id"]
            or (t.get("attempt") and t["attempt"] != cand["attempt"])
        ):
            return c.put("signal", key, dict(obj, disposition="superseded"))
        if fault == "assertion" and x.get("required", True):
            name = (check or {}).get("name", subject)
            check_id = digest([cand["id"], name]) if r["id"].startswith("local:") else digest(
                [cand["id"], r["id"], name])
            old = c.get("gate", check_id, {})
            if old.get("at", -1) > at or (old.get("at") == at and old["failed"] and recovery):
                return c.put("signal", key, dict(obj, disposition="stale"))
            c.put("gate", check_id, dict(at=at, failed=actionable, candidate=cand["id"]))
            reconcile_holds(c, cand["id"])
            return c.put("signal", key, dict(obj, disposition="gate", ticket=t["id"]))
    order = (deployment_order(r, obj["deployment"], deployment)
             if provider == "github" and deployment and stable else None)
    scoped = None
    if provider == "github" and deployment and not x.get("group"):
        # GitHub assigns each observation its own status ID. Only an actual
        # deployment ID joins statuses. Scope it to this repository.
        kind = "deployment" if stable else "deployment_status"
        scoped = [provider, r["origin"], r["target"], kind, obj["deployment"]]
    incident = episode_key(r, x, obj, subject, fault, scoped)
    episode = c.get("episode", incident, dict(count=0, at=-1, project=project))
    if alert(r["id"], obj) not in source_states(c, episode):
        # This route's first signal in the incident, even when another route opened it already.
        legacy = legacy_superseded(c, r["id"], obj, x, fault, order)
        if legacy:
            # Older than the 1.40.23 record it would have joined: a receipt, never a ticket or containment.
            return c.put("signal", key, dict(obj, disposition="stale", legacy_episode=legacy))
    before = episode.get("recovered")
    ticket_investigation.remember(c, episode, obj)
    episode.update(count=episode["count"] + 1, first=min(at, episode.get("first", at)))
    newest = latest_observation(episode, order, at, actionable)
    sources = source_states(c, episode)
    source = alert(r["id"], obj)
    changed = alert_newer(sources.get(source, dict(at=-1)), order, at, actionable)
    if changed:
        sources[source] = dict(at=at, recovered=recovery, signal=key)
        if order:
            sources[source]["order"] = {k: order[k] for k in ("source", "number", "created")}
    if newest:
        episode.update(at=at, latest=key)
        episode.pop("deployment_order", None)
        if order:
            episode["deployment_order"] = dict(order, signal=key)
    # A shared incident is over only when every alert that reported it has recovered.
    episode.update(sources=sources, recovered=all(s["recovered"] for s in sources.values()))
    # Pin the decisive observation, and the evidence of every alert still open, even during a
    # burst of late arrivals.
    active = [s["signal"] for s in sorted(sources.values(), key=lambda s: -s["at"])
              if not s["recovered"] and s.get("signal")]
    episode["recent"] = list(dict.fromkeys([episode.get("latest", key), *active, key,
                                            *episode.get("recent", [])]))[:ticket_investigation.LIMIT]
    if order and not changed:
        # An older status of this route's deployments. Preserve the receipt and count, without
        # containment or ticket effects.
        c.put("episode", incident, episode)
        return c.put("signal", key, dict(obj, disposition="episode", episode=incident, ticket=episode.get("ticket")))
    last = c.need("ticket", episode["ticket"]) if episode.get("ticket") else None
    if last and before != episode["recovered"]:
        t = last
        if t["state"] not in ("completed", "cancelled", "rejected") and not ticket_start.steady(c, c.need("project", project), t):
            c.put("ticket", t["id"], dict(t, authorized=False, source_changed=True,
                                          version=t.get("version", 0) + 1))
    again = ticket_investigation.again(c, last, obj)
    if actionable and not episode["recovered"] and (not last or again):
        kind = (
            "infrastructure"
            if fault in ("runner", "analysis", "resource")
            else "triage"
            if sha and fault != "deployment"
            else "incident"
        )
        ticket = work.submit(
            c,
            dict(
                project=project,
                source=provider,
                kind=kind,
                title=f"Investigate {kind} {incident[:12]}",
                dedup=digest([incident, last["id"]]) if again else incident,
                **(dict(instructions=f"{last['id']} was to fix this, and it is still reported. Find out first why that was "
                                     "not enough, and whether that change has reached the place the reports come from.") if again else {}),
            ),
            incident=dict(obj, id=key, episode=incident),
            noticed_in=last if again else None,
        )
        episode.update(ticket=ticket["id"])
    if obj.get("manifest"):
        episode.update(release=obj["release"], manifest=obj["manifest"], delivery_ticket=obj["delivery_ticket"])
    if fault in ("analysis", "runner", "resource") and cand:
        episode["candidates"] = sorted(set(episode.get("candidates", [])) | {cand["id"]})
    if (
        actionable
        and not episode["recovered"]
        and "contain" in r["actions"]
        and obj.get("release")
        and not episode.get("contained")
    ):
        deployment = c.get("deployment", project, {})
        if (deployment.get("pending") or deployment.get("active")) == obj["release"]:
            c.put("episode", incident, dict(episode, containment_signal=key))
            c.call("release.rollback", dict(release=obj["release"], reason="signal " + key))
            episode["contained"] = True
    c.put("episode", incident, episode)
    for candidate in episode.get("candidates", []):
        reconcile_holds(c, candidate)
    return c.put(
        "signal", key, dict(obj, disposition="episode", episode=incident, ticket=episode.get("ticket"))
    )


def envelope(c, r, a):
    e = a["envelope"]
    require(
        e["project"] == r["project"] and e["instance"] == c.instance and e["route"] == r["id"],
        "wrong_project",
    )
    secret = ops.secret(c, r["signing"], "intake:" + r["id"], r["project"])
    require(
        hmac.compare_digest(
            hmac.digest(secret.encode(), canonical(e).encode(), "sha256").hex(), a["signature"]
        ),
        "signature",
    )
    return e


def chat(c, r, e):
    require(r["provider"] in CHAT | TRACKERS and "chat" in r["actions"], "denied")
    x = e["payload"]
    key = digest([r["id"], e["id"]])
    require(
        x["channel"] == r["channel"] and x["user"] in r["members"] and abs(now() - e["at"]) < 300
        and (not r.get("thread") or x.get("thread") == r["thread"]), "audience"
    )
    actor = r["members"][x["user"]]
    require(not c.get("reply", key), "replay")
    c.put("reply", key, dict(actor=actor, at=e["at"]))
    before = c.actor, c.role
    c.actor, c.role = actor, "conversation"
    try:
        if x["op"] == "answer":
            q = c.need("question", x["question"])
            require(in_scope(r, q), "scope")
            d = c.call("decision.answer", {k: x[k] for k in ("question", "answer", "expected")})
            if d.get("state") == "pending":
                return dict(accepted=True, rule=q["rule"], question=d["id"], revision=d["rev"], pending=d["fields"])
            return dict(accepted=True, rule=d["id"], revision=d["rev"])
        if x["op"] == "questions":
            return [dict(question=q["id"], revision=q["rev"], fields=q["fields"])
                    for q in c.all("question") if q["state"] == "pending" and in_scope(r, q)
                    and actor in q["audience"] and x.get("ticket") in q["tickets"]]
        if x["op"] in ("status", "evidence"):
            t = c.need("ticket", x["ticket"])
            require(t["project"] == r["project"] and r.get("ticket", t["id"]) == t["id"], "scope")
            public = {k: t[k] for k in ("id", "rev", "state", "updated")}
            if x["op"] == "status":
                return public
            require("evidence" in r["actions"], "denied")
            proof = c.get("proof", t.get("candidate"), {})
            require(not proof or proof.get("manifest", {}).get("ticket") == t["id"], "scope")
            # Never transmit raw tool output, workspace contents or a capability.
            return dict(public, candidate=t.get("candidate"), revision=proof.get("rev"),
                        verdict=proof.get("state", "unavailable"), passed=proof.get("passed") is True,
                        case_count=len(proof.get("tests", [])), references=proof.get("evidence", []),
                        blocked=bool(t.get("hold") or t.get("signal_hold")))
        require(not r.get("ticket"), "scope")
        if x["op"] == "research":
            matches = c.call("ontology.search", dict(project=r["project"], query=clean(x["query"])))["facts"]
            return [f["record"]["id"] for f in matches]
        if x["op"] == "draft":
            return dict(
                problem=clean(x["title"]),
                project=r["project"],
                requirements=[clean(i) for i in x["requirements"]],
                state="draft",
            )
        require(x["op"] == "submit", "denied")
        project = c.need("project", r["project"])
        if project.get("tracker"):
            external = x.get("external")
            require(isinstance(external, str) and external, "hosted_issue_required",
                    "Create or select an issue in the hosted tracker and supply its route/ID.")
            link = c.get("source", digest([project["id"], external]))
            require(link and link["route"] in trackers.of(project), "pending_sync")
            return dict(ticket=link["ticket"], linked=True, authorized=False)
        t = c.call("ticket.submit", dict(project=r["project"], title=clean(x["title"]), source=r["provider"]))
        return dict(ticket=t["id"], authorized=False)
    finally:
        c.actor, c.role = before


def in_scope(route, question):
    return question["project"] == route["project"] and (
        not route.get("ticket") or route["ticket"] in question["tickets"]
    )


def poll(c):
    for r in c.all("route"):
        if not r["enabled"]:
            continue
        with faults.apart(c, "route", r["id"]):
            prior = c.get("sync", r["id"], {})
            due = max(prior.get("retry", 0), prior.get("updated", 0) + r["interval"]) if r.get("interval") else None
            if due is not None:
                c.wake_by(due)
            if due is not None and now() >= due:
                if "sync" in r["actions"]:
                    sync(c, r)
                elif "relay" in r["actions"]:
                    relay(c, r)
            if r["provider"] in CHAT and "notify" in r["actions"]:
                c.wake_by(0)  # A recipient can become available independently of local changes.
            if r["provider"] in CHAT and "notify" in r["actions"] and r.get("preference") == "digest":
                # Freeze eligible references per day and route revision before any network operation.
                day = str(now() // 86400)
                key = digest([r["id"], r["rev"], day])
                report = c.get("digest", key)
                if not report:
                    counts = {}
                    for t in c.all("ticket"):
                        if t["project"] == r["project"] and r.get("ticket", t["id"]) == t["id"]:
                            counts[t["state"]] = counts.get(t["state"], 0) + 1
                    refs = [q["id"] for q in c.all("question") if in_scope(r, q)
                            and q["state"] == "pending" and set(r["members"].values()) <= set(q["audience"])]
                    if counts or refs:
                        report = c.put("digest", key, dict(counts=counts, questions=refs[:10], day=day))
                if report:
                    body = dict(text="Work " + canonical(report["counts"]) +
                                " · decisions " + ", ".join(report["questions"]), thread=r.get("thread"))
                    try:
                        send(c, r, "notify", key, body)
                    except Error as error:
                        c.event("notification.error", key, dict(reason=error.code))
            if (
                r["provider"] in CHAT
                and "notify" in r["actions"]
                and r.get("preference", "decisions") == "decisions"
            ):
                for q in c.all("question"):
                    if (
                        in_scope(r, q)
                        and q["state"] == "pending"
                        and set(r["members"].values()) <= set(q["audience"])
                    ):
                        try:
                            notify(c, r, dict(question=q["id"]))
                        except Error as e:
                            c.event("notification.error", q["id"], dict(reason=e.code))


def relay(c, r):
    require("relay" in r["actions"], "denied")
    cursor = c.get("sync", r["id"], {}).get("cursor", 0)
    quarantined = []
    try:
        data = http(c, r, "/events?after=" + str(cursor))
        for item in data["events"]:
            e = envelope(c, r, item)
            seq = e["sequence"]
            require(type(seq) is int and seq > 0, "invalid_sequence")
            key = digest([r["id"], seq])
            fingerprint = digest(e)
            if seq <= cursor:
                require(c.get("relay_receipt", key, {}).get("fingerprint") == fingerprint,
                        "sequence_conflict")
                continue
            require(seq == cursor + 1, "cursor_gap")
            # Never skip an unauthenticated delivery. A signed but unusable
            # command is isolated without applying any of its side effects.
            c.db.execute("SAVEPOINT relay_item")
            reason = None
            try:
                require(isinstance(e["payload"], dict) and isinstance(e["id"], str)
                        and bool(e["id"]) and type(e["at"]) is int, "invalid_event")
                if "chat" in r["actions"]:
                    chat(c, r, e)
                else:
                    result = ingest(c, r, e["id"], e["payload"], e["at"])
                    if result.get("state") == "poison":
                        reason = "repair_mapping"
            except (Error, KeyError, ValueError, TypeError, AttributeError) as error:
                c.db.execute("ROLLBACK TO relay_item")
                reason = getattr(error, "code", "invalid_event")
                if reason not in {"wrong_project", "wrong_repository", "audience", "denied", "timestamp",
                                  "decision_denied", "replay", "stale_revision", "invalid_event", "incomplete",
                                  "sensitive", "scope", "invalid_id", "delivery_conflict", "missing"}:
                    raise
            finally:
                c.db.execute("RELEASE relay_item")
            if reason:
                quarantined.append(key)
            c.put("relay_receipt", key, dict(route=r["id"], project=r["project"], sequence=seq,
                  fingerprint=fingerprint, quarantine=reason))
            cursor = seq
        return c.put("sync", r["id"], dict(cursor=cursor, complete=True, quarantined=quarantined))
    except (Error, ValueError, KeyError, TypeError, AttributeError) as e:
        return c.put(
            "sync",
            r["id"],
            dict(cursor=cursor, complete=False, quarantined=quarantined,
                 reason=getattr(e, "code", "relay_error"), retry=now() + max(60, getattr(e, "retry", 0))),
        )


def notify(c, r, a):
    q = c.need("question", a["question"])
    require(
        q["state"] == "pending"
        and in_scope(r, q)
        and r.get("preference") != "off"
        and (not r.get("thread") or a.get("thread", r["thread"]) == r["thread"])
        and set(r["members"].values()) <= set(q["audience"]),
        "audience",
    )
    return send(
        c,
        r,
        "notify",
        q["id"] + str(q["rev"]),
        dict(text=q["question"] + " [" + q["id"] + " rev " + str(q["rev"]) + "]", thread=a.get("thread", r.get("thread"))),
        question=q,
    )


def health(c, route):
    if not route["enabled"]:
        return "disabled"
    for key, purpose in (("credential", "integration:"), ("signing", "intake:")):
        if route.get(key):
            grant = c.get("grant", route[key], {})
            if (not grant.get("enabled") or grant.get("expires", 0) <= now()
                    or grant["project"] != route["project"] or grant["action"] != purpose + route["id"]):
                return "credential_unavailable"
    sync = c.get("sync", route["id"])
    if sync and not sync.get("complete"):
        return "incomplete"
    if route.get("hosted") and (not sync or sync["updated"] < now() - 300):
        return "stale"
    return "configured"


def handle(c, op, a):
    if op in ("integrations.plan", "integrations.configure"):
        r = plan(c, a)
        if op == "integrations.plan":
            return r
        if r.get("hosted"):
            p = c.need("project", r["project"])
            trackers.save(c, p, trackers.joined(p, r["id"]))
        return save_route(c, r, a.get("expected", 0))
    if op == "integrations.status":
        return [dict(route=r, sync=c.get("sync", r["id"]), health=health(c, r)) for r in c.all("route")]
    if op == "integrations.discover":
        p = c.need("project", a["project"])
        return dict(
            routes=[r for r in c.all("route") if r["project"] == p["id"]],
            tracker=p.get("tracker", "local"),
            trackers=trackers.of(p),
            sources=c.call("ontology.search", dict(project=p["id"], query="webhook integration workflow"))[
                "sources"
            ],
        )
    if op.startswith("signals.") and op != "signals.accept":
        c.need("project", a["project"])
        route = dict(id="local:" + a["project"], project=a["project"], provider="generic", actions=[])
        results = [ingest(c, route, x["id"], x["payload"], x.get("at", now())) for x in a.get("events", [a])]
        return results if op == "signals.batch" else results[0]
    if op == "effects.reconcile":
        if a.get("kind", "effect") != "effect":
            import publisher_recovery
            return publisher_recovery.readback(c, a)
        e = c.need("effect", a["effect"])
        if e["state"] == "uncertain" and e["action"] == "issue":
            sync(c, c.need("route", e["route"]))
        return c.need("effect", e["id"])
    r = c.need("route", a.get("route", a.get("id")))
    if op == "integrations.remove":
        require(r.get("owned"), "not_owned")
        ticket_start.start_anew(c, r["project"], {r["id"]})
        if r.get("hosted"):
            c.put("sync", r["id"], dict(complete=False, reason="disabled"))
            p = c.need("project", r["project"])
            trackers.save(c, p, trackers.without(p, r["id"]))
        return c.put("route", r["id"], dict(r, enabled=False), a["expected"])
    require(r["enabled"], "disabled")
    if op == "integrations.handoff":
        return handoff(c, r, a)
    if op == "integrations.test":
        if r["provider"] in TRACKERS:
            return dict(count=len(tracked(c, r)))
        if r["provider"] in CHAT:
            path = {
                "slack": "/api/auth.test",
                "teams": "/teams/" + quote(r["target"]) + "/channels/" + quote(r["channel"]),
                "telegram": "/bot/getMe",
            }[r["provider"]]
            return dict(verified=digest(http(c, r, path)))
        return dict(configured=True, observed=any(k["route"] == r["id"] for k in c.all("signal")))
    if op == "integrations.sync":
        open_only = a.get("open_only", False)
        require(type(open_only) is bool and (not open_only or r["provider"] == "github" and "relay" not in r["actions"]),
                "invalid_open_only")
        return relay(c, r) if "relay" in r["actions"] else sync(c, r, open_only=open_only)
    if op == "integrations.send":
        return send(c, r, a["action"], a["key"], a["body"])
    if op == "chat.notify":
        return notify(c, r, a)
    e = envelope(c, r, a)
    if op == "chat.receive":
        return chat(c, r, e)
    require("intake" in r["actions"], "denied")
    return ingest(c, r, e["id"], e["payload"], e["at"])
