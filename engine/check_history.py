"""Summarize how a project's own checks really ran: how long they took, how often they failed and what happened then.

A reader takes a few changes from each recent week, so a busy repository costs no more than a quiet one. The
summary keeps the names of checks. Names of branches and people and the numbers of changes stay with the reader.
It says what stands out. Whether that is good enough for this project is for whoever reads it to judge.
"""
from collections import defaultdict
from datetime import datetime, timezone
from itertools import takewhile
import json
import re
from statistics import median

import ci_timing
from core import Error, digest, now, require
import delivery_checks
from guardrail_questions import HISTORY, RESULTS

KIND = "check_history"
FILE = "check_history.json"
DAY = 86400
WEEK = 7 * DAY
WEEKS = 8
KEEP = 30 * DAY
LIMIT = 64 << 10
CHECKS = 40
FEWER = 8  # As many kinds of checks and steps are named as holding up a change or being done again.
# Fewer than this in a week says more about those few changes than about the week.
FEW = 3
FAILED = {"failure", "timed_out", "startup_failure", "error"}
RAN = FAILED | {"success", "neutral", "action_required"}
NOTICED = ("slower", "more_machine_time", "waiting_for_machines", "not_waiting_for_machines", "merged_while_failing", "keeps_failing")
WHY = {
    "never_read": "Nobody has read the run history yet.",
    "not_on_github": "This repository is not enrolled from GitHub, so its run history cannot be read here.",
    "no_access": "The access that exists may not read the run history.",
    "unavailable": "The run history could not be read. It may work later.",
    "repository_changed": "The repository at this address is not the one that was enrolled.",
    "old": "The run history was read more than 30 days ago.",
}
RESULT = ("... on CheckRun{name conclusion startedAt completedAt checkSuite{createdAt %s}} "
          "... on StatusContext{context state createdAt}")
QUERY = """query($search:String!,$owner:String!,$name:String!,$branch:String!,$since:GitTimestamp!,$until:GitTimestamp!){
 repository(owner:$owner,name:$name){databaseId isPrivate ref(qualifiedName:$branch){target{... on Commit{
  history(first:10,since:$since,until:$until){nodes{committedDate author{user{login}} statusCheckRollup{
   contexts(first:100){totalCount nodes{__typename @RESULT@}}}}}}}}}
 search(query:$search,type:ISSUE,first:10){issueCount nodes{... on PullRequest{mergedAt headRefName author{login}
  commits(last:5){nodes{commit{statusCheckRollup{contexts(first:100){totalCount nodes{__typename @RESULT@}}}}}}}}}}"""


def _query(workflows):
    # Which workflow a check belongs to needs one more permission than its result does.
    return QUERY.replace("@RESULT@", RESULT % ("workflowRun{event workflow{name}}" if workflows else ""))


def _stamp(value):
    try:
        at = datetime.fromisoformat(value)
        return int(at.timestamp()) if at.tzinfo else None
    except (TypeError, ValueError, OverflowError):
        return None


def _iso(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(at):
    return _iso(at)[:10]


def _minutes(seconds):
    return None if seconds is None else round(seconds / 60, 1)


def _label(group, name):
    return f"{group} / {name}" if group and group != name else str(name)


def _results(commit):
    """Return one row for each check on a commit, and whether the reader got them all."""
    contexts = ((commit or {}).get("statusCheckRollup") or {}).get("contexts") or dict(totalCount=0, nodes=[])
    rows = []
    for node in contexts["nodes"]:
        if node["__typename"] == "StatusContext":
            state = node["state"].lower()
            end = _stamp(node["createdAt"])
            rows.append(dict(check=node["context"], result=None if state in ("pending", "expected") else state,
                             created=end, start=None, end=end, scheduled=False))
            continue
        suite = node.get("checkSuite") or {}
        run = suite.get("workflowRun") or {}
        rows.append(dict(check=_label((run.get("workflow") or {}).get("name"), node["name"]),
                         result=(node["conclusion"] or "").lower() or None, created=_stamp(suite.get("createdAt")),
                         start=_stamp(node["startedAt"]), end=_stamp(node["completedAt"]),
                         scheduled=run.get("event") == "schedule"))
    return rows, contexts["totalCount"] <= len(contexts["nodes"])


def _login(author):
    return ((author or {}).get("user") or author or {}).get("login")


def _week(data, ident, start):
    repository = data["repository"]
    require(repository and repository["databaseId"] == ident, "repository_changed")
    whole, changes, main = True, [], []
    for node in data["search"]["nodes"]:
        merged = _stamp(node.get("mergedAt"))
        if merged is None:
            continue
        commits = [_results(row["commit"]) for row in node["commits"]["nodes"]]
        whole = whole and all(done for _, done in commits)
        changes.append(dict(merged=merged, commits=[rows for rows, _ in commits],
                            hide={x for x in (node.get("headRefName"), _login(node.get("author"))) if x}))
    target = (repository.get("ref") or {}).get("target") or dict(history=dict(nodes=[]))
    for node in target["history"]["nodes"]:
        rows, done = _results(node)
        whole = whole and done
        main.append(dict(at=_stamp(node["committedDate"]), results=rows,
                         hide={x for x in (_login(node.get("author")),) if x}))
    return dict(start=start, merged=data["search"]["issueCount"], changes=changes, main=main, whole=whole, private=repository.get("isPrivate"))


def read(source, ask, rest=None, at=None, spread=map):
    """Read one repository. ask runs a query, and rest reads the few things that only Actions knows.

    The newest weeks come first. When an older one cannot be read, what is there still counts. spread can be the
    map of a thread pool when ask and rest allow it.
    """
    at = at or now()
    owner, name = source["repo"].split("/")
    weeks, missing = [], []

    def week(n):
        start, end = at - WEEK * (n + 1), at - WEEK * n
        search = (f"repo:{source['repo']} is:pr is:merged base:{source['branch']} "
                  f"merged:{_iso(start)}..{_iso(end - 1)} sort:created-desc")
        try:
            data = ask(_query(rest is not None), dict(search=search, owner=owner, name=name, since=_iso(start),
                                                      until=_iso(end - 1), branch="refs/heads/" + source["branch"]))
            return _week(data, source["id"], start)
        except (KeyError, TypeError, AttributeError, ValueError):
            return Error("unavailable")
        except Error as e:
            return e

    for n, found in enumerate(spread(week, range(WEEKS))):
        if isinstance(found, Error):
            if n < 3:
                raise found
            missing.append("older_weeks")
            break
        weeks.append(found)
    scheduled = waits = again = None
    try:
        require(rest, "no_access")
        scheduled = _scheduled(rest, source["branch"])
        runs = _runs(rest, spread)
        waits, again = _waits(runs), _again(runs)
    except (Error, KeyError, TypeError, AttributeError, ValueError):
        missing += [name for name, value in (("scheduled_runs", scheduled), ("machine_wait", waits)) if value is None]
    if not all(week["whole"] for week in weeks):
        missing.append("some_checks")
    _rename(weeks, scheduled, waits)
    found = dict(summarize(weeks, scheduled, waits, at), not_read=missing)
    return found if again is None else dict(found, repeated_steps=again)


def _scheduled(rest, branch):
    rows = rest("/actions/runs?" + "&".join((
        "event=schedule", "status=completed", "exclude_pull_requests=true", "per_page=100",
        "branch=" + re.sub(r"[^A-Za-z0-9._/-]", "", branch))))["workflow_runs"]
    return [dict(check=row["name"], result=row["conclusion"], at=_stamp(row["created_at"])) for row in rows]


def _runs(rest, spread):
    """The jobs of a few recent runs, each with the branch and the person it ran for."""
    runs = rest("/actions/runs?status=success&exclude_pull_requests=true&per_page=10")["workflow_runs"]
    paths = [f"/actions/runs/{int(run['id'])}/attempts/{int(run['run_attempt'])}/jobs?per_page=100" for run in runs]
    return [(page["jobs"], {x for x in (run.get("head_branch"), _login(run.get("actor"))) if x})
            for run, page in zip(runs, spread(rest, paths))]


def _again(runs):
    """Steps that several jobs of one run have under the same name, such as an installation. Whether they really do the
    same is for whoever reads it: parts of one test run have a step of the same name too."""
    found, seen = defaultdict(list), {}
    for jobs, hide in runs:
        steps = defaultdict(list)
        for job in jobs:
            for step in job.get("steps") or ():
                start, end = _stamp(step.get("started_at")), _stamp(step.get("completed_at"))
                name = str(step.get("name"))
                # GitHub adds these to every job.
                if (step.get("conclusion") == "success" and start and end and end > start
                        and not re.match(r"(Set up|Complete) job$|(Initialize|Stop) containers$|(Pre|Post) ", name)):
                    steps[name].append(end - start)
        for name, times in steps.items():
            seen[name] = seen.get(name, hide) & hide
            if len(times) > 1:
                found[name].append(times)
    rows = []
    for name, each in found.items():
        seconds = median(x for times in each for x in times)
        if seconds >= 10 and len(each) * 2 >= sum(any(s.get("name") == name for j in jobs for s in j.get("steps") or ())
                                                  for jobs, _ in runs):
            rows.append(dict(step=_clean(name, seen[name]), jobs=round(median(map(len, each))), minutes_each=_minutes(seconds)))
    return sorted(rows, key=lambda r: (-r["jobs"] * r["minutes_each"], r["step"]))[:FEWER]


def _waits(runs):
    """How long recent jobs waited for a machine once nothing else held them back."""
    found = []
    for jobs, _ in runs:
        for job in jobs:
            created, start, end = (_stamp(job.get(k)) for k in ("created_at", "started_at", "completed_at"))
            times = [t and datetime.fromtimestamp(t, timezone.utc) for t in (created, start, end)]
            if (job.get("conclusion") not in (None, "skipped") and created and start and start >= created
                    and not ci_timing.unassigned(job) and not ci_timing.carried(job.get("run_attempt"), *times)):
                found.append(dict(check=_label(job.get("workflow_name"), job["name"]), wait=start - created))
    require(found, "unavailable")
    return found


def _clean(name, hide=()):
    text = " ".join(str(name).split())
    for word in sorted(hide, key=len, reverse=True):
        text = text.replace(word, "…")
    text = re.sub(r"[^\s@]+@[^\s@]+\.[^\s@]+|(?<!\w)@[\w-]+|#\d+", "…", text)
    if not text.isprintable() or delivery_checks.SECRET.search(text.encode(errors="replace")):
        return "check " + digest(text)[:8]
    return text[:120]


def _rename(weeks, scheduled, waits):
    """Take names of branches, people and changes out of the names of checks.

    A check can be named after the branch or the person it ran for. Such a name is seen only with that branch or
    person. A check that is simply called test keeps its name when a branch is called test too.
    """
    with_, places = {}, [place for week in weeks for place in (*week["changes"], *week["main"])]
    for place in places:
        for row in (row for rows in place.get("commits", [place.get("results")]) for row in rows):
            with_[row["check"]] = with_.get(row["check"], place["hide"]) & place["hide"]

    def clean(name):
        return _clean(name, with_.get(name, ()))

    for place in places:
        for row in (row for rows in place.get("commits", [place.get("results")]) for row in rows):
            row["check"] = clean(row["check"])
        place.pop("hide")
    for row in scheduled or ():
        row["check"] = clean(row["check"])
    for row in waits or ():
        # A name nobody saw on a change could be named after anything.
        row["check"] = clean(row["check"]) if row["check"] in with_ else None


def _wait(results):
    """From the first check on a commit until nothing runs any more. One started again hours later is not a wait."""
    timed = sorted((r["created"] or r["start"], r["end"]) for r in results if r["start"] and r["end"])
    if not timed:
        return None
    first, last = timed[0]
    for start, end in timed:
        if start > last + 300:
            break
        last = max(last, end)
    return last - first


def _kind(name):
    """Parts of one run, or one test on several versions, are one kind of check. Faster parts only help together."""
    return re.sub(r"(?<![A-Za-z\d])\d[\d.]*(?:\s*(?:/|of)\s*\d+)?", "…", name)


def _held(results, until=None):
    """What a commit waited for: how long each kind of check was the only one that ran, and how long nothing ran.

    Only that time is saved when this kind takes no time at all. Beside a longer one it can be as fast as it likes."""
    wait = _wait(results)
    if not wait:
        return None
    first = min(r["created"] or r["start"] for r in results if r["start"] and r["end"])
    end = first + wait if until is None else min(first + wait, until)
    rows = [(_kind(r["check"]), r["start"], min(r["end"], end)) for r in results if r["start"] and r["end"] and r["start"] < end]
    marks = sorted({first, end, *(t for _, *both in rows for t in both if first <= t <= end)})
    alone, half = defaultdict(int), first + (end - first) / 2
    for a, b in zip(marks, marks[1:]):
        on = {kind for kind, start, stop in rows if start <= a and stop >= b}
        if len(on) < 2:
            alone[next(iter(on), None)] += b - a
    spans = {kind: max(e for k, _, e in rows if k == kind) - min(s for k, s, _ in rows if k == kind) for kind in {k for k, *_ in rows}}
    return dict(wait=end - first, alone=alone, spans=spans, late={kind for kind, _, stop in rows if stop > half})


def _holding(commits, names):
    """Sum up the recent commits. One that waited very much longer than usual, as for a person's yes, says nothing here."""
    usual = median(c["wait"] for c in commits)
    commits = [c for c in commits if c["wait"] <= 3 * usual]
    n, rows = len(commits), []
    for kind in {k for c in commits for k in c["spans"]}:
        saves = sum(c["alone"].get(kind, 0) for c in commits) / n
        late = sum(kind in c["late"] for c in commits) / n
        if saves >= 6 or late >= .5:
            members = names[kind]
            rows.append(dict(check=kind if len(members) > 1 else next(iter(members)), parts=len(members), saves_minutes=_minutes(saves),
                             minutes=_minutes(median(c["spans"][kind] for c in commits if kind in c["spans"])),
                             runs_past_half=round(late, 2)))
    rows.sort(key=lambda r: (-r["saves_minutes"], -r["runs_past_half"], -r["minutes"], r["check"]))
    return dict(commits=n, wait_minutes=_minutes(sum(c["wait"] for c in commits) / n), checks=rows[:FEWER],
                nothing_ran_minutes=_minutes(sum(c["alone"].get(None, 0) for c in commits) / n))


def _slower(weeks):
    """Compare the first weeks with the last. A change of less than a minute is noise at this resolution."""
    known = [week for week in weeks if len(week) >= FEW]
    if len(known) < 3:
        return None
    k = 2 if len(known) > 3 else 1
    before, after = (median([x for week in part for x in week]) for part in (known[:k], known[-k:]))
    return (before, after) if after >= 1.5 * before and after - before >= 60 else None


def _machine(rows):
    """Seconds that machines worked on one commit, each job rounded up to a full minute, as they are usually billed. Nothing when
    no job says how long it took: that is not the same as no time."""
    times = [r["end"] - r["start"] for r in rows if not r["scheduled"] and r["start"] and r["end"] and r["end"] >= r["start"]]
    return sum(-(-seconds // 60) * 60 for seconds in times) if times else None


def _machines(commits, main):
    """The machine time of a usual commit, and of the same change once more on the main branch. A check that only moves there
    saves nothing."""
    return median(commits) + (median(main) if main else 0) if commits else None


def _red(rows, at):
    """How long a check has failed without passing once in between, if it still does."""
    rows = sorted((row for row in rows if row[0]), reverse=True)
    streak = list(takewhile(lambda row: row[1], rows))
    if len(streak) >= FEW and at - rows[0][0] <= 2 * WEEK and at - streak[-1][0] >= 2 * DAY:
        return dict(times=len(streak), since=_day(streak[-1][0]), ever_passed=len(streak) < len(rows))
    return None


def _verdict(results):
    """One answer for a check that ran more than once on the same commit. A pass settles it."""
    ran = {r["result"] for r in results} & RAN
    return None if not ran else bool(ran & FAILED) and not ran - FAILED


def _by_check(rows):
    found = defaultdict(list)
    for row in rows:
        if not row["scheduled"]:
            found[row["check"]].append(row)
    return found


def summarize(weeks, scheduled, waits, at):
    weeks = weeks[::-1]
    checks = defaultdict(lambda: dict(ran=0, failed=0, twice=0, merged=0, failing=0, early=0,
                                      times=[[] for _ in weeks]))
    changes, main = [[] for _ in weeks], defaultdict(list)
    held, after, names = [[] for _ in weeks], [[] for _ in weeks], defaultdict(set)
    worked, landed = [[] for _ in weeks], [[] for _ in weeks]
    for n, week in enumerate(weeks):
        for change in week["changes"]:
            for last, rows in enumerate(change["commits"], 1 - len(change["commits"])):
                done = [r for r in rows if not r["scheduled"] and r["result"] in RAN]
                # Nobody waits for what still runs after the merge.
                if found := _held(done, None if last else change["merged"]):
                    held[n].append(found)
                for r in done:
                    names[_kind(r["check"])].add(r["check"])
                if not last and (ends := [r["end"] for r in done if r["end"] and r["end"] <= change["merged"]]):
                    after[n].append(change["merged"] - max(ends))
                for name, results in _by_check(done).items():
                    row = checks[name]
                    row["ran"] += len(results)
                    row["failed"] += sum(r["result"] in FAILED for r in results)
                    row["twice"] += len(results) > 1
                    row["times"][n] += [r["end"] - r["start"] for r in results
                                        if r["start"] and r["end"] and r["end"] >= r["start"]]
                if waited := _wait(done):
                    changes[n].append(waited)
                if (seconds := _machine(rows)) is not None:
                    worked[n].append(seconds)
            for name, results in _by_check(change["commits"][-1] if change["commits"] else ()).items():
                row, merged = checks[name], change["merged"]
                before = [r for r in results if r["result"] is not None and r["end"] and r["end"] <= merged]
                failed = _verdict(before)
                row["merged"] += failed is not None
                row["failing"] += failed is True
                row["early"] += not before and any((r["start"] or merged) < merged for r in results)
        for commit in week["main"]:
            if (seconds := _machine(commit["results"])) is not None:
                landed[n].append(seconds)
            for name, results in _by_check(commit["results"]).items():
                failed = _verdict(results)
                if failed is not None:
                    main[name].append((commit["at"], failed))
    wait = [x for week in changes for x in week]
    usual = median(wait) if wait else None
    recent = [week for week in changes if len(week) >= FEW][-2:]
    now_ = median([x for week in recent for x in week]) if recent else usual
    noticed = []
    if grown := _slower(changes):
        noticed.append(dict(what="slower", check=None, from_minutes=_minutes(grown[0]), to_minutes=_minutes(grown[1])))
    private = weeks[-1]["private"] if weeks else None
    if private and (grown := _slower([[_machines([x], landed[n]) for x in week] for n, week in enumerate(worked)])):
        noticed.append(dict(what="more_machine_time", check=None, from_minutes=_minutes(grown[0]), to_minutes=_minutes(grown[1])))
    machine = defaultdict(list)
    for row in waits or ():
        machine[row["check"]].append(row["wait"])
    nightly = defaultdict(list)
    for row in scheduled or ():
        if row["result"] in RAN:
            nightly[row["check"]].append((row["at"], row["result"] in FAILED))
    result = []
    for name in {*checks, *main, *nightly}:
        row, times = checks[name], [x for week in checks[name]["times"] for x in week]
        if not (row["ran"] or row["merged"] or row["early"] or main.get(name) or nightly.get(name)):
            continue
        item = dict(check=name, ran=row["ran"], failed=row["failed"])
        if times:
            item.update(minutes=_minutes(median(times)), longest_minutes=_minutes(max(times)),
                        minutes_by_week=[_minutes(median(w)) if len(w) >= FEW else None for w in row["times"]])
        if times and usual:
            item["share_of_wait"] = round(min(1, median(times) / usual), 2)
        for field, value in (("ran_twice_on_one_commit", row["twice"]), ("merged_with_a_result", row["merged"]),
                             ("merged_while_failing", row["failing"]), ("merged_before_the_result", row["early"])):
            if value:
                item[field] = value
        if machine.get(name):
            item["machine_wait_minutes"] = _minutes(median(machine[name]))
        grown = _slower(row["times"])
        if grown and grown[1] >= now_ / 2:
            noticed.append(dict(what="slower", check=name, from_minutes=_minutes(grown[0]),
                                to_minutes=_minutes(grown[1])))
        if row["failing"] >= FEW and row["failing"] * 5 >= row["merged"]:
            noticed.append(dict(what="merged_while_failing", check=name, times=row["failing"], of=row["merged"]))
        for where, rows in (("main", main.get(name, ())), ("schedule", nightly.get(name, ()))):
            if red := _red(rows, at):
                item["failing_on_" + where] = red
                noticed.append(dict(what="keeps_failing", check=name, where=where, **red))
        result.append(item)
    seconds = [row["wait"] for row in waits or ()]
    machines = dict(jobs=len(seconds), minutes=_minutes(median(seconds))) if seconds else None
    if len(seconds) >= 10 and now_:
        share = median(seconds) / now_
        if share >= .25 and median(seconds) >= 60:
            noticed.append(dict(what="waiting_for_machines", check=None, minutes=machines["minutes"]))
        elif share < .1 and any(row["what"] == "slower" for row in noticed):
            # Otherwise the first idea is to buy machines.
            noticed.append(dict(what="not_waiting_for_machines", check=None, minutes=machines["minutes"]))
    lately = [n for n, week in enumerate(held) if len(week) >= FEW][-2:] or range(len(weeks))
    lately = [[x for n in lately for x in rows[n]] for rows in (held, after, worked, landed)]
    holding = dict(_holding(lately[0], names), after_checks_minutes=_minutes(median(lately[1])) if lately[1] else None) if lately[0] else None
    named = {row["check"] for row in noticed}
    result.sort(key=lambda r: (r["check"] not in named, -r.get("minutes", 0) * r["ran"], r["check"]))
    noticed.sort(key=lambda r: (NOTICED.index(r["what"]), r["check"] or ""))
    return dict(
        state="read", at=at, noticed=noticed[:CHECKS], enough=sum(len(week) >= FEW for week in changes) >= 3,
        wait_minutes=_minutes(usual), private=private, machine_minutes=_minutes(_machines(lately[2], lately[3])), machine_wait=machines, waiting_for=holding, checks=result[:CHECKS],
        checks_left_out=max(0, len(result) - CHECKS),
        weeks=[dict(start=_day(week["start"]), merged=week["merged"], read=len(week["changes"]),
                    wait_minutes=_minutes(median(times)) if len(times) >= FEW else None,
                    machine_minutes=_minutes(_machines(work, main_)) if len(work) >= FEW else None)
               for week, times, work, main_ in zip(weeks, changes, worked, landed)])


def sources(p):
    """Every repository of the project with its enrolled GitHub source, or None."""
    known = p.get("dependencies", {}).get("sources", {})
    result = {}
    for name in sorted(p["mirrors"]):
        row = known.get(name, {})
        good = (isinstance(row.get("repo"), str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9_.-]+", row["repo"])
                and type(row.get("id")) is int and isinstance(row.get("branch"), str))
        result[name] = {k: row[k] for k in ("repo", "id", "branch")} if good else None
    return result


def unreadable(reason, **at):
    return dict(state="unreadable", reason=reason if reason in WHY else "unavailable", **at)


def gather(p, access, spread=map):
    """Read every repository that access allows. access returns the two readers for one, or raises why not."""
    rows = {}
    for name, source in sources(p).items():
        try:
            require(source, "not_on_github")
            rows[name] = read(source, *access(name), spread=spread)
        except Error as e:
            rows[name] = unreadable(e.code, at=now())
    return rows


def _apps(c, p):
    return {app["repo"]: app for app in c.all("github_app")
            if app["project"] == p["id"] and app["enabled"] and "checks" in app["actions"]}


def _own(c, p):
    """Read with the access this project's GitHub App already has. Nothing here asks for more."""
    import github_app

    apps = _apps(c, p)

    def access(name):
        require(name in apps, "never_read")
        app = apps[name]
        actions = app["github"]["permissions"].get("actions") in ("read", "write")

        def reach(call, *args):
            try:
                return call(c, app, *args)
            except Error as e:
                raise Error("no_access" if e.code in ("http_401", "http_403", "http_404", "github_denied",
                                                      "github_permissions") else "unavailable") from None

        def ask(query, variables):
            reply = reach(github_app.graphql, query, variables, dict.fromkeys(
                ("checks", "contents", "pull_requests", "statuses"), "read"))
            # Issuing a credential writes an event. Do not hold the database while GitHub answers the next one.
            c.commit()
            return answer(reply)

        def rest(path):
            return reach(github_app.api, "GET", path, dict(actions="read"))

        return ask, rest if actions else None

    return access


def answer(reply):
    """A partial reply would look like a quiet week."""
    errors = reply.get("errors") if isinstance(reply, dict) else True
    if errors:
        kinds = {e.get("type") for e in errors if isinstance(e, dict)} if isinstance(errors, list) else set()
        raise Error("no_access" if kinds & {"NOT_FOUND", "FORBIDDEN", "INSUFFICIENT_SCOPES"} else "unavailable")
    require(isinstance(reply.get("data"), dict), "unavailable")
    return reply["data"]


def _plain(value, depth=0):
    """What an operator's reader sends has the shape of a summary: plain, short and without credentials."""
    if isinstance(value, dict):
        return depth < 6 and all(isinstance(k, str) and re.fullmatch("[a-z_]{1,40}", k) and _plain(v, depth + 1)
                                 for k, v in value.items())
    if isinstance(value, list):
        return depth < 6 and all(_plain(v, depth + 1) for v in value)
    if isinstance(value, str):
        return len(value) <= 120 and value.isprintable() and not delivery_checks.SECRET.search(value.encode())
    return value is None or type(value) in (bool, int) or type(value) is float and 0 <= value < 1e9


def _checked(p, rows):
    require(isinstance(rows, dict) and rows and set(rows) <= set(p["mirrors"]), "invalid_check_history")
    for row in rows.values():
        require(isinstance(row, dict) and _plain(row) and type(row.get("at")) is int and 0 < row["at"] <= now() + 30
                and row.get("state") in ("read", "unreadable"), "invalid_check_history")
        if row["state"] == "unreadable":
            require(set(row) == {"state", "at", "reason"} and row["reason"] in WHY, "invalid_check_history")
        else:
            require(all(isinstance(row.get(k), list) and all(isinstance(v, dict) for v in row[k])
                        for k in ("noticed", "checks", "weeks"))
                    and all(v.get("what") in NOTICED for v in row["noticed"]), "invalid_check_history")
    require(len(json.dumps(rows)) <= LIMIT * len(rows), "invalid_check_history")
    return rows


def _gist(record):
    """What would make another look at the same source worthwhile."""
    return {name: [row["state"], sorted({(v["what"], v.get("check") or "") for v in row.get("noticed", ())})]
            for name, row in record.get("repositories", {}).items()}


def save(c, p, rows):
    import guardrail_look

    before = c.get(KIND, p["id"], {})
    kept = {name: row for name, row in before.get("repositories", {}).items() if name in p["mirrors"]}
    for name, row in rows.items():
        old = kept.get(name, {})
        # One failed read does not make a good one from last week worthless.
        if row["state"] == "read" or old.get("state") != "read" or now() - old["at"] >= KEEP:
            kept[name] = row
    saved = c.put(KIND, p["id"], dict(project=p["id"], tried=now(), repositories=kept))
    if _gist(before) != _gist(saved):
        guardrail_look.again(c, p["id"], RESULTS)
    return saved


def handle(c, p, a):
    """Record what an operator's reader found, or read it with the project's own GitHub access."""
    require({"project"} <= set(a) <= {"project", "repositories"}, "invalid_check_history")
    rows = _checked(p, a["repositories"]) if "repositories" in a else gather(p, _own(c, p))
    save(c, p, rows)
    return status(c, p)


def refresh(c, p):
    """Read again before an examination, at most once a day. The examination goes on whatever happens here."""
    if _apps(c, p) and now() - c.get(KIND, p["id"], {}).get("tried", 0) >= DAY:
        save(c, p, gather(p, _own(c, p)))
        c.commit()


def current(c, p):
    """What still counts for each repository. Old or absent history is unreadable, never fine."""
    known, rows = c.get(KIND, p["id"], {}).get("repositories", {}), {}
    for name, source in sources(p).items():
        row = known.get(name) or unreadable("never_read" if source else "not_on_github")
        rows[name] = unreadable("old", at=row["at"]) if row["state"] == "read" and now() - row["at"] >= KEEP else row
    return {name: dict(row, why=WHY[row["reason"]]) if "reason" in row else row for name, row in rows.items()}


def status(c, p):
    """For the report: what was read, when, and what stood out."""
    shown = ("state", "at", "why", "enough", "wait_minutes", "private", "machine_minutes", "machine_wait", "waiting_for", "noticed", "not_read")
    return {name: {k: row[k] for k in shown if row.get(k) is not None} for name, row in current(c, p).items()}


def folder(c, p):
    """For an examination: the whole summary, and the evidence it stands for when an answer cites it."""
    rows = current(c, p)
    dates = [row["at"] for row in rows.values() if row["state"] == "read"]
    page = dict(repositories=rows)
    if not dates:
        return page, None
    ref = HISTORY + digest([p["id"], rows])[:16]
    return dict(page, ref=ref), dict(kind="run", ref=ref, at=min(dates), until=min(dates) + KEEP, caught="nothing")
