"""An agent notices something that does not belong to its ticket. It becomes a ticket of its own.

The agent only describes it, in its last message. Plain code opens the ticket, and the owner's setting decides
whether it starts. The agent's own ticket never gets wider, and a bad list never harms the finished work.
"""
import json
import re

import delivery_checks
import response_edits
import ticket_start
from core import Error, digest, require

SOURCE = "ticket.notice"
EACH, MOST = 3, dict(title=120, problem=1500, where=300)
ASK = ("If you notice a fault that does not belong to this ticket, leave it as it is and report it. {how} "
       '"noticed": [{{"title": "...", "problem": "What is wrong and how you can tell", "where": "repo/path"}}]{end}. '
       f"At most {EACH}, only what you saw yourself in the source and what would do harm if it stayed. No matters of "
       "taste, no wishes, no names of people, no credentials. Leave it out when there is nothing.")


# A password may be an ordinary word. Rather an ordinary word too few in a ticket than a password in it.
PASSWORD = re.compile(r"""(?i)((?:pass(?:word|wd|phrase|code)|pwd)["'`]?\s{0,3}[:=]\s{0,3}["'`]?)(?!\[left out\])[^\s"'`]{4,}""")


def _open(c, t):
    return [x for x in c.all("ticket") if x.get("noticed_in") == t["id"]]


def offer(c, t, *, edits=False):
    """What the agent is told. Nothing, where tickets wait for the owner anyway or runs are compared with each other.

    An agent that answers with edits puts the list into that same object. Two answers could cost it the work.
    """
    p = c.need("project", t["project"])
    if (t["role"] != "implementation" or not ticket_start.active(c, p["id"]) or not ticket_start.ordinary(p, t)
            or t.get("depth", 0) >= 6 or len(_open(c, t)) >= EACH):
        return {}
    return dict(notice=ASK.format(how='Add this to the same JSON object, after "edits":', end="") if edits
                else ASK.format(how="End your last message with {", end="}"))


def read(provider, raw):
    """The list at the end of the agent's last message."""
    if provider == "codex":
        rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
        text = next((x["item"]["text"] for x in reversed(rows)
                     if x["type"] == "item.completed" and x["item"]["type"] == "agent_message"), "")
    elif provider == "claude":
        text = json.loads(raw).get("result") or ""
    else:
        return json.loads(raw).get("noticed", [])
    try:
        whole = json.loads(text)
        return whole.get("noticed", []) if isinstance(whole, dict) else []
    except ValueError:
        found = [m.start() for m in response_edits.NOTICED.finditer(text)]
        return json.JSONDecoder().raw_decode(text[found[-1]:])[0]["noticed"] if found else []


def _same(title):
    return " ".join(re.findall(r"\w+", title.casefold()))


def take(c, t, provider, raw):
    """Open what holds up. Whatever is wrong with the list, the work itself goes on."""
    if not offer(c, t):
        return
    try:
        rows = read(provider, raw)
        require(isinstance(rows, list), "invalid_notice")
    except (Error, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        c.event("notice_ignored", t["id"], dict(project=t["project"], why="invalid_notice"))
        return
    room = EACH - len(_open(c, t))
    for n, row in enumerate(rows):
        try:
            require(n < room, "too_many_notices")
            _submit(c, t, row)
        except (Error, TypeError, ValueError) as e:
            c.event("notice_ignored", t["id"], dict(project=t["project"], why=getattr(e, "code", "invalid_notice")))
            if n >= room:
                return


def _hidden(text):
    """A key in the source is worth a ticket. The key itself is not repeated."""
    import intake

    require("-----BEGIN" not in text, "notice_holds_credential")
    text = delivery_checks.SECRET.sub(b"[left out]", text.encode(errors="replace")).decode()
    text = intake._CREDENTIAL.sub(lambda m: (m[1] + ": " if m[1] else "") + "[left out]", intake._KEY.sub("[left out]", text))
    return PASSWORD.sub(r"\1[left out]", text)


def _submit(c, t, row):
    import work

    require(isinstance(row, dict) and {"title", "problem"} <= set(row) <= set(MOST)
            and all(isinstance(v, str) and v.strip() and len(v) <= MOST[k] for k, v in row.items()), "invalid_notice")
    title, problem, where = (_hidden(row.get(k, "")).strip() for k in ("title", "problem", "where"))
    title = " ".join(title.split())
    name = _same(title)
    require(name, "invalid_notice")
    # Known already, or a person said no to it. What was done once and is back deserves another ticket.
    same = [x for x in c.all("ticket") if x["project"] == t["project"] and _same(x["title"]) == name]
    require(all(x["state"] in ("completed", "superseded") or x["state"] not in ("cancelled", "rejected") and x.get("external_closed")
                and ticket_start.link(c, x).get("seen", {}).get("finished") for x in same), "known_already")
    # What a stranger wrote may have led the agent here. So this one waits for its own yes, as theirs did.
    ask = ticket_start.origin(c, t) == "outside"
    work.submit(c, dict(
        project=t["project"], title=title, value=problem[:500], source=SOURCE, priority=t["priority"],
        instructions=f"An agent noticed this while it worked on {t['id']}. Check first that it is so.\n\n{problem}"
                     + (f"\n\nWhere: {where}" if where else ""),
        dedup=digest([SOURCE, t["project"], name, sorted(x["id"] for x in same)])), noticed_in=t, ask=ask)
