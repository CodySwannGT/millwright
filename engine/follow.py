"""The factory keeps up with the repository where a project lives, and brings its own finished changes there.

The owner says once for each project how far that goes. `follow` takes in what is merged there and sees when a change of
the factory was merged. `send` also puts each finished change on a branch of its own there, and opens a pull request where
the connection can do that. Who merges is up to the project's own rules. What is there counts, whoever did it.
"""
import delivery
import faults
import publication
import ticket_start
import upstream
from core import Error, digest, now, require

KIND, BOX = "follow", "outbox"
FAR = ("follow", "send")
SOON, LATER, ASK, MOVES, WALK = 60, 600, 600, 5, 50
PATIENCE = 20  # Seconds for a look at the other machine. Meanwhile others can write, but this pass waits.
# The finished change no longer counts as it is. It moves to what is there now and is checked again, without an agent
# unless somebody else has changed the same lines.
OVER = ("proof_required", "stale_intent", "stale_attempt", "rebase_required")


def setting(c, project):
    far = (c.get(ticket_start.KIND, project) or {}).get("upstream")
    return far if far in FAR else None


def most(c, project):
    """As far as the owner's connections allow. None when the project lives in the factory alone."""
    rights = {right for r in _all(c, project) for right in r["actions"]}
    return "send" if "publish" in rights else "follow" if "fetch" in rights else None


def _all(c, project):
    return [r for r in c.all("git_remote") if r["project"] == project and "fetch" in r["actions"]]


def effect(c, project, far):
    """What the owner agrees to, for the preview of start.set."""
    if not upstream.connected(c, project):
        return ""
    takes = " The factory takes in by itself what is merged in the project's repository."
    if far == "send":
        pull = any(_route(c, r) for r in remotes(c, project).values())
        return takes + (" It sends each finished change there by itself, to a branch of its own" + (", and opens a pull request" if pull else "")
                        + ". The ticket is done once somebody has merged it. Everybody who can read the repository can read that, "
                        "and the repository's own checks run for it.")
    return (takes if far else "") + " A finished change waits until somebody sends it to the project's repository."


def summary(c, project):
    """How far it goes here, or why not. None when the project lives in the factory alone."""
    if not upstream.connected(c, project):
        return None
    rule, far = c.get(ticket_start.KIND, project) or {}, setting(c, project)
    why = None if far else "start.set has upstream false" if rule.get("upstream") is False else (
        "no connection may fetch what is merged there. git.connect or the GitHub App's actions give that right") if not most(c, project) else (
        "nobody has said yes to this here yet. Send start.set again and approve its preview")
    return dict(setting=far or False, **({"why": why} if why else {}), repositories=report(c, project))


def report(c, project=None):
    """Where the factory follows a repository, and what waits there. For start.show and health."""
    rows = []
    for rule in c.all(ticket_start.KIND):
        if project not in (None, rule["project"]) or rule.get("upstream") not in FAR:
            continue
        sent = [t for t in c.all("ticket") if t["project"] == rule["project"] and t["cause"] == upstream.SENT and upstream.waiting(t)]
        for repo, r in sorted(remotes(c, rule["project"]).items()):
            row = c.get(KIND, r["id"], {})
            there = [t["id"] for t in sent if repo in c.need("candidate", t["candidate"])["changed"]]
            stuck = {key: why for key in sorted(there) if (why := c.get(BOX, key, {}).get("problem"))}
            rows.append(dict(project=rule["project"], repository=repo, connection=r["id"], looked=row.get("looked"),
                             **({"problem": row["problem"], "since": row["since"]} if row.get("problem") else {}),
                             **({"waits_for_a_merge": sorted(there)} if there else {}), **({"problems": stuck} if stuck else {})))
    return rows


def remotes(c, project):
    """One connection for each repository. One that may also publish comes first."""
    found = {}
    for r in sorted(_all(c, project), key=lambda r: ("publish" not in r["actions"], r["id"])):
        found.setdefault(r["repo"], r)
    return found


def schedule(c):
    """What fails for one project or ticket stops no other."""
    system = c.need("system", "instance")
    if not system["autonomous"] or system["paused"]:
        return
    for rule in c.all(ticket_start.KIND):
        if rule.get("upstream") in FAR:
            with faults.apart(c, "project", rule["project"]):
                step(c, rule["project"], rule["upstream"])


def step(c, project, far):
    waits = _waits(c, project)
    busy = waits or any(x["state"] == "active" and c.need("ticket", x["ticket"])["project"] == project for x in c.all("attempt"))
    for r in remotes(c, project).values():
        _look(c, r, SOON if busy else LATER)
    settle(c, project)
    for key in waits:
        with faults.apart(c, "ticket", key):
            t = c.need("ticket", key)
            if upstream.waiting(t) and not t.get("attempt"):
                (_send if t["cause"] == upstream.CAUSE else _ask)(c, t, far)


def _waits(c, project):
    rows = [t for t in c.all("ticket") if t["project"] == project and upstream.waiting(t) and not t.get("attempt")]
    return [t["id"] for t in sorted(rows, key=lambda t: (t["updated"], t["id"]))]


def _look(c, r, every):
    """Take in what was merged since the last look. A connection that fails is asked less often."""
    row = c.get(KIND, r["id"], {})
    tries = row.get("tries", 0) if row.get("revision") == r["rev"] else 0
    wait = faults.PAUSES[min(tries, len(faults.PAUSES)) - 1] if tries else every
    if row.get("revision") == r["rev"] and row["looked"] + wait > now():
        return
    problem, p = None, c.need("project", r["project"])
    c.commit()  # What this pass did before is settled, whatever comes of this.
    try:
        there = publication.head(c, r, "refs/heads/" + p["branch"], apart=True, limit=PATIENCE)
        require(there, "missing_remote")
        if there != delivery.heads(p)[r["repo"]] or not _seen(c, p, r):
            publication.fetch(c, r, c.need("project", p["id"]), apart=True)
    except Error as e:
        if not faults.alone(c, e):
            raise
        c.db.rollback()
        c.lock()
        problem = "apart" if e.code == "git_remote_error" and "merge-base" in str(e) else e.code
    c.put(KIND, r["id"], dict(project=p["id"], repo=r["repo"], revision=r["rev"], looked=now(), problem=problem,
                              tries=tries + 1 if problem else 0, since=row.get("since") if row.get("problem") == problem else now()))
    c.commit()


def _seen(c, p, r):
    seen = c.get("git_observation", digest([p["id"], r["repo"]]), {})
    return (seen.get("remote"), seen.get("remote_revision"), seen.get("project_revision")) == (r["id"], r["rev"], p["rev"])


def _box(c, t):
    row = c.get(BOX, t["id"], {})
    if row.get("candidate") == t["candidate"]:
        return row
    return dict(project=t["project"], candidate=t["candidate"], seen={}, here={}, pulls={}, tries=0, moves=row.get("moves", 0))


def settle(c, project):
    """A change that is in the project's repository is done, whoever merged it and however."""
    p, tips = c.need("project", project), None
    for key in _waits(c, project):
        with faults.apart(c, "ticket", key):
            t = c.need("ticket", key)
            cand, row = c.need("candidate", t["candidate"]), _box(c, t)
            tips = tips or delivery.heads(p)
            left = [repo for repo in cand["changed"] if repo not in row["here"] and row["seen"].get(repo) != tips[repo]]
            if not left or not set(cand["changed"]) <= upstream.connected(c, project):
                continue
            found = {repo: at for repo in left if (at := _arrived(p["mirrors"][repo], cand, repo, row["seen"].get(repo), tips[repo]))}
            # Something was merged, and this change cannot be recognized in it. So ask the code host at once.
            row = c.put(BOX, key, dict(row, here={**row["here"], **found}, seen={**row["seen"], **{repo: tips[repo] for repo in left}},
                                       **({"again": 0} if t["cause"] == upstream.SENT else {})))
            _finish(c, t, cand, row)


def _finish(c, t, cand, row):
    import work

    if set(cand["changed"]) <= set(row["here"]):
        work.transition(c, t, "completed", "merged", merged=dict(candidate=cand["id"], commits=row["here"]))
        return True
    return False


def _arrived(mirror, cand, repo, since, tip):
    """The commit that brought the change, or None. After a squash or a rebase it is another one than the factory sent."""
    pin = cand["pins"][repo]
    if delivery.within(mirror, pin, tip):
        return pin
    if delivery.joined(mirror, tip, pin) == "in":
        return tip
    # Somebody may have changed the same lines again since. So look at each step in between that touched these files.
    steps = delivery.git(mirror, "rev-list", "--first-parent", f"--max-count={WALK}", (since or cand["bases"][repo]) + ".." + tip, "--",
                         *(":(literal)" + name for name in cand["changed"][repo])).split()
    return next((at for at in steps if at != tip and delivery.joined(mirror, at, pin) == "in"), None)


def _route(c, r):
    """The way to open a pull request for this connection, if there is one."""
    fits = [x for x in c.all("route") if x["project"] == r["project"] and x["enabled"] and x["provider"] == "github" and "pr" in x["actions"]
            and x.get("github_app") == r.get("github_app") and r["url"].removesuffix(".git").endswith("/" + x["target"])]
    return min((x["id"] for x in fits), default=None)


def _later(c, t, row, problem):
    tries = row.get("tries", 0) + 1
    return c.put(BOX, t["id"], dict(row, problem=problem, tries=tries, again=now() + faults.PAUSES[min(tries, len(faults.PAUSES)) - 1]))


def _send(c, t, far):
    """Put the finished change on its own branch there. Nothing is pushed twice, and nobody else's work is replaced."""
    import work

    row = _box(c, t)
    if far != "send" or row.get("again", 0) > now() or work.blockers(c, t, False):
        return  # What blocks it is no fault. It goes out as soon as that is over.
    cand, ways, sent = c.need("candidate", t["candidate"]), remotes(c, t["project"]), {}
    c.commit()
    try:
        require(set(cand["changed"]) <= set(ways), "no_connection")
        for repo in upstream.missing(c, cand):
            sent[repo] = _publish(c, t, cand, ways[repo])
    except Error as e:
        if not faults.alone(c, e):
            raise
        c.db.rollback()
        c.lock()
        now_ = c.need("ticket", t["id"])
        if now_["rev"] != t["rev"]:
            return  # Somebody changed it meanwhile. The next pass looks at it again.
        if e.code not in OVER or row["moves"] >= MOVES:
            return _later(c, t, _known(row, sent), "keeps_changing" if e.code in OVER else e.code)
        c.put(BOX, t["id"], dict(row, moves=row["moves"] + 1, problem=e.code))
        upstream.take(c, now_)
        return
    _opened(c, t, dict(row, moves=0), sent, 0)


def _known(row, sent):
    """Remember which pull request it is. Once a reviewer has added something, its commit no longer tells."""
    return dict(row, pulls={**row["pulls"], **{repo: x["number"] for repo, x in sent.items() if "number" in x}})


def _opened(c, t, row, sent, wait):
    """One that could not be opened yet is tried again. The change itself is there."""
    row = _known(row, sent)
    if why := next((x.get("reason", "unknown") for x in sent.values() if x and "number" not in x), None):
        return _later(c, t, row, why)
    return c.put(BOX, t["id"], dict(row, tries=0, problem=None, again=now() + wait))


def _publish(c, t, cand, r):
    require("publish" in r["actions"], "may_not_publish")
    ref, pin = "refs/heads/agent/" + t["id"], cand["pins"][r["repo"]]
    there = publication.head(c, r, ref, apart=True, limit=PATIENCE)
    old = c.get("git_effect", publication.mark(c, r, ref, pin))
    require(there in ("", pin) or publication.own(c, r, ref, there), "branch_taken")
    p = c.need("project", t["project"])
    require(delivery.joined(p["mirrors"][r["repo"]], delivery.heads(p)[r["repo"]], pin) != "conflict", "rebase_required")
    route = _route(c, r)
    done = c.call("git.publish", dict(id=r["id"], expected=r["rev"], candidate=cand["id"], previous=old["prior"] if old else there,
                                      **({"route": route} if route else {})))
    c.commit()
    return done["pull_request"] if route else {}


def _ask(c, t, far):
    """What became of the pull request. Without one, only the branch can tell."""
    row = _box(c, t)
    if row.get("again", 0) > now():
        return
    cand, ways = c.need("candidate", t["candidate"]), remotes(c, t["project"])
    here, closed, sent = dict(row["here"]), False, {}
    p = c.need("project", t["project"])
    c.commit()
    try:
        for repo in sorted(set(cand["changed"]) - set(here)):
            if not (r := ways.get(repo)) or not (route := _route(c, r)):
                continue
            pulls = publication.pulls(c, c.need("route", route), t["id"])
            # The ticket may have had others before. This is the one with this change, whatever reviewers added to it.
            mine = [x for x in pulls if x["number"] == row["pulls"].get(repo) or x["sha"] == cand["pins"][repo]]
            sent.update({repo: dict(number=x["number"]) for x in mine})
            if merged := next((x["commit"] for x in mine if x["merged"]), None):
                if delivery.within(p["mirrors"][repo], merged, "refs/heads/" + p["branch"]):
                    here[repo] = merged  # Otherwise the next look takes it in first.
            elif not any(x["open"] for x in pulls):
                if mine:
                    closed = True
                elif far == "send":
                    sent[repo] = _publish(c, t, cand, r)  # The answer got lost, or nobody could open one then.
    except Error as e:
        if not faults.alone(c, e):
            raise
        c.db.rollback()
        c.lock()
        return _later(c, t, row, e.code)
    row = _opened(c, t, dict(row, here=here), sent, ASK)
    t = c.need("ticket", t["id"])
    if not _finish(c, t, cand, row) and closed:
        import work
        work.transition(c, t, "suspended", upstream.DECLINED)
