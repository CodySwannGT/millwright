"""Say on the ticket itself what a person has to know: a question, that work began, that it is done.

The owner turns this on. A comment is sent once and never repeated when its fate is unknown. A status is only a sign
for people. When the factory moves a ticket, that is nobody's yes.
"""
import re

import signals
import ticket_start
from core import Error, digest, now, require

KIND = "ticket_voice"
STATES = ("working", "person", "done")
MARK = re.compile(r"mw-(?:comment-)?[0-9a-f]{64}")
EACH, WAIT, LISTEN = 5, 300, 120
WORKING = ("planning", "implementing", "verifying", "integrating", "integrated", "observing")
STUCK = ("An agent could not work out what to change here, or how to tell that it worked. Please describe the result you "
         "want and where it should show, in the text of this ticket.")
SECRET = ("This ticket seems to hold a password or a key, so no agent reads it. Please take it out of the text and the "
          "comments, and replace that password or key wherever it is used.")


def validate(c, project, rule, value):
    require(isinstance(value, dict) and set(value) <= {"ask", *STATES} and value and type(value.get("ask", False)) is bool
            and all(isinstance(value[k], str) and 0 < len(value[k].strip()) <= 100 for k in STATES if k in value),
            "invalid_tell", "tell takes ask (true or false) and the names for working, person and done.")
    value = {k: v if k == "ask" else v.strip() for k, v in value.items()}
    names = [value[k].casefold() for k in STATES if k in value]
    require(len(set(names)) == len(names) and not set(names) & {*rule["ready"], *rule["hold"]}, "status_conflict")
    require(any(r["project"] == project and {"sync", "issue"} <= set(r["actions"]) and r["enabled"] for r in c.all("route")),
            "tracker_read_only", "This project's tracker connection may only read. Allow it to write issues first.")
    return value


def warnings(c, project, tell):
    """Connections that may sign in as a person. Only a GitHub App is sure to have an account of its own."""
    routes = sorted(r["id"] for r in c.all("route") if r["project"] == project and r["enabled"] and not r.get("github_app")
                    and {"sync", "issue"} <= set(r["actions"])) if tell and tell.get("ask") else []
    return [dict(code="account_may_be_a_person", routes=routes, meaning=(
        "This connection signs in with a token. If the token belongs to a person, the factory's own comments are told "
        "apart only by their mark, and whatever else posts with that token can answer as that person. Use a GitHub App "
        "or an account that only the factory uses."))] if routes else []


def placed(c, t, route, marks):
    """Whether the ticket is where the factory put it. A label stands beside the others, so it hides nothing.

    Once somebody moves it elsewhere, where it is and where it goes next is their word.
    """
    row = c.get(KIND, t["id"], {})
    if route["provider"] == "github" or not row.get("status"):
        return False
    if row["status"].casefold() in marks:
        return True
    c.put(KIND, t["id"], dict(row, status=None, before=None))
    return False


def _questions(c, t):
    return sorted((q for q in c.all("question") if q["state"] == "pending" and t["id"] in q["tickets"]), key=lambda q: q["id"])


def _given_up(c, t):
    """Why no agent will try this ticket again as it is. A fault that can still pass is no reason to bother anybody."""
    import ticket_prepare

    row = c.get(ticket_prepare.KIND, t["id"], {})
    final = row.get("state") == "failed" and (row.get("key") or row["runs"] >= ticket_prepare.RUNS)
    return row["why"] if final and row["text"] == ticket_start.text(t) and not t.get("attempt") else None


def _wanted(c, t, open_questions):
    if t["state"] == "completed":
        return "done"
    if open_questions or _given_up(c, t):
        return "person"
    return "working" if t.get("attempt") or t["state"] in WORKING else None


def schedule(c):
    """A few steps for each pass. One ticket that fails never holds up another."""
    system = c.need("system", "instance")
    if not system["autonomous"] or system["paused"]:
        return
    left = EACH
    for rule in c.all(ticket_start.KIND):
        tell = rule.get("tell")
        if not tell or rule["tickets"] == "ask":
            continue
        for t in c.all("ticket"):
            if t["project"] != rule["project"] or not t.get("external") or left <= 0:
                continue
            row = c.get(KIND, t["id"], {})
            if row.get("next", 0) > now():
                continue
            route = c.get("route", ticket_start.link(c, t).get("route") or "", {})
            if not route.get("enabled") or not {"sync", "issue"} <= set(route.get("actions", ())):
                continue
            try:
                left -= _one(c, t, tell, route, row)
            except (Error, KeyError, TypeError, ValueError) as e:
                left -= 1
                row = c.get(KIND, t["id"], {})
                tries = row.get("tries", 0) + 1
                c.put(KIND, t["id"], dict(row, project=t["project"], problem=getattr(e, "code", "invalid_response"),
                                          tries=tries, next=now() + min(3600, WAIT * 2 ** min(tries, 5))))


def _one(c, t, tell, route, row):
    """Listen first, then speak, then move. Returns how many steps used the network."""
    used, key = 0, t["external"].split("/", 1)[1]
    asked = _questions(c, t)
    if tell.get("ask") and row.get("asked") and {q["id"] for q in asked} & set(row["asked"]["questions"]):
        used += 1
        if _listen(c, t, route, key, row, asked):
            asked = _questions(c, t)
        row = c.put(KIND, t["id"], dict(c.need(KIND, t["id"]), next=now() + LISTEN))
    wanted = _wanted(c, t, asked)
    if tell.get("ask") and (body := _text(c, t, asked)):
        name = digest([t["id"], [q["id"] for q in asked], ticket_start.text(t)])
        if row.get("asked", {}).get("name") != name:
            used += 1
            state, mark = _comment(c, route, key, name, body)
            row = c.put(KIND, t["id"], dict(row, project=t["project"], tries=0, problem=None,
                                            asked=dict(name=name, questions=[q["id"] for q in asked], state=state, mark=mark, at=now())))
    # Without a wish of its own the factory only takes back "needs a person". It does not argue with somebody who
    # moved the ticket: it speaks up again when something new happened.
    said = row.get("status")
    if wanted == row.get("wanted") and not said:
        return used
    if wanted != row.get("wanted"):
        row = c.put(KIND, t["id"], dict(row, project=t["project"], wanted=wanted))
    name = tell.get(wanted) if wanted else row.get("before") if said and said == tell.get("person") else None
    if route["provider"] == "github" and not wanted:
        name = ""
        if said != tell.get("person"):
            return used
    if name is not None and name != said and (name or said):
        used += 1
        before = _move(c, route, key, name, said)
        row = c.put(KIND, t["id"], dict(row, project=t["project"], status=name, tries=0, problem=None,
                                        before=row.get("before") if said else before))
    return used


def _text(c, t, asked):
    if asked:
        rows = [q["question"].removeprefix(t["title"][:80] + ": ") for q in asked]
        lead = "Before work can start, one decision is needed:" if len(rows) == 1 else f"Before work can start, {len(rows)} decisions are needed:"
        return "\n".join([lead, "", *(f"{n}. {row}" for n, row in enumerate(rows, 1)), "",
                          "Please answer in a comment here. \"As recommended\" is enough."])
    why = _given_up(c, t)
    return why and (SECRET if "credential" in why else STUCK)


def _comment(c, route, key, name, body):
    if route.get("github_app"):
        args = dict(id=route["github_app"], number=int(key), key=name, body=body)
        done = c.call("github.comment", args)
        if done.get("state") != "confirmed":
            done = c.call("github.comment", dict(args, approve=done.get("plan_sha256") or done["approval"]))
        return done["state"], "mw-comment-" + done["id"]
    sent = signals.send(c, route, "comment", name, dict(ticket=key, text=body))
    return sent["state"], "mw-" + sent["id"]


def _listen(c, t, route, key, row, asked):
    """An answer is what somebody on the team wrote below the question, in their own words. It is taken once.

    Nobody could know the mark before the question was there, so the first comment with it is the question. Later ones
    are copies.
    """
    comments = signals.read_ticket(c, route, key)["comments"]
    place = next((n for n, note in enumerate(comments) if row["asked"]["mark"] in note["text"]), None)
    # Somebody removed or changed it. The question is still in the factory and in chat.
    require(place is not None, "question_not_on_ticket")
    question = {line.strip() for line in comments[place]["text"].splitlines()}
    said = [(note["by"], words) for note in comments[place + 1:]
            if not note["outside"] and (words := _own_words(note["text"], question))]
    if not said:
        return False
    answer = signals.clean("\n".join(words for _, words in said), limit=2000)
    c.put(KIND, t["id"], dict(row, answered=dict(name=row["asked"]["name"], by=sorted({who for who, _ in said if who}), at=now())))
    for q in asked:
        if q["id"] in row["asked"]["questions"]:
            c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer=dict.fromkeys(q["fields"], answer),
                                           respondent_kind="human"))
    return True


def _own_words(text, question):
    """Without what was quoted or copied from the question."""
    return "\n".join(line for line in text.splitlines() if line.strip() and not line.lstrip().startswith(">")
                     and line.strip() not in question and not MARK.search(line)).strip()


def _move(c, r, key, name, said):
    """Give the ticket a status by its name. Returns the one it had. Doing it twice changes nothing."""
    if r["provider"] == "github":
        base = f"/repos/{r['target']}/issues/{int(key)}/labels"
        if name:
            signals.http(c, r, base, dict(labels=[name]))
        if said:
            try:
                signals.http(c, r, base + "/" + signals.quote(said), method="DELETE")
            except Error as e:
                require(e.code == "http_404", e.code)  # Somebody took it off already.
        return None
    if r["provider"] == "linear":
        found = signals.http(c, r, "/graphql", dict(
            query="query($id:String!){issue(id:$id){state{name} team{states(first:100){nodes{id name}}}}}",
            variables=dict(id=key)))["data"]["issue"]
        target = [s["id"] for s in found["team"]["states"]["nodes"] if s["name"].casefold() == name.casefold()]
        require(len(target) == 1, "unknown_status", name)
        done = signals.http(c, r, "/graphql", dict(
            query="mutation($id:String!,$state:String!){issueUpdate(id:$id,input:{stateId:$state}){success}}",
            variables=dict(id=key, state=target[0])))
        require(done["data"]["issueUpdate"]["success"] is True, "provider_error")
        return found["state"]["name"]
    before = signals.http(c, r, f"/rest/api/3/issue/{key}?fields=status")["fields"]["status"]["name"]
    if before.casefold() != name.casefold():
        ways = signals.http(c, r, f"/rest/api/3/issue/{key}/transitions")["transitions"]
        target = [w["id"] for w in ways if w["to"]["name"].casefold() == name.casefold()]
        require(target, "unknown_status", name)
        signals.http(c, r, f"/rest/api/3/issue/{key}/transitions", dict(transition=dict(id=target[0])))
    return before


def summary(c, project):
    rows = [r for r in c.all(KIND) if r["project"] == project]
    return dict(waiting_for_an_answer=sum(1 for r in rows if r.get("asked", {}).get("questions")
                                          and any(c.get("question", q, {}).get("state") == "pending" for q in r["asked"]["questions"])),
                problems=[dict(ticket=r["id"], problem=r["problem"], tries=r["tries"]) for r in rows if r.get("problem")][:20])
