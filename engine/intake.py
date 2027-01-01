"""Find out whether an agent new to a project could run it, and write down what it was missing.

Each round belongs to a session that has never seen the project. It tries work the team
already finished, from the code as it stood before. Another session grades the attempts.
Only then does the first session see everything and repair what let it down. Claims of
readiness are recorded and never counted. Nothing here grants permission or edits a repository.
"""
from contextlib import contextmanager
import csv
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

from core import Error, canonical, digest, now, require, safe, uid
import delivery_checks
import guardrail_answers as evidence
import intake_past as past
import intake_words as words
from operations import INTAKE as OPS

NEEDED = 2          # clean rounds in a row
PER_ROUND = 2       # finished tasks each new session tries
AGE = 180 * 86400   # after this, ask a fresh session again
SOURCES = 40        # per page
LEVELS = ("high", "medium", "low")
RESULTS = ("done", "failed", "blocked")
OPEN = ("trying", "tried", "graded")
KINDS = ("fact", "access", "tool")  # What a question asks a person for
FINISHED = ("completed", "observing")
FILE, PATCH, SHEET, REPORT = 64 << 10, 96 << 10, 1 << 20, 8 << 20
SOURCE, BATCH = 512 << 20, 16 << 20
COLUMNS = ("Id", "Version", "How much it matters", "Question", "What goes wrong if nobody answers",
           "Our best guess (may be wrong)", "Where we looked", "What someone said before, and why we ask again",
           "Your answer (or: nobody knows)", "Answered by")
UNKNOWN = re.compile(r"(?:nobody|no one|no-one)(?: here)? knows"
                     r"(?:[ ,]+(?:sorry|yet|unfortunately|any ?more|here|for (?:sure|certain)))*[.! ]*", re.I)
# One person not knowing is not the same as nobody knowing, and naming who to ask is not an answer. A word list
# misses some, so intake.answer also hands back what it recorded for important questions to be read.
_WHO = r"(?:(?:the|our) )?[\w'\u2019]+(?: [\w'\u2019]+)?"
_NO_ANSWER = re.compile(
    r"(?!.*\bbut\b)(?:(?:i|we)(?:[\'\u2019](?:m|re|ve)| am| are| have)?(?: got)? )?"
    r"(?:(?:really )?(?:do not|don.?t) (?:really )?know(?! of\b)|not sure|unsure|no idea|no clue|idk|dunno)\b"
    r"[^.,;]{0,40}(?:, (?:ask|try|check with) [\w ]{1,30})?[.!? ]*"
    r"|(?:unknown|tbd|tbc|to ?do|n/?a|[?.\-\u2013\u2014]+"
    r"|(?:(?:i|we)(?:[\'\u2019]| wi)ll |will |let me )?check(?:ing)?)"
    r"(?:[ ,]+sorry)?[.!? ]*"
    r"|(?:nobody|no one|no-one) "
    r"(?:.{1,60} knows|knows (?:but|except|besides|outside|other than|apart from) .{1,60})[.! ]*"
    r"|(?:please )?(?:ask|check with|talk to|speak to) " + _WHO + r"[.! ]*"
    r"|(?:only .{1,40} knows?|" + _WHO + r" (?:knows|(?:would|might|may) know))[.! ]*", re.I)
_HIDDEN = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff"
                     "\U000e0000-\U000e007f]")
# Common shapes only. A person still has to keep credentials out of what they write.
_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY|\bxox[abeoprs]-[A-Za-z0-9-]{10,}|\bgithub_pat_\w{20,}"
                  r"|\bgh[opsur]_\w{30,}|\bglpat-[\w-]{16,}|\bAIza[\w-]{30,}|\b[rs]k_live_\w{10,}"
                  r"|\b(?:outside|inspect):[0-9a-f]{64}")
# Ordinary code and its fixtures hold these too, so a patch may. What someone writes down may not.
_CREDENTIAL = re.compile(
    r"(?i)(?<![a-z0-9])((?:pass(?:word|wd|phrase|code)|pwd|token|secret|(?:api|access|secret|private|signing)[ _-]?key)"
    r"(?: for [\w ]{1,30})?)[\"'`*]*\s*(?:is|=|:|\|)\s*[\"'`]?"
    # Naming a place, a format or a piece of code is the point. Only the value itself is refused.
    r"(?!1password|(?:arn|op|ssm|vault|https?):|[<${/]|at-|hmac|jwt|[bs]crypt|argon|[\w.-]{0,80}[\[(]|\d+-[a-z]+\b(?!-)"
    r"|(?:[\w.-]{1,80}/){1,9}[\w-]{1,80}\.\w|(?:base|sha-?|md|utf-?|oauth|ed|x|rsa?-?|hs|es|aes-?)\d)"
    r"(?=[^\s\"'`]{0,200}\d)(?=[^\s\"'`]{0,200}[a-z])[^\s\"'`]{6,}"
    r"|(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,20}://[^\s/:@]{0,200}:"
    r"(?![<${*]|(?:pass(?:word)?|pwd|secret|example|changeme|x+|\.+)@)[^\s/@]{1,200}@"
    r"|\bbearer\s{1,9}(?=[\w.~+/-]{0,200}\d)[\w.~+/-]{16,}|\b[rs]k_test_\w{10,}"
    r"|\beyJ[\w-]{8,400}\.eyJ[\w-]{8,}")


def _plain(value, limit, code="invalid_intake"):
    """Text of a reasonable size with no key-shaped value. A patch can hold any character that Git can."""
    require(isinstance(value, str) and value.strip() and "\0" not in value, code, "Text is required.")
    raw = value.encode(errors="replace")
    require(len(raw) <= limit, code, f"Keep this under {limit} bytes.")
    require(not delivery_checks.SECRET.search(raw) and not _KEY.search(value), "credential_text", words.CREDENTIAL)
    return value


def _prose(value, limit, code="invalid_intake"):
    require(not _HIDDEN.search(_plain(value, limit, code)), code, "Remove control or hidden characters.")
    if found := _CREDENTIAL.search(value):
        raise Error("credential_text", words.CREDENTIAL + (f" Look after '{found[1]}'." if found[1] else ""))
    return value


def _load(value, limit, code):
    """Read a file somebody else wrote. Never follow a link to something they could not read themselves."""
    require(isinstance(value, str) and Path(value).is_absolute(), "absolute_file_required")
    try:
        with os.fdopen(os.open(value, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            meta = os.fstat(stream.fileno())
            require(stat.S_ISREG(meta.st_mode) and meta.st_size <= limit, code)
            return stream.read(limit)
    except OSError:
        raise Error(code, "Cannot read " + value) from None


def _items(value, limit, required, optional=(), code="invalid_intake"):
    require(isinstance(value, list) and len(value) <= limit, code, f"Send a list of at most {limit}.")
    for row in value:
        require(isinstance(row, dict) and set(required) <= set(row) <= {*required, *optional}, code,
                "Each row needs " + ", ".join(required)
                + ("" if not optional else " and may have " + ", ".join(optional)) + ".")
    return value


def _git(*args, **kw):
    from delivery import git

    return git(*args, **kw)


def _key(project, name):
    return digest([project, name])


def rounds(c, project):
    return sorted((r for r in c.all("intake_round") if r["project"] == project), key=lambda r: r["number"])


def questions(c, project):
    rows = [q for q in c.all("intake_question") if q["project"] == project]
    return sorted(rows, key=lambda q: (LEVELS.index(q["importance"]), q["asked"], q["key"]))


def told(q):
    """What a person said, still in use while somebody asks again. "Nobody knows" says nothing to use."""
    text = q.get("answer")
    return text if text and q["state"] != "withdrawn" and not UNKNOWN.fullmatch(text) else None


def _record(c, project):
    return c.get("intake", project) or dict(project=project, tasks=[], outsiders=[], files={}, rev=0)


def _live(rows):
    return next((r for r in rows if r["state"] in OPEN), None)


def _unseen(record, rows):
    # A session that stopped before reporting learned nothing anyone kept. Its tasks are still untried.
    seen = {task for r in rows if r.get("attempts") or r["state"] in OPEN for task in r["tasks"]}
    return [t for t in record["tasks"] if t["id"] not in seen]


# What is written so far

def _oid(data, like):
    return hashlib.new("sha1" if len(like) == 40 else "sha256", b"blob %d\0" % len(data) + data).hexdigest()


def _heads(p, names, pins):
    """The blob each named file has at those commits, or None. A repository that cannot be read is left out."""
    import delivery_inputs

    found = {}
    for repo in sorted({name.partition("/")[0] for name in names} & pins.keys()):
        paths = [name.partition("/")[2] for name in names if name.startswith(repo + "/")]
        try:
            rows = delivery_inputs.identities(p["mirrors"][repo], pins[repo], paths, _git)
        except evidence.UNREADABLE:
            continue
        found.update({repo + "/" + path: row.split()[2].decode() if row else None for path, row in rows.items()})
    return found


def _placed(c, p, record, pins):
    """Compare each draft with the repository. Once a page has landed, what people do with it wins.

    Never guess whether a changed file is our page after a review. Somebody who can read both says so.
    """
    result, ours = {}, {}
    heads = _heads(p, record["files"], pins)
    for name, row in record["files"].items():
        if name not in heads:
            result[name] = "unavailable"
            continue
        ours[name] = _written_oids(c, row, pins[name.partition("/")[0]])
        result[name] = "landed" if heads[name] == ours[name][0] else None
    past = {}
    for name, oid in _past(p, record, [name for name, state in result.items() if not state], pins):
        past.setdefault(name, set()).add(oid)
    for name in [name for name, state in result.items() if not state]:
        row, (draft, earlier), seen = record["files"][name], ours[name], past.get(name, set())
        if "settled" in row or draft == row["base"] or draft in seen:
            result[name] = "edited" if heads[name] else "removed"
        else:
            # An older version may land first. Going back from it is somebody's decision, like any other text.
            order = {oid: place for place, oid in enumerate([row["base"], *earlier])}
            reached = [order.get(oid, len(order) + 20) for oid in {row["base"], heads[name], *seen}]
            result[name] = "draft" if max(reached) == order.get(heads[name]) else "conflict"
    return result


def _written_oids(c, row, like):
    """The page as intake last wrote it, and the versions intake wrote before that. An older one may land first."""
    return (_oid(c.read(row["text"]), like) if row["text"] else None,
            [_oid(c.read(text), like) for text in row["earlier"]])


def _past(p, record, names, pins):
    """Versions these files have had since each page was written, up to those commits. None means deleted."""
    found, groups = set(), {}
    for name in names:
        groups.setdefault((name.partition("/")[0], record["files"][name]["since"]), []).append(name)
    for (repo, since), group in groups.items():
        if repo not in pins:
            continue
        try:
            rows = _git(p["mirrors"][repo], "log", "-m", "--raw", "-z", "--no-abbrev", "--no-renames", "--format=",
                        since + ".." + pins[repo], "--", *(":(literal)" + name.partition("/")[2] for name in group),
                        binary=True).split(b"\0")
        except evidence.UNREADABLE:
            continue
        for meta, path in zip(rows, rows[1:]):
            if meta.lstrip().startswith(b":"):
                oid = meta.split()[3].decode()
                found.add((repo + "/" + os.fsdecode(path), oid if oid.strip("0") else None))
    return found


def _had(p, repo, revision, path, oid):
    """Whether a file already had this content at some point up to that commit. Unreadable history counts as yes."""
    try:
        return bool(_git(p["mirrors"][repo], "log", "-1", "-m", "--format=%H", "--find-object=" + oid, revision, "--",
                         ":(literal)" + path))
    except evidence.UNREADABLE:
        return True


def _ancestor(p, repo, older, newer):
    try:
        _git(p["mirrors"][repo], "merge-base", "--is-ancestor", older, newer)
        return True
    except evidence.UNREADABLE:
        return False


def _until(p, repo, revision, at):
    """The commit a repository was at by that time, or None."""
    return _git(p["mirrors"][repo], "rev-list", "-1", "--min-age=" + str(at), revision) or None


def _touched(p, name, pins):
    """When people last changed a page: the commit and its time."""
    repo, _, path = name.partition("/")
    found = _git(p["mirrors"][repo], "log", "-1", "--format=%H %ct", pins[repo], "--", ":(literal)" + path).split()
    return found[0], int(found[1])


def _kept_up(c, p, name, item, pins):
    """Whether people last changed an edited page after what it cites had already changed."""
    try:
        commit, at = _touched(p, name, pins)
        if item["kind"] == "answer":
            return c.need("intake_question", _key(p["id"], item["id"])).get("answered", at + 1) <= at
        repo = item["repo"]
        then = commit if name.startswith(repo + "/") else _until(p, repo, pins[repo], at)
        found, unreadable = evidence._lines(p, {repo: then} if then else {}, {(repo, item["path"])})
    except evidence.UNREADABLE:
        return False
    return not unreadable and _lacks(found.get((repo, item["path"]), []), item)


def _lacks(rows, item):
    return len(evidence._places(rows).get(item["mark"], [])) < item["copies"]


SOURCE_KINDS = dict(source={"kind", "repo", "path", "line"}, commit={"kind", "repo", "revision"},
                    answer={"kind", "id"}, link={"kind", "ref"}, said={"kind", "ref"})
SOURCE_FIELDS = tuple(sorted(set().union(*SOURCE_KINDS.values()) - {"kind"}))


def _sources(c, p, pins, items):
    require(items, "source_required", "Cite where this comes from: a line, a commit, a link, a ticket or a review, or a person's answer.")
    result, lines = [], []
    for item in items:
        require(isinstance(item, dict), "invalid_source")
        kind = item.get("kind")
        require(isinstance(kind, str) and set(item) == SOURCE_KINDS.get(kind), "invalid_source")
        if kind == "source":
            lines.append(dict(item, revision=pins.get(item["repo"]) if isinstance(item["repo"], str) else None))
            continue
        if kind == "commit":
            require(isinstance(item["repo"], str) and item["repo"] in pins, "invalid_source")
            result.append(dict(item, revision=_commit(p, item["repo"], item["revision"])))
        elif kind == "answer":
            q = c.get("intake_question", _key(p["id"], item["id"]))
            require(q and told(q), "no_such_answer", str(item["id"]))
            result.append(dict(item, mark=digest(told(q))))
        elif kind == "said":  # A ticket, a review or a message. It may have no address that others can open.
            result.append(dict(item, ref=" ".join(_prose(item["ref"], 300, "invalid_source").split())))
        else:
            require(isinstance(item["ref"], str) and re.fullmatch(r"https://[^\s@?#]{3,300}", item["ref"]),
                    "invalid_source", "A link starts with https:// and has no query. Without one, use said and name the place.")
            result.append(dict(item, ref=_prose(item["ref"], 400, "invalid_source")))
    require(len(set(map(canonical, items))) == len(items), "duplicate_source")
    for start in range(0, len(lines), 8):
        result += evidence._evidence(c, p, pins, lines[start:start + 8])
    return result


def _lost(c, p, record, pins, places):
    """Name what each page relied on that has since changed or can no longer be read."""
    files = record["files"]
    active = {name: row for name, row in files.items() if row["text"] and places[name] != "removed"}
    cited = {(s["repo"], s["path"]) for row in active.values() for s in row["sources"] if s["kind"] == "source"}
    found, unreadable = evidence._lines(p, pins, cited)
    lines = {name: evidence._places(rows) for name, rows in found.items()}, unreadable
    result = {}
    for name, row in active.items():
        gone = []
        if places[name] == "unavailable":
            gone.append(dict(kind="repository", repo=name.partition("/")[0], status="unavailable"))
        for item in row["sources"]:
            if item["kind"] == "source":
                now_ = evidence._observe(item, pins, lines, (), {}, (), {})
                if now_["status"] == "holds":
                    continue
                cites = item["repo"] + "/" + item["path"]
                if now_["status"] == "gone" and cites in files:
                    draft, earlier = _written_oids(c, files[cites], pins[item["repo"]])
                    head = _heads(p, [cites], pins).get(cites)
                    # Intake changed that line itself, so landing the page is not news. Going back to a version
                    # from before the line was cited is.
                    if head in {draft, *earlier} and not (
                            head and _had(p, item["repo"], item["revision"], item["path"], head)):
                        continue
                change = {k: now_[k] for k in ("kind", "repo", "path", "line", "status")}
            elif item["kind"] == "answer":
                if digest(told(c.need("intake_question", _key(p["id"], item["id"])))) == item["mark"]:
                    continue
                change = dict(kind="answer", id=item["id"], status="changed")
            else:
                continue
            if places[name] != "edited" or change["status"] == "unavailable" or not _kept_up(c, p, name, item, pins):
                gone.append(change)
        if gone:
            result[name] = gone
    return result


# Where intake stands

def _streak(rows, joined=()):
    """Clean rounds in a row, as far back as each of them had every repository that the project has now."""
    count = 0
    for row in reversed(rows):
        if row.get("grade", {}).get("clean"):
            if set(joined) - row["pins"].keys():
                break
            count += 1
        # Work nobody graded could hide a wrong guess. Only a round still under way gets to wait.
        elif row.get("grade") or row.get("attempts") and row["state"] not in OPEN:
            break
    return count


def _verdict(rows, asked, joined=()):
    """Evidence only. What a session says about its own readiness never enters here."""
    streak = _streak(rows, joined)
    blocking = [q["key"] for q in asked if q["state"] == "open" and q["importance"] == "high"]
    last = next((r for r in reversed(rows) if r.get("grade")), None)
    # An important answer nobody has written down yet has not been tested by anyone.
    unheard = [q["key"] for q in asked if told(q) and q["weight"] == "high"
               and last and last["heard"].get(q["key"]) != digest(told(q))]
    return streak, blocking, unheard, last, streak >= NEEDED and not blocking and not unheard


def ready(c, p):
    """The last graded round when two in a row were clean and nothing important has changed since."""
    rows = rounds(c, p["id"])
    if not rows:
        return None
    *_, last, done = _verdict(rows, questions(c, p["id"]), p.get("joined", ()))
    if not done or now() - last["began"] > AGE:
        return None
    record, pins = _record(c, p["id"]), evidence._pins(p)
    places = _placed(c, p, record, pins)
    return None if "conflict" in places.values() or _lost(c, p, record, pins, places) else last


_LOG = re.compile(r"(?:^|/)(?:change ?-?_?log|changes|history|news|release[-_ ]?notes|releases)\.mdc?$", re.I)


def _unchecked(c, p, since):
    """Finished work that changed no written page and has no note saying none was needed."""
    noted = {n["ticket"] for n in c.all("intake_note") if n["project"] == p["id"]}
    result = []
    for t in c.all("ticket"):
        if t["project"] != p["id"] or t["state"] not in FINISHED or t["id"] in noted or t["updated"] < since:
            continue
        if t.get("consultation"):  # Advice changes nothing in the project.
            continue
        candidate = c.get("candidate", t["candidate"], {}) if t.get("candidate") else {}
        if not any(path.lower().endswith((".md", ".mdc")) and not _LOG.search(path)
                   for paths in candidate.get("changed", {}).values() for path in paths):
            result.append(t["id"])
    return result


def _allowed(rows, asked):
    """Access or tools that a person has answered about since the last session began."""
    began = rows[-1]["began"] if rows else 0
    return [q["key"] for q in asked if q.get("kind", "fact") != "fact" and q["state"] == "answered" and q["answered"] >= began]


def _places(rows):
    """What sessions have read about the project's past, and what they could not. The latest word about a place counts."""
    found = {}
    for r in rows:
        for row in r.get("past", []):
            found[row["place"].casefold()] = dict(row, round=r["number"])
    return dict(read=[dict(place=x["place"], round=x["round"]) for x in found.values() if "why" not in x],
                not_read=[x for x in found.values() if "why" in x])


def _untried(p, record, rows):
    """Repositories that joined the project, as long as no session was graded on work in them."""
    graded = {task for r in rows if r.get("grade") for task in r["tasks"]}
    return sorted(p.get("joined", {}).keys() - {t["repo"] for t in record["tasks"] if t["id"] in graded}) if rows else []


def _steps(record, live, asked, verdict, unseen, lost, places, unchecked, old, allowed, untried=()):
    streak, blocking, unheard, _, done = verdict
    if live:
        do = dict(trying="next" if _tried(live) else "attempt", tried="grade", graded="repair")[live["state"]]
        yield dict(do=do, owner="agent", round=live["id"], why=words.STEPS[do])
    if blocking:
        yield dict(do="answer", owner="human", questions=blocking, why=words.STEPS["answer"])
    if lost:
        yield dict(do="correct", owner="agent", files=sorted(lost), why=words.STEPS["correct"])
    conflicts = sorted(name for name, state in places.items() if state == "conflict")
    if conflicts:
        yield dict(do="reconcile", owner="agent", files=conflicts, why=words.STEPS["reconcile"])
    due = not done or old or lost or conflicts
    if due and allowed:
        yield dict(do="arrange", owner="agent", questions=allowed, why=words.STEPS["arrange"])
    short = max(1, NEEDED - streak) * PER_ROUND - len(unseen)
    if due and short > 0:
        new = dict(repositories=untried, why=words.NEW + " " + words.STEPS["tasks"]) if untried else {}
        yield dict(dict(do="tasks", owner="agent", count=short, why=words.STEPS["tasks"]), **new)
    if due and len(unseen) >= PER_ROUND and not live:
        yield dict(do="round", owner="agent", why=words.STEPS["ingest" if unheard else "old" if done else "round"])
    drafts = sorted(name for name, state in places.items() if state == "draft")
    if drafts and done:
        yield dict(do="propose", owner="agent", files=drafts, why=words.STEPS["propose"])
    if unchecked:
        yield dict(do="check", owner="agent", tickets=unchecked[:20], count=len(unchecked), why=words.STEPS["check"])


def _public_question(q):
    return {k: q[k] for k in ("key", "kind", "version", "ask", "matters", "importance", "guess", "looked", "state", "answer",
                              "by", "answered", "rated", "reopen", "why", "settled") if q.get(k) is not None}


def status(c, p):
    record, rows, asked = _record(c, p["id"]), rounds(c, p["id"]), questions(c, p["id"])
    pins = evidence._pins(p)
    places = _placed(c, p, record, pins)
    lost = _lost(c, p, record, pins, places)
    joined, untried = p.get("joined", ()), _untried(p, record, rows)
    verdict = _verdict(rows, asked, joined)
    streak, _, _, last, done = verdict
    unseen, live = _unseen(record, rows), _live(rows)
    old = bool(done and now() - last["began"] > AGE)
    started = min([r["began"] for r in rows], default=None)
    unchecked = _unchecked(c, p, last["began"] if last else started) if started else []
    stale = old or lost or "conflict" in places.values()
    # It was ready with the repositories it had then.
    grown = not done and bool(joined) and _verdict(rows, asked)[-1]
    state = ("not_started" if not rows else "recheck" if grown else "in_progress" if not done else
             "recheck" if stale else "ready")
    counts = {name: sum(q["state"] == name for q in asked)
              for name in ("open", "answered", "nobody_knows", "withdrawn")}
    return dict(
        schema=1, project=p["id"], state=state, clean_rounds=min(streak, NEEDED), needed=NEEDED,
        next=list(_steps(record, live, asked, verdict, unseen, lost, places, unchecked, old, _allowed(rows, asked), untried)),
        rounds=[_summary(r) for r in rows],
        tasks=dict(rev=record["rev"], chosen=len(record["tasks"]), untried=len(unseen)),
        untested_repositories=untried,
        questions=dict(counts, list=[_public_question(q) for q in asked if q["state"] != "answered"]),
        past=_places(rows),
        # Written by the last session or settled since it began, so no other session has worked from these yet.
        untested_pages=sorted(n for n, row in record["files"].items() if last and (
            row["round"] == last["id"] or row.get("settled", {}).get("at", -1) >= last["began"])),
        files={name: dict(state=places[name], why=row["why"], remove=not row["text"], evidence=row["text"],
                          changed_sources=lost.get(name, []), **{k: row[k] for k in ("settled",) if k in row})
               for name, row in sorted(record["files"].items())},
        limits=words.LIMITS)


def _summary(r):
    grade = r.get("grade") or {}
    return dict(id=r["id"], rev=r["rev"], number=r["number"], state=r["state"], began=r["began"],
                clean=grade.get("clean"), new_work=len(r["new_work"]), claimed_ready=r.get("claimed_ready"),
                files=len(r.get("files", [])),
                results=[dict(task=x["task"], result=x["result"], wrong=len(x["wrong"]))
                         for x in grade.get("results", [])])


def compare(c, a):
    """What a grader needs. Refuse while the session could still be working on the tasks."""
    r = c.need("intake_round", safe(a["round"]))
    p = c.need("project", r["project"])
    require(r["state"] != "trying" and r.get("attempts"), "attempts_first")
    tasks = {t["id"]: t for t in _record(c, p["id"])["tasks"]}
    rows = [dict(tasks[x["task"]], mirror=p["mirrors"].get(tasks[x["task"]]["repo"]), attempt=x) for x in r["attempts"]]
    with _folder(c, a["output"]) as root:
        _pages(c, p, root)
        for row in rows:
            if row["attempt"].get("patch"):
                _place(root, row["id"] + ".patch", c.read(row["attempt"].pop("patch")))
        _place(root, "tasks.json", json.dumps(rows, indent=1, ensure_ascii=False).encode())
        _place(root, "README.md", words.judge(questions(c, p["id"])).encode())
    return dict(_summary(r), output=str(root))


def repair(c, a):
    """Everything the session that tried needs to fix what let it down."""
    r = c.need("intake_round", safe(a["round"]))
    p = c.need("project", r["project"])
    require(r["state"] == "graded", "wrong_step", r["state"])
    with _folder(c, a["output"]) as root:
        kept = _pages(c, p, root, drafts=True)
        tried = {t["id"]: t for t in _record(c, p["id"])["tasks"] if t["id"] in r["tasks"]}
        # The history shows a finished change. What else the team did stands nowhere but here.
        results = [dict(row, did=tried[row["task"]]["did"]) if "did" in tried[row["task"]] else row for row in r["grade"]["results"]]
        _place(root, "grade.json", json.dumps(results, indent=1, ensure_ascii=False).encode())
        before = past.view(c, p, list(tried.values()))
        _place(root, "past.json", json.dumps(before, indent=1, ensure_ascii=False).encode())
        _place(root, "README.md", words.fix(p, questions(c, p["id"]), kept, before).encode())
    # Remember the version this session starts from, so a later change by the team is noticed and not lost.
    return dict(_summary(c.put("intake_round", r["id"], dict(r, seen=evidence._pins(p)), r["rev"])), output=str(root))


# Finished work to try again

def _commit(p, repo, revision):
    require(isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", revision), "invalid_revision")
    try:
        _git(p["mirrors"][repo], "merge-base", "--is-ancestor", revision, "refs/heads/" + p["branch"])
    except Error:
        raise Error("unknown_revision", revision) from None
    return revision


def choose_tasks(c, p, a):
    record, taken = _record(c, p["id"]), rounds(c, p["id"])
    require(record["rev"] == a.get("expected", 0), "stale_revision")
    session = safe(a["session"])
    require(session not in {r["session"] for r in taken}, "session_already_used")
    rows, drop = _items(a.get("tasks", []), 64, ("id", "repo", "ask"), ("done", "at", "did")), a.get("drop", [])
    require((rows or drop) and isinstance(drop, list) and all(isinstance(name, str) for name in drop), "invalid_intake")
    untried = {t["id"] for t in _unseen(record, taken)}
    require(set(drop) <= untried, "task_in_use", "Only a task that no session has tried can be dropped.")
    kept = [t for t in record["tasks"] if t["id"] not in drop]
    require(len(kept) + len(rows) <= 256, "invalid_intake")
    known = {t["id"].casefold() for t in kept}
    added = []
    for row in rows:
        require(safe(row["id"]).casefold() not in known, "duplicate_task", row["id"])
        require(isinstance(row["repo"], str) and row["repo"] in p["mirrors"], "invalid_intake")
        require(set(row) - {"id", "repo", "ask"} in ({"done"}, {"at", "did"}), "invalid_intake",
                "A finished change needs done. Other work needs at, the commit the project was at, and did.")
        if "did" in row:
            # Work that left no change, such as a release, an alert or a monthly job.
            at = _commit(p, row["repo"], row["at"])
            _listing(p, row["repo"], at)
            task = dict(id=row["id"], repo=row["repo"], done=at, base=at, did=_prose(row["did"], 8000), ask=_prose(row["ask"], 4000))
            task["change"] = digest([" ".join(task["did"].split()).casefold()])
            require(all(other["change"] != task["change"] for other in kept + added), "duplicate_task", row["id"])
            known.add(row["id"].casefold())
            added.append(task)
            continue
        done = _commit(p, row["repo"], row["done"])
        mirror = p["mirrors"][row["repo"]]
        parents = _git(mirror, "rev-list", "--parents", "-n", "1", done).split()[1:]
        require(parents, "nothing_before_this", row["id"])
        # Where a change sits in a file does not matter. What it changes does.
        diff = _git(mirror, "diff", "--binary", "--no-renames", parents[0], done, binary=True).split(b"\n")
        change = digest([line.hex() for line in diff if line and not line.startswith((b" ", b"@@", b"index "))])
        require(diff != [b""], "nothing_changed", row["id"])
        _listing(p, row["repo"], parents[0])
        # A merge brings in commits. Trying one and then the other is trying the same work twice.
        merged = _git(mirror, "rev-list", "--max-count=2000", parents[0] + ".." + done).split() if parents[1:] else []
        holds = merged or [done]
        task = dict(id=row["id"], repo=row["repo"], done=done, base=parents[0], change=change,
                    ask=_prose(row["ask"], 4000), **(dict(holds=holds) if merged else {}))
        for other in (t for t in kept + added if t["repo"] == row["repo"] and "did" not in t):
            require(other["change"] != task["change"] and other["done"] not in holds
                    and done not in other.get("holds", ()), "duplicate_task", row["id"])
        known.add(row["id"].casefold())
        added.append(task)
    saved = c.put("intake", p["id"], dict(record, tasks=kept + added,
                                          outsiders=sorted({*record["outsiders"], session})), record["rev"])
    return dict(project=p["id"], rev=saved["rev"],
                tasks=dict(chosen=len(saved["tasks"]), added=len(added), dropped=len(set(drop))))


# The packet a new session gets

def _listing(p, repo, revision):
    """One commit's ordinary files, and the names of what a session does not get. Refuse a snapshot that is too big."""
    omitted, preserved = p["policy"].get("omit_private", {}), p.get("preserved_assets", {}).get(repo, {})
    rows, total, skipped = [], 0, []
    for row in _git(p["mirrors"][repo], "ls-tree", "-rzl", revision, binary=True).split(b"\0")[:-1]:
        meta, path = row.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        try:
            path = path.decode()
        except UnicodeDecodeError:
            # A packet travels between filesystems. List the exact name
            # before opening the blob or trying a lossy filesystem path.
            skipped.append("non-UTF-8 path (hex) " + path.hex())
            continue
        if (mode not in (b"100644", b"100755") or kind != b"blob" or evidence._private(path)
                or repo + "/" + path in omitted or path in preserved or set(path.split("/")) & {"", ".", "..", ".git"}):
            skipped.append(path)
            continue
        total += int(size)
        rows.append((path, mode == b"100755", oid, int(size)))
    require(total <= SOURCE and len(rows) <= 50000, "source_budget", "The project was too big to hand out then.")
    return rows, skipped


def _export(p, repo, revision, folder):
    """Write one commit's ordinary files, without history, links or private files. Name what was left out."""
    rows, skipped = _listing(p, repo, revision)
    while rows:
        batch, size = [], 0
        while rows and (not batch or size + rows[-1][3] <= BATCH):
            batch.append(rows.pop())
            size += batch[-1][3]
        data = _git(p["mirrors"][repo], "cat-file", "--batch", binary=True,
                    data=b"".join(oid + b"\n" for _, _, oid, _ in batch))
        start = 0
        for path, executable, oid, length in batch:
            start += len(oid + b" blob " + str(length).encode() + b"\n")
            try:
                _place(folder, path, data[start:start + length], executable)
            except OSError as e:
                # This computer cannot hold a file with that name. Anything else, such as a full disk, is a failure.
                if e.errno not in (errno.EILSEQ, errno.EINVAL, errno.ENAMETOOLONG):
                    raise
                skipped.append(path)
            start += length + 1
    return skipped


def _place(folder, path, data, executable=False):
    target = folder / path
    # An older snapshot can hold a file where a folder is needed now, or the reverse.
    for parent in list(target.relative_to(folder).parents)[:-1]:
        if (folder / parent).is_file():
            (folder / parent).unlink()
    if target.is_dir():
        shutil.rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    target.chmod(0o700 if executable else 0o600)


def _add_pages(c, p, record, task, new, folder):
    """Add what is written down to an older snapshot, without showing the finished work.

    A page the project already had by then stays as it was. Otherwise a session gets today's version. When the work
    is new, or changed the page itself, it gets the page as intake wrote it, because people may have added the answer.
    Other repositories are read as they were before the work began, for the same reason. A draft that people replaced
    or removed, or that is still in dispute, is never shown: nobody may end up working from it.
    """
    rows, pins = record["files"], evidence._pins(p)
    places, today = _placed(c, p, record, pins), {} if new else _written(c, p, record, pins)
    began = int(_git(p["mirrors"][task["repo"]], "log", "-1", "--format=%ct", task["base"]))
    for repo in sorted({name.partition("/")[0] for name in rows}):
        names, own = [name for name in rows if name.startswith(repo + "/")], repo == task["repo"]
        when = task["base"] if own else _until(p, repo, pins[repo], began) if repo in pins else None
        at = {repo: when} if when else {}
        then, past = _heads(p, names, at), _past(p, record, names, at)
        after = _heads(p, names, {repo: task["done"]}) if own else then
        newer = {since: bool(when) and _ancestor(p, repo, since, when) for since in {rows[n]["since"] for n in names}}
        for name in names:
            row, path = rows[name], name.partition("/")[2]
            draft = c.read(row["text"]) if row["text"] else None
            oid, earlier = _written_oids(c, row, task["base"])
            replaces, early = {row["base"], *earlier}, new or after.get(name) != then.get(name)
            dropped = "settled" in row or places[name] in ("conflict", "removed")
            changed = then.get(name) not in replaces or places[name] == "edited" and then.get(name) != row["base"]
            if draft is not None and (name, oid) in past or early and dropped or newer[row["since"]] and changed:
                if not own and then.get(name):
                    _place(folder.parent, "pages/" + name,
                           _git(p["mirrors"][repo], "cat-file", "blob", then[name], binary=True))
                continue
            text = draft if early else today.get(name, draft)
            if text is not None:
                _place(*((folder, path) if own else (folder.parent, "pages/" + name)), text)
            elif own and (folder / path).is_file():
                (folder / path).unlink()


def _written(c, p, record, pins):
    """What is written down today, by repository path. None means removed."""
    places, heads = _placed(c, p, record, pins), _heads(p, record["files"], pins)
    result = {}
    for name, row in record["files"].items():
        if places[name] == "draft":
            result[name] = c.read(row["text"]) if row["text"] else None
        elif name in heads:
            mirror = p["mirrors"][name.partition("/")[0]]
            result[name] = _git(mirror, "cat-file", "blob", heads[name], binary=True) if heads[name] else None
    return result


def _pages(c, p, root, drafts=False):
    """Write today's pages. A draft the repository changed under is kept apart, so nobody's work is lost."""
    record, pins = _record(c, p["id"]), evidence._pins(p)
    for name, data in _written(c, p, record, pins).items():
        if data is not None:
            _place(root, "pages/" + name, data)
    kept = [name for name, state in _placed(c, p, record, pins).items()
            if drafts and state == "conflict" and record["files"][name]["text"]]
    for name in kept:
        _place(root, "drafts/" + name, c.read(record["files"][name]["text"]))
    return kept


def _output(c, value):
    require(isinstance(value, str) and Path(value).is_absolute(), "absolute_output_required")
    path = Path(value)
    _outside(c, path)
    require(not os.path.lexists(path), "output_exists")
    path.mkdir(mode=0o700)
    return path


def _outside(c, path):
    require(path.parent.is_dir(), "output_folder_missing", str(path.parent)[:300])
    require(not path.parent.resolve().is_relative_to(c.home.resolve()), "output_inside_factory")


@contextmanager
def _folder(c, value):
    root = _output(c, value)
    try:
        yield root
    except BaseException:
        shutil.rmtree(root)
        raise


def _packet(c, p, record, r, asked, output):
    """Write the next task alone. A later snapshot already holds the finished version of an earlier one."""
    task = next(t for name in r["tasks"] if name not in _tried(r) for t in record["tasks"] if t["id"] == name)
    with _folder(c, output) as root:
        # Git looks upward. From inside a checkout, one command shows the finished work.
        require(not any((parent / ".git").exists() for parent in root.resolve().parents), "output_inside_repository",
                "Choose a folder that is not inside a Git checkout.")
        folder = root / "project"
        folder.mkdir()
        try:
            skipped = _export(p, task["repo"], task["base"], folder)
        except (Error, subprocess.TimeoutExpired) as e:
            first = "Close this round with intake.finish and abandoned. Then drop" if r.get("attempts") else "Drop"
            raise Error(getattr(e, "code", "source_unavailable"), f"Task {task['id']} cannot be exported. {first} it "
                        "with intake.tasks and choose another.") from None
        _add_pages(c, p, record, task, task["id"] in r["new_work"], folder)
        guide = words.packet(task, asked, skipped, (root / "pages").is_dir())
        _place(root, "README.md", guide.encode(errors="replace"))
    return dict(output=str(root), task=task["id"], left_out=len(skipped))


def _tried(r):
    return {row["task"] for row in r.get("attempts", [])}


def _fresh_work(p, rows, tasks):
    """Tasks finished after every session that wrote pages had stopped reading."""
    last = next((r for r in reversed(rows) if "read" in r), None)
    if last is None:
        return {t["id"] for t in tasks}
    later = {}
    for repo in {t["repo"] for t in tasks}:
        read = repo in last["read"]
        since = ["^" + last["read"][repo]] if read else []
        try:
            found = _git(p["mirrors"][repo], "log", "--format=%H %ct", "refs/heads/" + p["branch"], *since)
        except Error:
            found = ""  # Rewritten history cannot show what came later.
        # Work that waited on another branch was there to read, even if it was merged later.
        later[repo] = {row.split()[0] for row in found.splitlines() if not read or int(row.split()[1]) >= last["ended"]}
    return {t["id"] for t in tasks if set(t.get("holds", [t["done"]])) <= later[t["repo"]]}


def _oldest_first(p, tasks):
    """A commit always has more history behind it than anything it contains. Work that left no change shows in no folder, so it waits."""
    return sorted(tasks, key=lambda t: ("did" in t, int(_git(p["mirrors"][t["repo"]], "rev-list", "--count", t["done"]))))


def begin(c, p, a):
    record, rows, asked = _record(c, p["id"]), rounds(c, p["id"]), questions(c, p["id"])
    session, live = safe(a["session"]), _live(rows)
    if live:
        # The same session comes back here for its next task, or for a folder it lost.
        require(live["session"] == session and live["state"] == "trying", "round_in_progress", live["id"])
        return dict(_summary(live), **_packet(c, p, record, live, asked, a["output"]))
    require(session not in {*record["outsiders"], *(r["session"] for r in rows)}, "session_already_used",
            "Start a session that has not picked tasks, graded or taken a round here.")
    untried = _unseen(record, rows)
    fresh = _fresh_work(p, rows, untried)
    tasks = _oldest_first(p, sorted(untried, key=lambda t: t["id"] not in fresh)[:PER_ROUND])
    require(len(tasks) == PER_ROUND, "tasks_required",
            f"A round needs {PER_ROUND} tasks that no session has tried. Choose more finished work with intake.tasks.")
    r = dict(project=p["id"], number=len(rows) + 1, session=session, state="trying", began=now(),
             heard={q["key"]: digest(told(q)) for q in asked if told(q)},
             tasks=[t["id"] for t in tasks], new_work=[t["id"] for t in tasks if t["id"] in fresh],
             pins=evidence._pins(p), instructions=digest([words.TRY, words.REPAIR]))
    packet = _packet(c, p, record, r, asked, a["output"])
    return dict(_summary(c.put("intake_round", uid(), r, 0)), **packet)


# Try, grade, repair

def _round(c, a, *states):
    r = c.need("intake_round", safe(a["round"]))
    require(type(a["expected"]) is int and r["rev"] == a["expected"], "stale_revision")
    require(r["state"] in states, "wrong_step", r["state"])
    return r, c.need("project", r["project"])


def _each(rows, r):
    names = [row["task"] for row in rows]
    require(all(isinstance(name, str) for name in names) and sorted(names) == sorted(r["tasks"]), "every_task_once")


def attempt(c, a):
    r, _ = _round(c, a, "trying")
    due = next(name for name in r["tasks"] if name not in _tried(r))
    require(a["task"] == due, "wrong_task", due)
    require(isinstance(a["guesses"], list) and len(a["guesses"]) <= 40, "invalid_intake")
    item = dict(task=due, summary=_prose(a["summary"], 8000), guesses=[_prose(g, 1000) for g in a["guesses"]])
    if a.get("patch"):
        item["patch"] = c.blob(_plain(a["patch"], PATCH).encode())
    r = dict(r, attempts=[*r.get("attempts", []), item])
    left = len(r["tasks"]) - len(r["attempts"])
    return dict(_summary(c.put("intake_round", r["id"], dict(r, state="trying" if left else "tried"), r["rev"])),
                tasks_left=left)


def grade(c, a):
    r, p = _round(c, a, "tried")
    session = safe(a["session"])
    require(session not in {x["session"] for x in rounds(c, p["id"])}, "own_work",
            "A session that took a round here cannot grade one.")
    rows = _items(a["results"], PER_ROUND, ("task", "result", "wrong"), ("note",))
    _each(rows, r)
    for row in rows:
        require(row["result"] in RESULTS, "invalid_intake")
        for item in _items(row["wrong"], 40, ("guess", "truth")):
            _prose(item["guess"], 1000), _prose(item["truth"], 1000)
        if "note" in row:
            _prose(row["note"], 2000)
    clean = all(row["result"] == "done" and not row["wrong"] for row in rows)
    record = _record(c, p["id"])
    c.put("intake", p["id"], dict(record, outsiders=sorted({*record["outsiders"], session})), record["rev"])
    done = dict(results=rows, clean=clean, by=session, at=now())
    r = dict(r, state="graded", seen=evidence._pins(p), grade=done)
    return _summary(c.put("intake_round", r["id"], r, r["rev"]))


def _page(p, row):
    require(isinstance(row["repo"], str) and row["repo"] in p["mirrors"] and isinstance(row["path"], str),
            "invalid_file")
    path = row["path"]
    require(path.isprintable() and all(len(part.encode()) <= 200 for part in path.split("/")) and len(path) <= 300
            and path.lower().endswith((".md", ".mdc"))
            and not set(path.split("/")) & {"", ".", "..", ".git"} and "\\" not in path, "invalid_file",
            "Written context is Markdown inside the repository. Send code comments through normal work.")
    name = row["repo"] + "/" + path
    # What the page says is checked. A page about where credentials live is worth having.
    require(not delivery_checks.PRIVATE.search(path) and name not in p["policy"].get("omit_private", {})
            and path not in p.get("preserved_assets", {}).get(row["repo"], {}), "private_file")
    return name


def _withdraw(c, p, r, prior, row):
    """Close a question that turned out not to need a person. Return why not when a session cannot decide that."""
    require({"id", "withdraw"} <= set(row) <= {"id", "withdraw", "sources"}, "invalid_question")
    why = _prose(row["withdraw"], 1000)
    if not prior or prior["state"] != "open":
        # Somebody may have answered while the session was working.
        return "already_answered" if prior and prior["state"] != "withdrawn" else "not_open"
    if "rated" in prior and (prior["importance"] == "high" or not prior.get("answer")):
        return "person_decides"
    if prior.get("answer"):
        # Someone already answered. Not asking again leaves what they said in place.
        rest = {k: v for k, v in prior.items() if k != "reopen"}
        state = "nobody_knows" if UNKNOWN.fullmatch(prior["answer"]) else "answered"
        return c.put("intake_question", _key(p["id"], row["id"]), dict(rest, state=state), prior["rev"])
    # Nobody should be able to finish intake by taking an important question away without showing why.
    items = _items(row.get("sources", []), SOURCES, ("kind",), SOURCE_FIELDS)
    if prior["importance"] == "high" and all(item["kind"] in ("link", "said") for item in items):
        return "source_required"
    return c.put("intake_question", _key(p["id"], row["id"]), dict(
        prior, state="withdrawn", why=why, settled=_sources(c, p, r["seen"], items) if items else []), prior["rev"])


def _ask(c, p, r, row):
    """Record one question. Return why not when it is set aside, so it never costs the rest of a report."""
    require(isinstance(row, dict) and isinstance(row.get("id"), str)
            and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", row["id"]), "invalid_question")
    key = _key(p["id"], row["id"])
    prior = c.get("intake_question", key)
    if "withdraw" in row:
        return _withdraw(c, p, r, prior, row)
    require({"id", "ask", "matters", "importance"} <= set(row) <= {"id", "ask", "matters", "importance", "guess",
                                                                 "looked", "reopen", "kind"}
            and row["importance"] in LEVELS and row.get("kind", "fact") in KINDS, "invalid_question")
    replied = prior and prior.get("answer")
    if replied and prior["state"] != "open" and "reopen" not in row:
        return "already_answered"
    asks_for = prior.get("kind", "fact") if prior else "fact"
    if prior and told(dict(prior, state="open")) and row.get("kind", asks_for) != asks_for:
        # What somebody answered stays what it was asked for. Otherwise a yes could come to mean something else.
        return "needs_its_own_id"
    # Once a person has replied, asking again is allowed and only a person can make it hold things up.
    importance = "medium" if replied and row["importance"] == "high" else row["importance"]
    if prior and prior["state"] == "open" and prior["importance"] == "high":
        importance = "high"  # Only a person can say that it matters less.
    data = {k: prior[k] for k in ("answer", "by", "answered", "rated", "weight", "before") if prior and k in prior}
    if replied and prior["state"] != "open" and prior["importance"] == "high":
        data.pop("rated", None)  # That rating was met by the answer. Asking again is a new decision.
    if "rated" in data:
        importance = prior["importance"]
    data.update(project=p["id"], key=row["id"], state="open", round=r["id"], importance=importance,
                asked=prior["asked"] if prior else now(), ask=_prose(row["ask"], 600),
                matters=_prose(row["matters"], 600))
    require(data["ask"].rstrip().endswith("?"), "invalid_question")
    if (kind := row.get("kind", asks_for)) != "fact":
        data["kind"] = kind
    for field in ("guess", "looked", "reopen"):
        if field in row:
            data[field] = _prose(row[field], 1000)
    # An answer belongs to the wording people saw. "Yes" to an older guess is not an answer to a new one.
    same = prior and "reopen" not in row and all(prior.get(k) == data.get(k) for k in ("ask", "guess", "kind"))
    data["version"] = prior["version"] + (not same) if prior else 1
    return c.put("intake_question", key, data, prior["rev"] if prior else 0)


def _list(value):
    require(isinstance(value, list) and len(value) <= 40, "invalid_intake", "Send a list of at most 40.")
    return value


def _went(field, rows):
    """Places that a session read or could not read. One that cannot be kept is named, so that it is easy to mend."""
    for no, row in enumerate(rows, 1):
        try:
            _prose(row["place"], 300), _prose(row.get("why", "-"), 600)
        except Error as e:
            raise Error(e.code, f"{field}, entry {no}: {e.message}") from None
    return rows


def finish(c, a):
    if "abandoned" in a:
        r, _ = _round(c, a, *OPEN)
        require(set(a) == {"round", "expected", "abandoned"}, "invalid_intake")
        # A grade already given still counts, so walking away cannot hide a wrong guess.
        return _summary(c.put("intake_round", r["id"], dict(r, state="abandoned", ended=now(),
                                                            why=_prose(a["abandoned"], 1000)), r["rev"]))
    r, p = _round(c, a, "graded")
    require(type(a.get("ready")) is bool, "invalid_intake")
    pins, at = evidence._pins(p), now()
    rows = _items(a.get("files", []), 64, ("repo", "path", "text", "why"), ("sources",), "invalid_file")
    names = [_page(p, row) for row in rows]
    record, seen = _record(c, p["id"]), r["seen"]
    # Two names that differ only by case are one file on many computers.
    require(len(names) == len(set(names)) and len({n.casefold() for n in {*names, *record["files"]}})
            == len({*names, *record["files"]}), "duplicate_file")
    require(len({*record["files"], *names}) <= 256, "file_limit")
    heads = _heads(p, names, seen)
    files = dict(record["files"])
    for name, row in zip(names, rows):
        require(name in heads, "source_unavailable", row["repo"])
        prior = files.get(name, dict(text=None, earlier=[]))
        page = dict(why=_prose(row["why"], 600), at=at, round=r["id"], base=heads[name], since=seen[row["repo"]],
                    text=None, sources=[], earlier=(prior["earlier"] + [prior["text"]] * bool(prior["text"]))[-20:])
        if row["text"] is None:
            require(heads[name] or files.get(name, {}).get("text"), "nothing_to_remove", name)
            if not heads[name]:
                files.pop(name)
                continue
        else:
            items = _items(row.get("sources", []), SOURCES, ("kind",), SOURCE_FIELDS)
            page.update(text=c.blob(_prose(row["text"], FILE).encode()), sources=_sources(c, p, seen, items))
        files[name] = page
    items = a.get("questions", [])
    require(isinstance(items, list) and len(items) <= 100, "invalid_question")
    require(len({canonical(row.get("id") if isinstance(row, dict) else row) for row in items}) == len(items),
            "duplicate_question")
    went = _went("read", [dict(place=place) for place in _list(a.get("read", []))])
    went += _went("not_read", _items(a.get("not_read", []), 40, ("place", "why")))
    kept = [(row, _ask(c, p, r, row)) for row in items]
    asked = [row["id"] for row, saved in kept if isinstance(saved, dict)]
    aside = [dict(id=row["id"], why=saved) for row, saved in kept if isinstance(saved, str)]
    c.put("intake", p["id"], dict(record, files=files), record["rev"])
    c.put("intake_round", r["id"], dict(r, state="finished", ended=at, files=names, questions=asked, read=pins, past=went,
                                        claimed_ready=a["ready"]), r["rev"])
    return dict(status(c, p), set_aside=aside)


# Questions for people

def _cell(value):
    # A spreadsheet runs a cell that starts like a formula. This text came from a repository.
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def sheet(c, p, a):
    asked = [q for q in questions(c, p["id"]) if q["state"] == "open"]
    stream = io.StringIO()
    writer = csv.writer(stream)
    writer.writerow(COLUMNS)
    for q in asked:
        before = f"{q['by']}: {q['answer']}" if q.get("answer") else ""
        if before and "reopen" in q:
            before += "\nWe ask again because: " + q["reopen"]
        asks = q["ask"] + ("\n" + words.A_YES[q["kind"]] if q.get("kind") in words.A_YES else "")
        cells = [_cell(asks), *(_cell(q.get(k, "")) for k in ("matters", "guess", "looked")), _cell(before)]
        writer.writerow([q["key"], f"{q['version']}{q['importance'][0]}", q["importance"], *cells, "", ""])
    text = stream.getvalue()
    if "output" not in a:
        return dict(questions=len(asked), csv=text)
    from ops_writer import write

    path = Path(a["output"]) if isinstance(a["output"], str) else Path()
    require(path.is_absolute(), "absolute_output_required")
    _outside(c, path)
    try:
        # The mark makes spreadsheet programs read accents and quotes correctly.
        write(path, "\ufeff" + text, exclusive=True)
    except FileExistsError:
        raise Error("output_exists") from None
    return dict(questions=len(asked), output=str(path))


def _rows(value):
    try:
        text = _load(value, SHEET, "invalid_sheet").decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Error("invalid_sheet", "Save the spreadsheet as CSV UTF-8 and try again.") from None
    first = text.split("\n", 1)[0]
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=max(",;\t", key=first.count)))
    require(rows, "invalid_sheet")
    head = [cell.strip() for cell in rows[0]]
    used = (0, 1, 2, 8, 9)
    require({COLUMNS[i] for i in used} <= set(head), "invalid_sheet", "Keep the first row as exported.")
    places = [head.index(COLUMNS[i]) for i in used]
    for row in rows[1:]:
        ident, version, matters, answer, by = ((row[i].strip() if i < len(row) else "") for i in places)
        # The version also carries the rating as exported, so only a person's edit counts as one.
        seen = re.fullmatch(r"([0-9]{1,9})([hml])", version)
        matters = matters.casefold()
        rated = bool(matters) and (not seen or matters[:1] != seen[2])
        if ident and (answer or rated):
            yield dict(id=ident, version=int(seen[1]) if seen else -1, by=by,
                       **(dict(importance=matters) if rated else {}), **(dict(answer=answer) if answer else {}))


def answer(c, p, a):
    """Record what people said. One unusable row never loses the rest of somebody's spreadsheet."""
    require(("answers" in a) != ("file" in a), "invalid_intake")
    rows = list(_rows(a["file"])) if "file" in a else _items(a["answers"], 256, ("id", "version", "by"),
                                                             ("answer", "importance", "replace"))
    recorded, skipped, important = [], [], []
    for row in rows:
        try:
            key = _key(p["id"], row["id"])
            q = c.get("intake_question", key)
            require(q and q["state"] != "withdrawn", "unknown_question")
            changes = {}
            if "importance" in row and ("rated" not in q or row["importance"] != q["importance"]):
                require(row["importance"] in LEVELS, "invalid_importance")
                changes["importance"] = row["importance"]
            if "answer" in row:
                text = _prose(row["answer"], 4000).strip()
                text = text if "\n" in text else " ".join(text.split())
                state = "nobody_knows" if UNKNOWN.fullmatch(text) else "answered"
                require(state == "nobody_knows" or not _NO_ANSWER.fullmatch(text), "not_an_answer")
                if (q["state"], q.get("answer")) != (state, text):
                    changes.update(state=state, answer=text, answered=now())
            if not changes:
                continue
            by = _prose(row["by"], 120, "name_required").strip()
            # Two people can disagree. Keep what the first one said until somebody decides between them.
            mine = lambda name: row.get("replace") is True or q[name].casefold() == by.casefold()
            # A question asked again invites a new answer. Somebody else not knowing does not undo the first one.
            defended = q["state"] == "answered" or told(q) and changes.get("state") == "nobody_knows"
            require("answer" not in changes or not defended or mine("by"), "answered_by_someone_else")
            require("importance" not in changes or "rated" not in q or mine("rated"), "rated_by_someone_else")
            require(type(row["version"]) is int and q["version"] == row["version"], "question_changed")
            # Once a person says how much something matters, no session can change it.
            changes.update(**(dict(rated=by) if "importance" in changes else {}),
                           **(dict(by=by) if "answer" in changes else {}))
            # Asking again lowers the rating. An answer that mattered still has to reach a new session.
            earlier = [q["importance"]] if "rated" in q else [q.get("weight", q["importance"]), q["importance"]]
            changes["weight"] = changes.get("importance") or min(earlier, key=LEVELS.index)
            if "answer" in changes and told(q):
                changes["before"] = [*q.get("before", []), {k: q[k] for k in ("answer", "by", "answered")}][-20:]
            c.put("intake_question", key, dict(q, **changes), q["rev"])
            recorded.append(row["id"])
            if changes.get("state") == "answered" and changes["weight"] == "high":
                important.append(dict(id=row["id"], answer=changes["answer"]))
        except Error as e:
            skipped.append(dict(id=str(row["id"])[:64], why=e.code))
    return dict(recorded=recorded, skipped=skipped, important=important,
                open=sum(q["state"] == "open" for q in questions(c, p["id"])))


# Keep it true

def propose(c, p, a):
    """Write the drafts where someone can put them on a branch. The usual review decides what lands."""
    record, pins = _record(c, p["id"]), evidence._pins(p)
    places = _placed(c, p, record, pins)
    conflicts = sorted(name for name, state in places.items() if state == "conflict")
    drafts = {name: record["files"][name] for name, state in sorted(places.items()) if state == "draft"}
    require(drafts, "repository_changed" if conflicts else "nothing_to_propose", ", ".join(conflicts)[:400])
    with _folder(c, a["output"]) as root:
        for name, row in drafts.items():
            if row["text"]:
                _place(root, name, c.read(row["text"]))
    return dict(output=str(root), bases=pins, conflicts=conflicts,
                remove=[n for n, row in drafts.items() if not row["text"]],
                files={n: row["why"] for n, row in drafts.items()}, state=status(c, p)["state"], approval="required")


def settle(c, p, a):
    """Somebody compared both versions of a page and the repository's is right. The draft stays on record.

    A new wording says nothing about whether the rule behind it still holds, so that takes a second look.
    """
    record, names, pins = _record(c, p["id"]), a["files"], evidence._pins(p)
    require(isinstance(names, list) and names and all(isinstance(name, str) for name in names), "invalid_file")
    require(type(a.get("checked", False)) is bool, "invalid_intake")
    places = _placed(c, p, record, pins)
    wrong = [name for name in names if places.get(name) != "conflict"]
    require(not wrong, "not_in_conflict", ", ".join(wrong)[:400])
    heads, lost = _heads(p, names, pins), _lost(c, p, record, pins, places)
    doubtful = [name for name in names if heads.get(name) and name in lost]
    require(a.get("checked") or not doubtful, "source_changed", "Something these pages cite has changed. Check that "
            "the repository's version is still true, then send checked:true. " + ", ".join(doubtful)[:300])
    done = dict(why=_prose(a["why"], 1000), at=now())
    files = {name: dict(row, settled=done) if name in names else row for name, row in record["files"].items()}
    c.put("intake", p["id"], dict(record, files=files), record["rev"])
    return status(c, p)


def note(c, p, a):
    t = c.need("ticket", safe(a["ticket"]))
    require(t["project"] == p["id"], "scope")
    require(t["state"] in FINISHED and a["result"] in ("nothing", "updated"), "invalid_intake")
    key = _key(p["id"], t["id"])
    prior = c.get("intake_note", key, {})
    return c.put("intake_note", key, dict(project=p["id"], ticket=t["id"], result=a["result"],
                                          why=_prose(a["why"], 1000)), prior.get("rev", 0))


FIELDS = {
    "intake.tasks": ({"project", "session"}, {"tasks", "drop", "expected"}),
    "intake.begin": ({"project", "session", "output"}, set()),
    "intake.attempt": ({"round", "expected", "task", "summary", "guesses"}, {"patch"}),
    "intake.compare": ({"round", "output"}, set()),
    "intake.grade": ({"round", "expected", "session", "results"}, set()),
    "intake.repair": ({"round", "output"}, set()),
    "intake.finish": ({"round", "expected"}, {"files", "questions", "ready", "abandoned", "read", "not_read"}),
    "intake.past": ({"project"}, set()),
    "intake.status": ({"project"}, set()),
    "intake.sheet": ({"project"}, {"output"}),
    "intake.answer": ({"project"}, {"answers", "file"}),
    "intake.propose": ({"project", "output"}, set()),
    "intake.settle": ({"project", "files", "why"}, {"checked"}),
    "intake.note": ({"project", "ticket", "result", "why"}, set()),
}


ROWS = dict(results={"task", "result", "wrong", "note"}, files={"repo", "path", "text", "why", "sources"},
            questions={"id", "ask", "matters", "importance", "guess", "looked", "reopen", "withdraw", "sources", "kind"},
            not_read={"place", "why"}, wrong={"guess", "truth"},
            sources=lambda x: SOURCE_KINDS.get(str(x.get("kind")) if isinstance(x, dict) else "", {"kind"}))


def _reported(op, a):
    """Take the session's own file as it is. It can never choose the round, the step or who it was."""
    require(op in ("intake.attempt", "intake.grade", "intake.finish"), "invalid_intake")
    try:
        data = json.loads(_load(a["report"], REPORT, "invalid_report"))
    except (ValueError, RecursionError):
        raise Error("invalid_report", "The report is not valid JSON.") from None
    data = dict(results=data) if op == "intake.grade" else data
    require(isinstance(data, dict) and not set(data) & {"round", "expected", "session", "abandoned", "report", *a},
            "invalid_report")
    extra = set()

    def keep(row, fields, where=""):
        # Sessions add notes of their own. Losing the report over one helps nobody.
        if not isinstance(row, dict):
            return row
        extra.update(where + str(k) for k in row.keys() - fields)
        row = {k: v for k, v in row.items() if k in fields}
        for name, inner in ROWS.items():
            if isinstance(row.get(name), list):
                row[name] = [keep(x, inner(x) if callable(inner) else inner, where + name + ".")
                             for x in row[name]]
        return row

    data = keep(data, set().union(*FIELDS[op]))
    return {**data, **{k: v for k, v in a.items() if k != "report"}}, sorted(extra)[:20]


def handle(c, op, a):
    require(c.role == "owner", "denied")
    a, ignored = _reported(op, a) if "report" in a else (a, [])
    required, optional = FIELDS[op]
    require(required <= set(a) <= required | optional, "invalid_intake", "Needs " + ", ".join(sorted(required))
            + (". May have " + ", ".join(sorted(optional)) if optional else "") + ".")
    if "round" in required:
        result = dict(attempt=attempt, compare=compare, grade=grade, repair=repair,
                      finish=finish)[op.partition(".")[2]](c, a)
        return dict(result, ignored=ignored) if ignored else result
    p = c.need("project", safe(a["project"]))
    if op in ("intake.status", "intake.past"):
        return status(c, p) if op == "intake.status" else past.view(c, p)
    return {"intake.tasks": choose_tasks, "intake.begin": begin, "intake.sheet": sheet, "intake.answer": answer,
            "intake.propose": propose, "intake.settle": settle, "intake.note": note}[op](c, p, a)
