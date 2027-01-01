"""Put the factory's own tickets on the team's issue list, where people look.

An agent notices a fault, an alert comes in, or an agent outside asks for something. Such a ticket is only in the factory,
so nobody sees it when it needs a person, and nobody can say "not now". Once the owner allows it, each gets one issue. The
issue carries a mark, and the next read of the list connects the two by it. Then it is a ticket like any other.
"""
import json
import re

import signals
import ticket_notice
import ticket_start
import trackers
from core import Error, digest, now, require

KIND = "ticket_issue"
OUTSIDE = "outside"  # As in outside.py, which needs this module's neighbours.
UNSEEN, LONGEST = 900, 4300
CLOSED = dict(state="closed", state_reason="completed")
REFUSED = re.compile(r"http_4(?!01|08|09|25|29)\d\d")  # The tracker said no, so nothing was written.


def own(t):
    """Opened by the factory itself or through it. A part of another ticket stays with that one."""
    return (t["role"] == "implementation" and not t.get("parent") and not any(t.get(k) for k in ticket_start.OWN_APPROVAL)
            and (t["source"] in (*ticket_start.FACTORY, OUTSIDE) or bool(t.get("episode"))))


def missing(t, rule):
    return bool(rule["tell"].get("open") and own(t) and not t.get("external")
                and t["state"] not in (*ticket_start.LANDED, "superseded"))


def writable(c, p):
    lists = trackers.of(p) or sorted(r["id"] for r in c.all("route") if r["project"] == p["id"])
    return [r for key in lists if (r := c.get("route", key, {})).get("enabled") and {"sync", "issue"} <= set(r["actions"])]


def _list(c, t):
    """What was noticed during a ticket goes on that ticket's list, everything else on the project's first one."""
    lists = writable(c, c.need("project", t["project"]))
    require(lists, "tracker_read_only")
    home = ticket_start.link(c, c.get("ticket", t.get("noticed_in") or "", {})).get("route")
    return next((r for r in lists if r["id"] == home), lists[0])


def _words(c, t):
    """For people. What an agent is told to check first is no news for them, and nobody is called by name."""
    said = t.get("instructions") or ""
    if t["source"] == ticket_notice.SOURCE:
        origin = c.get("ticket", t.get("noticed_in") or "", {})
        number = origin["external"].split("/", 1)[1] if ticket_start.link(c, origin).get("route") == _list(c, t)["id"] else ""
        number = "#" + number if number.isdigit() else number
        said, lead = said.partition("\n\n")[2], "An agent noticed this while it worked on " + (number or "another ticket") + "."
    elif t["source"] == OUTSIDE:
        by = t.get("opened_by", {})
        lead = "This was opened from " + by.get("place", "outside") + "." + (" " + by["link"] if by.get("link") else "")
    else:
        lead = "An alert opened this." if t.get("episode") else "The factory opened this."
    said = said.strip() or (t["value"] if t["value"] != t["title"] else "")
    lead += " It goes on by itself as far as it may. To stop it, close this issue."
    said, lead = said.replace("@", "@\u200b"), lead.replace("@", "@\u200b")
    if len(said) > LONGEST - len(lead):
        said = said[:LONGEST - len(lead)] + "… (The rest is in the factory.)"
    return "\n\n".join(x for x in (said, lead) if x)


def open_one(c, t):
    """Write it down, then send it. A list that everybody can read gets none: what was noticed may be a security hole."""
    import ticket_voice

    row = c.get(ticket_voice.KIND, t["id"], {})
    if row.get("issue"):
        # It was sent. The next complete read of the list shows it. It is never sent again while that is open.
        sent = c.need("effect", row["issue"])
        late = sent["updated"] + UNSEEN < c.get("sync", sent["route"], {}).get("updated", 0)
        ticket_voice._save(c, t, next=now() + UNSEEN, tries=row.get("tries", 0), problem="issue_not_seen" if late else None)
        return 0
    r, used = _list(c, t), 1
    if r["provider"] == "github":
        used += 1
        require(signals.http(c, r, "/repos/" + r["target"]).get("private") is True, "public_list")
    key = digest([t["id"], row.get("turned_down", 0)])
    eid = signals.effect(c, r, "issue", key)
    kept = c.get(KIND, eid) or c.put(KIND, eid, dict(ticket=t["id"], project=t["project"], route=r["id"], title=t["title"], text=_words(c, t)))
    sent = signals.send(c, r, "issue", key, dict(title=kept["title"], text=kept["text"]))
    if sent["state"] == "uncertain" and REFUSED.fullmatch(sent.get("reason", "")):
        c.delete(KIND, eid)
        ticket_voice._save(c, t, turned_down=row.get("turned_down", 0) + 1)
    require(sent["state"] != "retry" and c.get(KIND, eid), sent.get("reason") or "issue_not_opened")
    ticket_voice._save(c, t, issue=eid, tries=0, problem=None, next=now() + UNSEEN)
    return used


def found(c, r, body):
    """The ticket of an issue that the factory did not know yet. A copy of the mark finds none: its ticket has an issue."""
    for mark in re.findall("mw-([a-f0-9]{64})", body):
        row = c.get(KIND, mark, {})
        t = c.get("ticket", row.get("ticket") or "")
        if t and row["route"] == r["id"] and not t.get("external") and c.get("effect", mark, {}).get("state") in ("uncertain", "delivered"):
            return t, row
    return None, None


def connect(c, t, row, external):
    """From now on it is a ticket like any other. What it has to say can be said at once."""
    import ticket_voice

    ticket_voice._save(c, t, next=0, tries=0, problem=None)
    return c.put("ticket", t["id"], dict(t, external=external, own_issue=row["id"]))


def edited(r, body, row):
    """Whether somebody changed the text before the factory read it for the first time. Trackers write signs in their own way."""
    bare = lambda text: "".join(x for x in re.sub("mw-[a-f0-9]{64}", "", text).casefold() if x.isalnum())
    return bare(signals.plain(json.loads(body)) if r["provider"] == "jira" else body) != bare(row["text"])


def close(c, r, key):
    """In Linear and Jira the status closes it. On GitHub a label does not. Asking twice does no harm."""
    signals.http(c, r, f"/repos/{r['target']}/issues/{int(key)}", CLOSED, method="PATCH")
