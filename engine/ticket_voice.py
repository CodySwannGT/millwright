"""Say on the ticket itself what a person has to know: a question, that work began, that it is done.

The owner turns this on. A comment is sent once and never repeated when its fate is unknown. A status is only a sign
for people. When the factory moves a ticket, that is nobody's yes.
"""
from datetime import datetime
import re

import blind_checks
import cut_off
import delivery_checks
import signals
import ticket_issue
import ticket_start
import upstream
from core import Error, digest, now, require

KIND = "ticket_voice"
STATES, SWITCHES = ("working", "person", "done"), ("ask", "open")
MARK = re.compile(r"mw-(?:comment-)?[0-9a-f]{64}")
EACH, WAIT, LISTEN, SETTLED, CLOCKS = 5, 300, 120, 300, 120
REFUSED = ("The answer seems to hold a password or a key, so it was not taken. Please take it out of the comment, replace that "
           "password or key wherever it is used, and answer without it.")
ELSEWHERE = "This waits for a decision that the people who run the factory were asked for. There is nothing to do here."
STOPPED = "An agent began with this and could not finish it (`{}`). Somebody who runs the factory has to look at it."
CUT_OFF = "Work on this was cut off and does not go on by itself, because {}. Somebody who runs the factory has to look at it."
ENDED = ("An agent could not finish this, and it does not go on by itself, because {}. Somebody who runs the factory has to look "
         "at it. A smaller ticket, or more time for this one, may be enough.")
LOOKED = ("An agent made this change, and another agent found something wrong with it each time, so nothing went out. Somebody "
          "who runs the factory has to look at it. What was found is kept there.")
UNSEEN = ("An agent made this change, and no other agent could see that as much is checked as before, so nothing went out. Somebody "
          "who runs the factory has to look at it.")
SEND = ("The change for this is finished and checked. It is not in the project's repository yet, because the factory does not send "
        "it there by itself. Somebody who runs the factory can send it.")
DECLINED = ("The pull request for this was closed and nothing was merged. If the change is still wanted, please say in the text of this "
            "ticket what has to be different. Then an agent takes it up again.")
CHECK = ("The change for this is ready, but a check of this project can never pass, whatever anybody changes (`{}`). Somebody who "
         "runs the factory has to correct that check. Then this goes on by itself.")
APPROVAL = "This needs a yes from the people who run the factory before work starts, because {}. There is nothing to do here."
BIG = dict(start_risk="it could do harm if it goes wrong", start_budget="it is bigger than what may start by itself",
           start_chain="it came out of a long row of other tickets")
WORKING = ("planning", "implementing", "verifying", "integrating", "integrated", "observing")
STUCK = ("An agent could not work out what to change here, or how to tell that it worked. Please describe the result you "
         "want and where it should show, in the text of this ticket.")
SECRET = ("This ticket seems to hold a password or a key, so no agent reads it. Please take it out of the text and the "
          "comments, and replace that password or key wherever it is used.")
# Words on the ticket would not help here. Only somebody with access to the factory can settle it.
INSIDE = {"written_by_a_person", "approved_since", "question_cannot_be_sent"}
LOOK = ("This cannot go on by itself, because what was set for this ticket and its text do not go together (`{}`). Somebody "
        "who runs the factory has to look at it. There is nothing to do here.")
TITLE = ("The title of this ticket looks as if it held a password or a key, so no agent reads the ticket. If it does hold one, "
         "please replace that password or key wherever it is used. In any case, write the title in other words.")
# The tracker said no, and nothing was moved. Any other fault leaves open whether the ticket was moved.
NOT_MOVED = re.compile(r"http_4(?!08|09|25|29)\d\d|unknown_status")


def validate(c, project, rule, value):
    require(isinstance(value, dict) and set(value) <= {*SWITCHES, *STATES} and value and type(value.get("ask", False)) is bool
            and ticket_issue.valid(value.get("open", False))
            and all(isinstance(value[k], str) and 0 < len(value[k].strip()) <= 100 for k in STATES if k in value),
            "invalid_tell", "tell takes ask (true or false), open (true, false or private_lists) and the names for working, person and done.")
    value = {k: v if k in SWITCHES else v.strip() for k, v in value.items()}
    names = [value[k].casefold() for k in STATES if k in value]
    require(len(set(names)) == len(names) and not set(names) & {*rule["ready"], *rule["hold"]}, "status_conflict")
    require(any(r["project"] == project and {"sync", "issue"} <= set(r["actions"]) and r["enabled"] for r in c.all("route")),
            "tracker_read_only", "This project's tracker connection may only read. Allow it to write issues first.")
    # Taking this one off after a move would also take the ticket out of the factory's list.
    apps = [c.get("github_app", r["github_app"], {}) for r in c.all("route") if r["project"] == project and r.get("github_app")]
    require(not {(app.get("label") or "").casefold() for app in apps} & set(names), "status_conflict",
            "The GitHub App uses this label to tell which issues are the factory's. Choose another one for the status.")
    return value


def warnings(c, project, tell):
    """Connections that may sign in as a person, and lists that nobody has vouched for.

    Only a GitHub App is sure to have an account of its own.
    """
    routes = sorted(r["id"] for r in c.all("route") if r["project"] == project and r["enabled"] and not r.get("github_app")
                    and {"sync", "issue"} <= set(r["actions"])) if tell and tell.get("ask") else []
    found = [dict(code="account_may_be_a_person", routes=routes, meaning=(
        "This connection signs in with a token. If the token belongs to a person, the factory's own comments are told "
        "apart only by their mark, and whatever else posts with that token can answer as that person. Use a GitHub App "
        "or an account that only the factory uses."))] if routes else []
    if lists := ticket_issue.unnamed(c, project, tell):
        found.append(dict(code="list_not_named", routes=lists, meaning=(
            "Nobody has said who can read these lists, so the factory opens no issue there. Name them under private_lists "
            "if only people who may know of a security hole can read them.")))
    return found


def placed(c, t, route, marks):
    """Whether the ticket is where the factory put it, or meant to. A label stands beside the others, so it hides nothing.

    Once somebody moves it elsewhere, where it is and where it goes next is their word.
    """
    row = c.get(KIND, t["id"], {})
    if route["provider"] == "github":
        return False
    if row.get("moving") and row["moving"].casefold() in marks:
        # The reply was lost. Now it is clear that the move arrived.
        _arrived(c, t, row["moving"], row["origin"])
        return True
    if row.get("status") and row["status"].casefold() in marks:
        return True
    if row.get("status"):  # A move that failed is over as well. Otherwise it would later pass for the factory's.
        c.put(KIND, t["id"], dict(row, status=None, before=None, moving=None))
    return False


def unmoved(c, t, marks):
    """Whether it is where the factory put it last, or the factory never moved it."""
    at = c.get(KIND, t["id"], {}).get("status")
    return not at or at.casefold() in {m.strip().casefold() for m in marks}


def _arrived(c, t, name, origin):
    """Remember where the ticket was before the factory first moved it."""
    row = c.get(KIND, t["id"], {})
    own = row.get("status") and origin and row["status"].casefold() == origin.casefold()
    _save(c, t, status=name, before=row.get("before") if own else origin, moving=None)


def _questions(c, t):
    """Every open question of this ticket, and those that may stand on it: what the agent asked that fills it in."""
    import ticket_prepare

    found = sorted((q for q in c.all("question") if q["state"] == "pending" and t["id"] in q["tickets"]), key=lambda q: q["id"])
    mine = c.get(ticket_prepare.KIND, t["id"], {}).get("asked", [])
    return found, [q for q in found if q["id"] in mine]


def _given_up(c, t):
    """Why no agent will try this ticket again as it is. A fault that can still pass is no reason to bother anybody."""
    import ticket_prepare

    row = c.get(ticket_prepare.KIND, t["id"], {})
    final = row.get("state") == "failed" and (row.get("key") or row["runs"] >= ticket_prepare.RUNS)
    return row["why"] if final and row["text"] == ticket_start.text(t) and not t.get("attempt") else None


def _too_big(c, t):
    """Only the owner can start this one. Whose ticket it is, or how old, is no news for the people on it."""
    import work

    if t.get("authorized") or t.get("attempt") or t["state"] not in work.CLAIMABLE:
        return None
    return next((BIG[r] for r in ticket_start.reasons(c, c.need("project", t["project"]), t, admit=False) if r in BIG), None)


def _stopped(c, t):
    """Work that ended without a result, and nothing took it up again or will: its tries are used up."""
    import work

    last = c.get("attempt", t.get("last_attempt") or "", {})
    over = t["state"] == "suspended" or t["state"] in work.CLAIMABLE and work.counted(t) >= t.get("max_attempts", 4)
    return (over and not upstream.moves(c, t) and not t.get("attempt") and last.get("ended", now()) + SETTLED <= now()
            and not cut_off.ending(c, t) and not cut_off.pauses(c, t))


def _dropped(t):
    """Nobody waits for this any more. The factory says nothing new and only takes its own sign back."""
    return t["state"] in ("cancelled", "rejected", "superseded") or t["state"] != "completed" and bool(t.get("external_closed"))


def _wanted(c, t, rule, row, open_questions):
    if _dropped(t):
        return None
    if t["state"] == "completed":
        # What was finished before the owner turned this on is no news.
        ended = c.get("attempt", t.get("last_attempt") or "", {}).get("ended", 0)
        return "done" if row.get("wanted") or ended >= rule["tell_since"] else None
    if open_questions or _given_up(c, t) or _stopped(c, t) or _too_big(c, t):
        return "person"
    return "working" if t.get("attempt") or t["state"] in WORKING or upstream.moves(c, t) else None


def schedule(c):
    """A few steps for each pass, for those first that waited longest. One ticket that fails never holds up another."""
    system = c.need("system", "instance")
    if not system["autonomous"] or system["paused"]:
        return
    left, due = EACH, []
    rules = {r["project"]: r for r in c.all(ticket_start.KIND) if r.get("tell") and r["tickets"] != "ask"}
    for t in c.all("ticket") if rules else ():
        if t["project"] in rules and (t.get("external") or ticket_issue.missing(t, rules[t["project"]])):
            at = c.get(KIND, t["id"], {}).get("next", t["created"])
            if at <= now():
                due.append((at, t["id"]))
    for _, key in sorted(due):
        if left <= 0:
            return
        t = c.need("ticket", key)
        route = c.get("route", ticket_start.link(c, t).get("route") or "", {})
        if t.get("external") and (not route.get("enabled") or not {"sync", "issue"} <= set(route.get("actions", ()))
                                  or t.get("external_closed") and route["provider"] != "github"):
            continue
        if ticket_start.held(c, t):
            # A person said not now. The ticket stays where it is. What there is to say comes after the hold.
            row = c.get(KIND, key, {})
            if row.get("wanted"):
                c.put(KIND, key, dict(row, wanted=None))
            continue
        try:
            left -= _one(c, t, rules[t["project"]], route) if t.get("external") else ticket_issue.open_one(c, t)
        except (Error, KeyError, TypeError, ValueError) as e:
            left -= 1
            row = c.get(KIND, key, {})
            tries = row.get("tries", 0) + 1
            c.put(KIND, key, dict(row, project=t["project"], problem=getattr(e, "code", "invalid_response"),
                                  tries=tries, next=now() + min(3600, WAIT * 2 ** min(tries, 5))))


def _save(c, t, **fields):
    return c.put(KIND, t["id"], {**c.get(KIND, t["id"], {}), "project": t["project"], **fields})


def _one(c, t, rule, route):
    """Listen first, then speak, then move. Returns how many steps used the network."""
    used, key, tell, row = 0, t["external"].split("/", 1)[1], rule["tell"], c.get(KIND, t["id"], {})
    pending, mine = _questions(c, t)
    if tell.get("ask") and not _dropped(t) and (heard := [q for q in mine if row.get("asked", {}).get("questions", {}).get(q["id"]) == digest(q["question"])]):
        comments = signals.read_ticket(c, route, key)["comments"]
        used += 1 + len(comments) // 100  # The tracker gives a hundred at a time.
        if _listen(c, t, route, key, row, heard, comments):
            pending, mine = _questions(c, t)
        row = _save(c, t, next=now() + LISTEN)
    wanted = _wanted(c, t, rule, row, pending)
    if tell.get("ask") and wanted == "person" and (said := _text(c, t, pending, mine)):
        body, questions = said
        new = {k: v for k, v in questions.items() if row.get("asked", {}).get("questions", {}).get(k) != v}
        name = digest([t["id"], questions or [body, ticket_start.text(t), t.get("last_attempt")]])
        if new or not questions and row.get("note") != name:
            used += 1
            # Kept before it is sent. After a crash it still says from when on a comment can be the question. What is
            # sent again is what was sent first, although the title may have changed since.
            began = row.get("asking") or {}
            began = {"body": body, **began} if began.get("name") == name else dict(name=name, at=now(), body=body)
            _save(c, t, asking=began)
            c.commit()
            sent = _comment(c, route, key, name, began["body"])
            row = _save(c, t, tries=0, problem=None, asking=None, **(
                {"asked": dict(sent, name=name, questions=questions, at=began["at"])} if questions else {"note": name}))
    # Without a wish of its own the factory only takes back "needs a person", and every sign when the work is dropped.
    # It does not argue with somebody who moved the ticket: it speaks up again when something new happened.
    status = row.get("status")
    if row.get("moving") and not wanted and not status:
        if route["provider"] != "github":
            return used  # The next read of the tracker shows whether the ticket was moved.
        status = row["moving"]
    back = not wanted and status and (status == tell.get("person") or _dropped(t) and status == tell.get("working"))
    name = tell.get(wanted) if wanted else ("" if route["provider"] == "github" else row.get("before")) if back else None
    news = wanted != row.get("wanted") or row.get("moving") or status and name and name != status
    if not news or row.get("move_after", 0) > now():
        return used
    if wanted == "done" and t.get("own_issue") and route["provider"] == "github" and not t.get("external_closed"):
        used += 1
        ticket_issue.close(c, route, key)
    if name is not None and name != status and (name or status):
        used += 1
        try:
            if not _move(c, t, route, key, name, rule["hold"]):
                _save(c, t, next=now() + LISTEN)
                return used
        except (Error, KeyError, TypeError) as e:
            # A status that does not work must not delay an answer.
            tries = row.get("tries", 0) + 1
            _save(c, t, problem=getattr(e, "code", "invalid_response"), tries=tries, move_after=now() + min(3600, WAIT * 2 ** min(tries, 5)))
            return used
    if row or wanted:
        _save(c, t, wanted=wanted, tries=0, problem=None, move_after=0)
    return used


def _text(c, t, pending, mine):
    """What a person has to know, and which questions it holds."""
    if mine:
        # An agent's words call nobody by name.
        # One line for each: an option on a line of its own would look like a copy when somebody answers with it.
        rows = [" / ".join(line.strip() for line in q["question"].removeprefix(t["title"][:80] + ": ").splitlines() if line.strip())
                .replace("@", "@\u200b") for q in mine]
        lead = "Before work can start, one decision is needed:" if len(rows) == 1 else f"Before work can start, {len(rows)} decisions are needed:"
        return "\n".join([lead, "", *(f"{n}. {row}" for n, row in enumerate(rows, 1)), "",
                          "Please answer in a comment here. \"As recommended\" is enough."]), {q["id"]: digest(q["question"]) for q in mine}
    if pending:
        return ELSEWHERE, {}
    if why := _given_up(c, t):
        if "credential" not in why:
            return LOOK.format(why) if why in INSIDE else STUCK, {}
        return TITLE if signals.stands_in(t["title"]) and t["title"] != signals.NO_TITLE else SECRET, {}
    if _stopped(c, t):
        if t["cause"] == blind_checks.CAUSE and (rows := blind_checks.held(c, t)):
            return CHECK.format("`, `".join(row["check"] for row in rows)), {}
        if t["cause"] == upstream.CAUSE:
            return SEND, {}
        if t["cause"] == upstream.DECLINED:
            return DECLINED, {}
        if t["cause"] == "second_look":
            return LOOKED, {}
        if t["cause"] == "look_required":
            return UNSEEN, {}
        cut = cut_off.why(c, t)
        lead = ENDED if t["cause"] in cut_off.ENDED else CUT_OFF
        return lead.format(cut_off.MEANING[cut]) if cut else STOPPED.format(t["cause"]), {}
    return APPROVAL.format(_too_big(c, t)), {}


def _comment(c, route, key, name, body):
    if route.get("github_app"):
        args = dict(id=route["github_app"], number=int(key), key=name, body=body)
        done = c.call("github.comment", args)
        if done.get("state") != "confirmed":
            done = c.call("github.comment", dict(args, approve=done.get("plan_sha256") or done["approval"]))
        return dict(state=done["state"], mark="mw-comment-" + done["id"], comment=str(done["receipt"]["comment"]) if done.get("receipt") else None)
    sent = signals.send(c, route, "comment", name, dict(ticket=key, text=body))
    # The tracker refused it and nothing was written. It goes out again later.
    require(sent["state"] != "retry", sent.get("reason") or "comment_not_sent")
    return dict(state=sent["state"], mark="mw-" + sent["id"], comment=str(sent["receipt"]) if sent.get("receipt") else None)


def _listen(c, t, route, key, row, asked, comments):
    """An answer is what somebody on the team wrote below the question, in their own words. It is taken once."""
    place = next((n for n, note in enumerate(comments) if _asks(note, row["asked"])), None)
    # Somebody removed or changed it. The question is still in the factory and in chat.
    require(place is not None, "question_not_on_ticket")
    question = {line.strip() for line in comments[place]["text"].splitlines()}
    said = [(note["by"], words) for note in comments[place + 1:]
            if not note["outside"] and not _factorys(note["text"], row["asked"]["mark"])
            and (words := _own_words(note["text"], question))]
    kept = [(who, words) for who, words in said if _fit(words)]
    if not kept:
        if said and row.get("refused") != row["asked"]["name"]:
            _comment(c, route, key, digest([row["asked"]["name"], "refused"]), REFUSED)
            _save(c, t, refused=row["asked"]["name"])
        return False
    answer = signals.clean("\n".join(words for _, words in kept)[:4000], limit=2000)
    people = sorted({who for who, _ in kept if who})
    _save(c, t, answered=dict(name=row["asked"]["name"], by=people, at=now()))
    for q in asked:
        c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer=dict.fromkeys(q["fields"], answer),
                                       respondent_kind="human", rationale="Comment on " + t["external"] + " by " + ", ".join(people)))
    return True


def _asks(note, asked):
    """Whether this comment is the question. The tracker's number for it says so.

    When that reply was lost, it is the first one with the mark that is not older than the question. Nobody could know
    the mark before, but an old comment can be changed later.
    """
    if asked["mark"] not in note["text"]:
        return False
    if asked.get("comment"):
        return note["id"] == asked["comment"]
    return datetime.fromisoformat(note["at"]).timestamp() >= asked["at"] - CLOCKS


def _fit(words):
    try:
        signals.clean(words[:4000])
        return not delivery_checks.SECRET.search(words.encode(errors="replace"))
    except Error:
        return False


def _factorys(text, mark):
    """Another comment of the factory. With a person's token it seems to be from that person."""
    return any(m != mark for line in text.splitlines() if not line.lstrip().startswith(">") for m in MARK.findall(line))


def _own_words(text, question):
    """Without what was quoted or copied from the question."""
    return "\n".join(line for line in text.splitlines() if line.strip() and not line.lstrip().startswith(">")
                     and line.strip() not in question and not MARK.search(line)).strip()


def _move(c, t, r, key, name, hold):
    """Give the ticket a status by its name. The wish is saved first: when the answer is lost, the move is still ours.

    False when a person put it on hold or closed it a moment ago. Then it stays there.
    """
    row = c.get(KIND, t["id"], {})
    again = row.get("moving") == name
    if r["provider"] == "github":
        # Every label of ours that can still be there, also one whose reply was lost. Only these may be taken off.
        leaving = sorted({*(row.get("leaving") or ()), row.get("status"), row.get("moving")} - {name, None, ""})
        _save(c, t, moving=name, leaving=leaving)
        c.commit()
        base = f"/repos/{r['target']}/issues/{int(key)}/labels"
        if name:
            signals.http(c, r, base, dict(labels=[name]))
        for label in leaving:
            try:
                signals.http(c, r, base + "/" + signals.quote(label), method="DELETE")
            except Error as e:
                require(e.code == "http_404", e.code)  # Somebody took it off already.
        _save(c, t, status=name, moving=None, leaving=[])
        return True
    current, closed, go = _ways(c, r, key, name)
    there = current.casefold() == name.casefold()
    began = t.get("own_issue") and unmoved(c, t, [current]) and (
        row.get("status") or current.casefold() in ticket_start.link(c, t).get("seen", {}).get("free", ()))
    if closed and not there or current.casefold() in hold and not began:
        return False
    if again and not there and current != row["origin"]:
        _save(c, t, status=None, before=None, moving=None)  # Somebody else moved it in the meantime.
        return True
    origin = row["origin"] if again else current
    if not there:
        _save(c, t, moving=name, origin=origin)
        c.commit()
        try:
            go()
        except Error as e:
            if NOT_MOVED.fullmatch(e.code):
                _save(c, t, moving=None)  # So wherever it goes next, a person moved it.
            raise
    _arrived(c, t, name, None if there and not again else origin)
    return True


def _ways(c, r, key, name):
    """Where the ticket is, whether it is closed there, and how it gets to the other status."""
    if r["provider"] == "linear":
        found = signals.http(c, r, "/graphql", dict(
            query="query($id:String!){issue(id:$id){state{name type} team{states(first:100){nodes{id name}}}}}",
            variables=dict(id=key)))["data"]["issue"]
        target = [s["id"] for s in found["team"]["states"]["nodes"] if s["name"].casefold() == name.casefold()]
        require(len(target) == 1, "unknown_status", name)

        def go():
            done = signals.http(c, r, "/graphql", dict(
                query="mutation($id:String!,$state:String!){issueUpdate(id:$id,input:{stateId:$state}){success}}",
                variables=dict(id=key, state=target[0])))
            require(done["data"]["issueUpdate"]["success"] is True, "provider_error")
        return found["state"]["name"], found["state"]["type"] in ("completed", "canceled", "duplicate"), go

    def go():
        ways = signals.http(c, r, f"/rest/api/3/issue/{key}/transitions")["transitions"]
        target = [w["id"] for w in ways if w["to"]["name"].casefold() == name.casefold()]
        require(target, "unknown_status", name)
        signals.http(c, r, f"/rest/api/3/issue/{key}/transitions", dict(transition=dict(id=target[0])))
    status = signals.http(c, r, f"/rest/api/3/issue/{key}?fields=status")["fields"]["status"]
    return status["name"], status["statusCategory"]["key"] == "done", go


def summary(c, project):
    rows = [r for r in c.all(KIND) if r["project"] == project]
    return dict(waiting_for_an_answer=sum(1 for r in rows if r.get("asked", {}).get("questions")
                                          and any(c.get("question", q, {}).get("state") == "pending" for q in r["asked"]["questions"])),
                problems=[dict(ticket=r["id"], problem=r["problem"], tries=r["tries"]) for r in rows if r.get("problem")][:20])
