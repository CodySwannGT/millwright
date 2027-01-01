"""The issue lists that a project trusts. A product in several repositories often has one for each.

`tracker` names the first one, as it always did, so an older version goes on with that one alone. `trackers` names the
others. A ticket waits only for the list that it came from.
"""
from urllib.parse import urlsplit

from core import Error, digest, now

FRESH = 300


def of(p):
    return [p["tracker"], *p.get("trackers", [])] if p.get("tracker") else []


def joined(p, ident):
    """The project with this list among the trusted ones. It replaces none."""
    if ident in of(p):
        return p
    return dict(p, trackers=[*p.get("trackers", []), ident]) if p.get("tracker") else dict(p, tracker=ident)


def without(p, ident):
    """The project without this list. The only one stays, so that its tickets wait instead of starting unchecked."""
    rest = [key for key in of(p) if key != ident]
    if not rest or ident not in of(p):
        return p
    p = dict(p, tracker=rest[0], trackers=rest[1:])
    if not rest[1:]:
        del p["trackers"]
    return p


def save(c, p, changed):
    """Keep the changed lists, and the project's page with them unless somebody is editing it.

    The factory may have read a list long before it is trusted, or trusted it once before. Its tickets from that time
    were there before, and none of them starts by surprise.
    """
    from knowledge import curate, own_page
    import ticket_start
    if changed == p:
        return p
    ticket_start.start_anew(c, p["id"], set(of(changed)) - set(of(p)))
    follows = own_page(c, p)
    saved = c.put("project", p["id"], changed, p["rev"])
    return curate(c, "project", saved) if follows else saved


def _server(origin):
    """The same address may be written with capitals or with its usual port."""
    u = urlsplit(origin)
    return u.scheme, u.hostname, u.port or dict(https=443, http=80).get(u.scheme), u.path


def single(c, p, route):
    """Two connections to the same issues would take every issue twice."""
    for key in of(p):
        other = c.get("route", key, {})
        same = all(str(other.get(k, "")).casefold() == str(route.get(k, "")).casefold() for k in ("provider", "target"))
        if key != route["id"] and same and (route["provider"] == "github" or _server(other["origin"]) == _server(route["origin"])):
            raise Error("authority_conflict", next="The project already trusts this issue list through " + key + ". Change that route.")


def link(c, t):
    return c.get("source", digest([t["project"], t["external"]]), {}) if t.get("external") else {}


def current(c, p, ident, at=None):
    """Whether this list was read completely a short time ago."""
    sync, route = c.get("sync", ident, {}), c.get("route", ident, {})
    return bool(route.get("enabled") and route.get("project") == p["id"] and "sync" in route["actions"]
                and sync.get("complete") and 0 <= (now() if at is None else at) - sync.get("updated", 0) <= FRESH)


def ready(c, p, t, *, internal=False, at=None):
    """Keep the same checks of the trusted lists for admissions and follow-ups."""
    lists, row = of(p), link(c, t)
    if not lists:
        return True
    # Controller comparisons, owner-pinned releases and requests for advice have no source issue.
    # None of these markers can be set through ticket submission. One list that answers is enough for them.
    if internal:
        return any(current(c, p, key, at) for key in ([row["route"]] if row.get("route") in lists else lists))
    return bool(row.get("route") in lists and current(c, p, row["route"], at) and row.get("ticket") == t["id"]
                and row.get("revision") == t.get("tracker_revision"))


def repository(c, p, ident):
    """Which repository of the project this list belongs to. None when nothing says so."""
    route = c.get("route", ident, {})
    if route.get("repo"):
        return route["repo"]
    if app := route.get("github_app"):
        return c.get("github_app", app, {}).get("repo")
    sources = p.get("dependencies", {}).get("sources", {}) if route.get("provider") == "github" else {}
    return next((name for name, source in sorted(sources.items())
                 if str(source.get("repo", "")).casefold() == route["target"].casefold()), None)


def opened_in(c, p, t):
    """The repository whose issue list holds this ticket. A hint for the agent, never a limit on what it may change."""
    ident = link(c, t).get("route")
    return repository(c, p, ident) if ident else None


def shown(c, p, t):
    """Where a ticket came from, and whether that list can be read now."""
    ident = link(c, t).get("route")
    if not ident:
        return None
    sync = c.get("sync", ident, {})
    return dict(id=ident, repository=repository(c, p, ident), current=current(c, p, ident),
                read=sync.get("updated") if sync.get("complete") else None, **({"trusted": ident in of(p)} if of(p) else {}))
