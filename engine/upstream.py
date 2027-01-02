"""A change belongs in the repository where its project lives.

The factory works on a copy. Where a project is connected to a repository elsewhere, landing a change only in the copy
helps nobody: it never arrives, and from then on each side has commits that the other one lacks. So a finished change
waits until it has been sent. Where the owner has said so, the factory sends it by itself. See follow.py.
"""

from core import Error, digest, require

CAUSE, SENT, DECLINED = "not_sent", "sent", "not_merged"
NEXT = ("somebody has to send it. The change is finished and checked, and the factory does not send it by itself here. Use "
        "git.publish. If that refuses it because something has changed since, use run with until verify first, which starts no "
        "agent again. start.set with upstream lets the factory do this by itself")
ITSELF = "the factory sends it by itself, and tries again after a while if that fails"
MERGE = "the change was sent to the project's repository and waits there until somebody merges it"
AGAIN = ("its pull request was closed and nothing was merged. If the change is still wanted, revise the ticket and say what has "
         "to be different")
SHUT = ("nothing may send it now, because no connection to this repository has the right to publish. Give that right back, and it can "
        "be sent. If the project lives only in the factory from now on, end the connection with git.disconnect, and it lands here")
HERE = "its connection has ended, so it lands here by itself as soon as it may go on"
BOTH = ("these changes were sent and have landed in the factory's copy as well. Merge their pull requests with a merge commit, and then "
        "fetch. After a squash or a rebase a fetch fails, and docs/factory-github.md says how to bring both together")
WORDS = {CAUSE: NEXT, SENT: MERGE, DECLINED: AGAIN}
APART = ("these changes are only in the factory's own copy. A fetch fails until they are in the project's repository as well. "
         "docs/factory-github.md says how to bring them there")


def connected(c, project):
    """The project's repositories that live elsewhere. A connection that may do nothing for now changes nothing about
    that. Only git.disconnect ends it."""
    return {r["repo"] for r in c.all("git_remote") if r["project"] == project and not r.get("ended")}


def then(c, project, repos):
    """What has to be done with a finished change that these repositories do not have yet."""
    import follow

    open_ = {r["repo"] for r in c.all("git_remote") if r["project"] == project and "publish" in r["actions"] and r.get("enabled", True)}
    return SHUT if not open_.issuperset(repos) else ITSELF if follow.setting(c, project) == "send" else NEXT


def sent(c):
    """Each commit with the repository that has it, at least on a branch of its own."""
    return {(e["sha"], c.get("git_remote", e["remote"], {}).get("repo")) for e in c.all("git_effect") if e["state"] == "confirmed"}


def missing(c, cand):
    """Where this change belongs and was not sent. Nowhere once it has begun to land here: what has begun is finished."""
    away = connected(c, cand["project"]).intersection(cand["changed"])
    if not away or c.get("pr", cand["id"]):
        return []
    there = sent(c)
    return sorted(repo for repo in away if (cand["pins"][repo], repo) not in there)


def ends(c, cand):
    """Why a run by itself ends here instead of landing in the factory's copy. None when it may land."""
    if missing(c, cand):
        return CAUSE
    return SENT if not c.get("pr", cand["id"]) and connected(c, cand["project"]).intersection(cand["changed"]) else None


def waiting(t):
    """Finished and checked. It has to be sent, or it is there and has to be merged."""
    return t["state"] == "suspended" and t["cause"] in (CAUSE, SENT)


def moves(c, t):
    """Whether this finished change goes on without the people who run the factory."""
    import follow

    return waiting(t) and (t["cause"] == SENT or follow.setting(c, t["project"]) == "send")


def fits(c, t, attempt):
    """Whether the change of this waiting ticket is still what the ticket and the project's rules ask for."""
    import knowledge
    import work

    last = c.need("attempt", t["last_attempt"])
    require(last["id"] == attempt, "stale_attempt")
    require(last["intent"] == knowledge.pins(c, t) and last["version"] == t.get("version", 0), "stale_intent")
    require(not work.blockers(c, t, False), "ineligible")
    return t


def went(c, t, cand):
    """It was sent. It is done once it is merged there."""
    import work

    if waiting(t) and t["cause"] == CAUSE and not t.get("attempt") and not missing(c, cand):
        return work.transition(c, t, "suspended", SENT)
    return t


def take(c, t):
    """Somebody wants to send it. Its change is finished and only moves to what is in the project now."""
    import knowledge
    import work

    if not waiting(t) or t.get("attempt"):
        return
    last = c.need("attempt", t["last_attempt"])
    finished = t.get("checkpoint") and last["version"] == t.get("version", 0) and last["intent"] == knowledge.pins(c, t)
    # Ready-made edits are made for the base, not for a change that is there already.
    draft = {"drafted": t["checkpoint"]} if finished else {"checkpoint": None} if t.get("edits") else {}
    work.transition(c, t, "ready", "somebody sends it", **draft)


def resume(c):
    """A connection has ended, so the project lives here alone again. What waited for it lands as any other change does."""
    import faults
    import work

    for t in c.all("ticket"):
        if waiting(t):
            with faults.apart(c, "ticket", t["id"]):
                cand = c.need("candidate", t["candidate"])
                if not connected(c, t["project"]).intersection(cand["changed"]) and not work.blockers(c, t, False):
                    take(c, t)


def wake(c, t):
    """What this ticket waits for."""
    import follow

    if waiting(t):
        cand = c.need("candidate", t["candidate"])
        if not connected(c, t["project"]).intersection(cand["changed"]):
            return HERE
        if t["cause"] == CAUSE:
            what, problem = then(c, t["project"], missing(c, cand)), c.get(follow.BOX, t["id"], {}).get("problem")
            return what + (f". The last try ended with {problem}" if problem and what == ITSELF else "")
    return WORDS[t["cause"]]


def report(c):
    """Finished changes that are not where they belong, from what the factory knows. It asks no other machine."""
    import follow
    import work

    rows, changes, there = [], [x for x in c.all("pr") if x["state"] != "landing"], sent(c)
    for p in c.all("project"):
        away = connected(c, p["id"])
        held = [t for t in c.all("ticket") if t["project"] == p["id"] and waiting(t) and t["cause"] == CAUSE
                and not t.get("external_closed")] if away else []
        for repo in sorted(away):
            waits = [t for t in held if repo in c.need("candidate", t["candidate"])["changed"]]
            mine = [x for x in changes if x["project"] == p["id"]]
            went_ = {x["id"] for x in mine if (c.get("candidate", x["id"], {}).get("pins", {}).get(repo), repo) in there}
            only = _only_here(c, p, repo, [x for x in mine if x["id"] not in went_])
            both = _only_here(c, p, repo, [x for x in mine if x["id"] in went_])
            what = then(c, p["id"], [repo])
            # A ticket that may not go on now is not sent either, for example one that somebody holds.
            boxes = {t["id"]: c.get(follow.BOX, t["id"], {}).get("problem") or next(iter(work.blockers(c, t, False)), None)
                     for t in waits} if what == ITSELF else {}
            stuck = {key: why for key, why in boxes.items() if why}
            rows += [dict(project=p["id"], repository=repo, state=state, tickets=sorted(found), next=say, **more)
                     for state, found, say, more in (("waiting", [t["id"] for t in waits], what, {"problems": stuck} if stuck else {}),
                                                     ("only_here", only, APART, {}), ("sent_and_here", both, BOTH, {})) if found]
    return rows


def _only_here(c, p, repo, landed):
    """Tickets whose change landed in the factory's copy and that the last fetch did not see in the project's repository."""
    import delivery

    landed = [(x, cand) for x in landed if repo in (cand := c.get("candidate", x["id"], {"changed": []}))["changed"]]
    if not landed:
        return set()
    seen = c.get("git_observation", digest([p["id"], repo]), {})
    if seen.get("ref") == "refs/heads/" + p["branch"]:
        try:
            here = set(delivery.git(p["mirrors"][repo], "rev-list", seen["ref"], "^" + seen["pin"]).split())
        except Error:
            return set()
        return {cand["ticket"] for _, cand in landed if cand["pins"][repo] in here}
    # Nobody has looked there yet. What landed before the two were connected may have been brought there by hand.
    since = c.db.execute("select min(at) from events where kind='git_remote' and id in (select id from records where kind='git_remote'"
                         " and json_extract(data,'$.project')=? and json_extract(data,'$.repo')=?)", (p["id"], repo)).fetchone()[0]
    return {cand["ticket"] for x, cand in landed if x["updated"] >= since}
