"""A key for each place outside the factory where people plan with agents. The key says what that place may do.

It lists projects and allows to read, or to read and open tickets. Text from documents and code is part of it only when the owner says so. Whoever looks after the place decides who is in it,
and everybody there has the rights of the key. No key approves anything, answers for a person or changes a setting.

Keys are kept with the inspection keys, as digests. So a restored backup drops them, also in an older version.
"""
from pathlib import Path
import re
import secrets
import sqlite3
import time
import unicodedata
import urllib.parse

import credential_text
import known
import ticket_notice
import ticket_start
import trackers
import upstream
from core import Error, digest, now, require, safe
from operations import OUTSIDE as OPS

SOURCE, USED = "outside", "outside_used"
PREFIX = "outside:"
MAY = dict(read=("outside.projects", "outside.ask", "outside.tickets"),
           tickets=("outside.projects", "outside.ask", "outside.tickets", "outside.open"))
TITLE, TEXT, LINK, DAY, PAGE = 200, 20_000, 1000, 50, 50
# They take room or change a letter, and nobody sees them. The rest is known by its kind.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0d\uffa0\U000e0100-\U000e01ef]")
MERGE = "waiting for a merge"
STATES = dict(completed="done", cancelled="closed", rejected="closed", superseded="closed", suspended="stopped",
              **dict.fromkeys(("planning", "implementing"), "being worked on"),
              **dict.fromkeys(("verifying", "integrating", "integrated", "staging", "observing", "sync_pending"), "being checked"))


def handle(c, op, a):
    if op in MAY["tickets"]:
        require(c.role == "outside" and op in MAY[c.place["may"]], "denied")
        return {"outside.projects": _projects, "outside.ask": _ask, "outside.tickets": _tickets, "outside.open": _open}[op](c, a)
    require(c.role == c.actor == "owner", "denied")
    if op == "outside.list":
        require(not a, "unexpected_arguments")
        return [_shown(g, c.get(USED, g["outside"], {}).get("at")) for g in _keys(c)]
    g = _named(c, safe(a["id"]))
    if op == "outside.allow":
        return _allow(c, a, g)
    require(g, "missing_place")
    require(a.get("expected") == g["rev"], "stale_revision")
    c.delete("access", g["id"])
    return dict(_shown(g), revoked=True)


def _keys(c):
    return sorted((g for g in c.all("access") if g.get("outside")), key=lambda g: g["outside"])


def _ended(g):
    """For good. Somebody may also have switched it off with access.revoke, the only way in an older version."""
    return not g["enabled"] or "expires" in g and g["expires"] <= now()


def _named(c, name):
    return next((g for g in _keys(c) if g["outside"] == name), None)


def _shown(g, used=None):
    return dict(id=g["outside"], revision=g["rev"], expired=_ended(g), **({"used": used} if used else {}),
                **{k: g[k] for k in ("projects", "may", "source", "made", "expires") if g.get(k)})


def _allow(c, a, old):
    """Show first, then do exactly that. An existing place keeps its key unless a file for a new one is named."""
    require(set(a) <= {"id", "projects", "may", "source", "expires", "expected", "output", "approve"}, "invalid_place")
    projects = a.get("projects")
    require(isinstance(projects, list) and projects and all(isinstance(p, str) for p in projects), "invalid_projects",
            "projects lists what this place may ask about.")
    projects = sorted({c.need("project", safe(p))["id"] for p in projects})
    require(a.get("expected", 0) == (old or {}).get("rev", 0), "stale_revision")
    # What is not named stays as it is. Only a null takes the end away.
    may, until = a.get("may", (old or {}).get("may", "read")), a.get("expires", (old or {}).get("expires"))
    source = a.get("source", bool((old or {}).get("source")))
    require(may in MAY, "invalid_rights", "may is read or tickets.")
    require(type(source) is bool, "invalid_rights", "source is true when this place may also read text from the documents and the code.")
    require(until is None or type(until) is int and until > now(), "invalid_expiry",
            "expires is when the key ends, in seconds and still ahead. null means that it does not end by itself.")
    require(a.get("output") or old and not _ended(old), "output_required", "Name a new private file for the key with output.")
    wanted = dict(outside=a["id"], projects=projects, may=may, **({"source": True} if source else {}), **({"expires": until} if until else {}))
    plan = dict(wanted, new_key=bool(a.get("output")), revision=(old or {}).get("rev", 0), instance=c.instance)
    approve = digest(plan)
    if "approve" not in a:
        return dict(plan, applied=False, approve=approve, meaning=_meaning(wanted))
    require(a["approve"] == approve, "approval_changed")
    kept = dict(wanted, enabled=True, made=(old or {}).get("made") or now())
    if not a.get("output"):
        return dict(_shown(c.put("access", old["id"], kept, old["rev"])), applied=True)
    import ops

    secret = PREFIX + secrets.token_hex(32)
    ops.write(Path(a["output"]), secret + "\n", True)
    if old:
        c.delete("access", old["id"])
    return dict(_shown(c.put("access", digest(secret), dict(kept, made=now()), 0)), applied=True)


def _meaning(g):
    does = "read what is known about them and see their tickets" + (", and open tickets" if g["may"] == "tickets" else "")
    return (f"Everybody in this place may {does}: {', '.join(g['projects'])}. "
            + ("That includes paragraphs of their documents and lines of their code. " if g.get("source")
               else "Text from their documents and code stays out. With source true it is included. ") + "What they read leaves the factory. "
            + ("Their tickets start within the limits of each project, like any other from the team. " if g["may"] == "tickets" else "")
            + "The key approves nothing, answers for nobody and changes no setting. "
            + (f"It ends on {time.strftime('%Y-%m-%d %H:%M', time.gmtime(g['expires']))} UTC." if g.get("expires") else "It does not end by itself."))


def authorize(c, token, op):
    """Everything a request with such a key may do is decided here, before anything is read."""
    g = c.get("access", digest(token))
    require(g and g.get("outside") and not _ended(g), "UNAUTHENTICATED")
    c.actor, c.role, c.place = "outside." + g["outside"], "outside", g
    require(op in MAY[g["may"]], "denied")


def used(c):
    """Once an hour is enough to see which keys are in use. It is kept apart, so that it does not change the key itself.

    It comes after the answer and gives up when somebody else writes. A question never holds up the factory's own work.
    """
    if c.get(USED, c.place["outside"], {}).get("at", 0) >= now() - 3600:
        return
    try:
        if c.snapshot:
            c.unlock()
            c.db.execute("PRAGMA query_only=OFF")
            c.db.execute("PRAGMA busy_timeout=200")
            c.lock()
        c.put(USED, c.place["outside"], dict(at=now()))
        if c.snapshot:
            c.unlock()
    except (sqlite3.OperationalError, Error):
        pass  # Another controller may have taken over in the meantime. The answer is still good.


def _project(c, a):
    """The project that is meant. Another one looks the same as one that does not exist."""
    mine = c.place["projects"]
    require("project" in a or len(mine) == 1, "choose_project", "This key covers several projects: " + ", ".join(mine))
    require(a.get("project", mine[0]) in mine, "unknown_project", "This key covers: " + ", ".join(mine))
    return c.need("project", a.get("project", mine[0]))


def _projects(c, a):
    require(not a, "unexpected_arguments")
    return dict(projects=[dict(project=p["id"], repositories=sorted(p["mirrors"])) for key in c.place["projects"]
                          if (p := c.get("project", key))], may_open_tickets=c.place["may"] == "tickets",
                may_read_source=bool(c.place.get("source")))


def _ask(c, a):
    require(set(a) <= {"project", "query", "limit"}, "invalid_query")
    found = known.ask(c, dict(a, project=_project(c, a)["id"]))
    if c.place.get("source"):
        return found
    # Who may know what was decided may not for that reason read the source.
    return dict({key: found[key] for key in ("project", "facts", "authority", "authorized")},
                not_included="This key does not cover the text of documents and code. Its owner can add that with source in outside.allow.")


def _state(c, t):
    if t.get("external_closed") and t["state"] != "completed":
        return "closed"
    if upstream.moves(c, t):
        return MERGE if t["cause"] == upstream.SENT else "being checked"
    return "being worked on" if t.get("attempt") else STATES.get(t["state"], "waiting")


def _waits(c, p, t):
    """Whether somebody has to do something before this goes on. What exactly stays in the factory."""
    gaps = not (t["scope"] and t["acceptance"]) and not (ticket_start.active(c, p["id"]) or {}).get("agent")
    return _state(c, t) in ("stopped", MERGE) or _state(c, t) == "waiting" and bool(
        t.get("hold") or gaps or not t.get("authorized") and ticket_start.reasons(c, p, t, admit=False))


def _ticket(c, p, t, usual):
    title = usual.hide(t["title"], only_value=True) if credential_text.near(t["title"]) else t["title"]
    row = dict(ticket=t["id"], title=title, state=_state(c, t), waits_for_a_person=_waits(c, p, t), changed=t["updated"])
    if ident := trackers.link(c, t).get("route"):
        row["issue"] = dict(list=ident, number=t["external"].split("/", 1)[1], **({"repository": r} if (r := trackers.repository(c, p, ident)) else {}))
    if t.get("opened_by", {}).get("place") == c.place["outside"]:
        row["opened_here"] = True
    return row


def _tickets(c, a):
    require(set(a) <= {"project", "state", "offset"}, "invalid_list")
    p, state, start = _project(c, a), a.get("state", "open"), a.get("offset", 0)
    require(state in ("open", "all") and type(start) is int and start >= 0, "invalid_list", "state is open or all.")
    found = [t for t in c.all("ticket") if t["project"] == p["id"] and not t.get("instrument") and t["role"] == "implementation"
             and (state == "all" or _state(c, t) not in ("done", "closed"))]
    found.sort(key=lambda t: (-t["updated"], t["id"]))
    usual = known.ordinary(c, p["id"])
    return dict(project=p["id"], tickets=[_ticket(c, p, t, usual) for t in found[start:start + PAGE]],
                next=start + PAGE if len(found) > start + PAGE else None, authorized=False)


def _address(link):
    try:
        u = urllib.parse.urlsplit(link) if isinstance(link, str) and len(link) <= LINK and link.isprintable() and " " not in link else None
        return bool(u and u.scheme == "https" and u.hostname and u.port != 0 and not u.username and not u.password and ticket_notice.hidden(link) == link)
    except ValueError:
        return False


def _visible(text):
    """Whoever approves a ticket must see all that an agent will read. Emoji and scripts that need joining signs stay whole."""
    kept, kind = [], unicodedata.category
    text = _UNSEEN.sub("", text.replace("\r\n", "\n"))
    for ch, after in zip(text, text[1:] + " "):
        before = kept[-1] if kept else " "
        if ch in "\ufe0e\ufe0f":  # Says how a symbol looks.
            good = kind(before)[0] == "S" or before in "\u203c\u2049" or after == "\u20e3"
        elif ch in "\u200c\u200d":  # Joins or parts two letters, or two emoji.
            good = all(not x.isascii() and (kind(x)[0] in "LMS") for x in (before, after))
        else:
            good = ch in "\n\t" or kind(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn")
        if good:
            kept.append(ch)
    return "".join(kept)


def _open(c, a):
    """An ordinary ticket of the team. The project's own limits decide whether it starts."""
    import work

    require(set(a) <= {"project", "title", "text", "link"}
            and all(isinstance(a.get(k), str) and 0 < len(a[k].strip()) <= most for k, most in (("title", TITLE), ("text", TEXT))),
            "invalid_ticket", f"title has up to {TITLE} signs and text up to {TEXT}.")
    p, link = _project(c, a), a.get("link")
    require(link is None or _address(link), "invalid_link", "link is the https address of the conversation.")
    seen = {k: _visible(a[k]).strip() for k in ("title", "text")}
    title, text = (ticket_notice.hidden(seen[k]) for k in ("title", "text"))
    title = " ".join(title.split())
    require(title and text, "invalid_ticket", "title and text need something that a person can read.")
    rule = ticket_start.active(c, p["id"])
    # A project that works from its issue lists takes nothing beside them, unless every ticket may start.
    require(not trackers.of(p) or rule and rule["tickets"] == "everything", "issue_required",
            "This project takes its work from its issue lists. Open an issue there: " + ", ".join(trackers.of(p)))
    place, same = c.place["outside"], [t for t in c.all("ticket") if t.get("opened_by", {}).get("place") == c.place["outside"]]
    # What was done once and is wanted again deserves another ticket. What somebody said no to stays closed.
    done = sorted(t["id"] for t in same if t["title"] == title and _state(c, t) == "done")
    ident = digest([SOURCE, p["id"], place, title, text, done])
    if not any(t["dedup"] == ident for t in same):
        require(sum(t["created"] > now() - 86400 for t in same) < DAY, "too_many_tickets", f"This place opened {DAY} tickets within a day.")
    t = work.submit(c, dict(project=p["id"], title=title, value=text[:500], instructions=text, source=SOURCE, dedup=ident),
                    opened_by=dict(place=place, **({"link": link} if link else {})))
    gone = ["Something that looked like a password or a key"] if (title, text) != (" ".join(seen["title"].split()), seen["text"]) else []
    gone += ["Signs that nobody can see"] if any(_visible(a[k]) != a[k].replace("\r\n", "\n") for k in seen) else []
    return dict(_ticket(c, p, t, known.ordinary(c, p["id"])), project=p["id"], authorized=False,
                **({"left_out": gone} if gone else {}))
