"""How much of people's time a project's tickets need. That is what `start.set` is meant to save, so it is counted."""
import json
import statistics

from core import now

DAYS = 30


def count(c, project):
    """What was finished lately, how much of it by itself, and what somebody had to do for the rest."""
    since = now() - DAYS * 86400
    tickets = {t["id"] for t in c.all("ticket") if t["project"] == project and t["role"] == "implementation"}
    # Nothing that counts has happened to the others, so their history need not be read.
    lately = tickets & {id for id, in c.db.execute("select distinct id from events where kind='ticket' and at>=?", (since,))}
    before, needed, done, did = {}, set(), set(), dict(questions=0, approvals=0, restarts=0)

    def somebody(ticket, what, at):
        needed.add(ticket)
        did[what] += at >= since

    for ticket, at, state, yes, cause in c.db.execute("""
            select id, at, json_extract(data,'$.body.state'), json_extract(data,'$.body.authorized'), json_extract(data,'$.body.cause')
            from events where kind='ticket' and id in (select value from json_each(?)) order by id, seq""", (json.dumps(sorted(lately)),)):
        old = before.get(ticket)
        before[ticket] = (state, yes)
        # The factory itself never approves a ticket and never changes one that has stopped.
        if old and yes and not old[1]:
            somebody(ticket, "approvals", at)
        elif old and old[0] == "suspended" and cause == "revised":
            somebody(ticket, "restarts", at)
        if state == "completed" and (not old or old[0] != state) and at >= since:
            done.add(ticket)
    asked, waits = {}, []
    for question, at in c.db.execute("select id, min(at) from events where kind='question' group by id"):
        asked[question] = at
    for question, at in c.db.execute("""select id, min(at) from events where kind='question'
                                        and json_extract(data,'$.body.state')='answered' group by id"""):
        q = c.get("question", question, {})
        about = tickets & set(q.get("tickets") or ())
        if about and q.get("respondent_kind") != "agent":
            needed |= about
            if at >= since:
                did["questions"] += 1
                waits.append((at - asked[question]) / 3600)
    still = sum(q["state"] == "pending" and bool(tickets & set(q.get("tickets") or ())) for q in c.all("question"))
    return dict(days=DAYS, finished=len(done), by_themselves=len(done - needed), somebody_had_to=did, open_questions=still,
                hours_to_an_answer=dict(middle=round(statistics.median(waits), 1), longest=round(max(waits), 1)) if waits else None)
