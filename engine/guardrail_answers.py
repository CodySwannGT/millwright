"""What covers each need on a project, who says so and whether anyone has seen it work.

An agent examines the project and records an answer. The controller checks the
cited evidence again on every read and adds what it enforces itself. It never
infers an answer from a tool name, and no answer changes policy or readiness.
"""
from collections import Counter, defaultdict
import json
import re
import subprocess

from core import Error, canonical, digest, now, require, safe
import delivery_checks
import guardrail_corrections as corrections
import guardrail_outcome as outcome
from guardrail_questions import AREAS, CONTROLS, EFFECTS, HISTORY, LEADS, MOMENTS, QUESTIONS, RESULTS, RISKS, RULES
import host_settings
import quality_inventory

KIND = "guardrail_answer"
STATES = ("covered", "partial", "missing", "unknown", "not_needed")
IMPORTANCE = ("high", "medium", "low")
# Seen by the factory, seen and reported by someone, written in the source, or only said.
GRADES = ("verified", "observed", "declared", "stated")
ITEMS = 8
STEPS = ("refresh", "recheck", "approve", "choose", "offer", "ask", "look", "wait")
OWNERS = dict(approve="human", choose="human", ask="human", wait="none")
PEOPLE = ("human", "agent", "unknown")
CLOSED = ("cancelled", "rejected", "superseded")
UNREADABLE = (Error, OSError, ValueError, subprocess.TimeoutExpired)
YEAR = 400 * 86400
FILE = 1 << 20
CUSTOM = 64


def _text(value, limit, code="invalid_answer", name="A text here"):
    require(isinstance(value, str) and value.strip() == value and 0 < len(value) <= limit
            and value.isprintable() and not delivery_checks.SECRET.search(value.encode()), code,
            f"{name} takes 1 to {limit} characters on one line, without a credential.")
    return value


def key(project, question):
    return digest([project, question])


def _pins(p):
    from delivery import git

    pins = {}
    for name, root in p["mirrors"].items():
        try:
            pins[name] = git(root, "rev-parse", "--verify", "refs/heads/" + p["branch"])
        except UNREADABLE:
            continue
    return pins


def _lines(p, pins, cited):
    """Read only the cited blobs at the pinned commit. A link or private file is never evidence.

    A damaged file makes its own citations unavailable and leaves the rest of the report readable.
    """
    found, unreadable = {}, set()
    for repo in sorted({repo for repo, _ in cited}):
        paths = sorted(path for name, path in cited if name == repo)
        if repo not in pins:
            unreadable.update((repo, path) for path in paths)
            continue
        try:
            found.update(_blobs(p, pins, repo, paths))
        except UNREADABLE:
            for path in paths:
                try:
                    found.update(_blobs(p, pins, repo, [path]))
                except UNREADABLE:
                    unreadable.add((repo, path))
    return found, unreadable


def _blobs(p, pins, repo, paths):
    from delivery import git

    found = {}
    rows = git(p["mirrors"][repo], "ls-tree", "-zl", pins[repo], "--", *paths, binary=True)
    blobs = []
    for row in rows.split(b"\0")[:-1]:
        meta, path = row.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        if mode in (b"100644", b"100755") and kind == b"blob" and int(size) <= FILE:
            blobs.append((path.decode(), oid, int(size)))
    data = git(p["mirrors"][repo], "cat-file", "--batch", binary=True,
               data=b"".join(oid + b"\n" for _, oid, _ in blobs)) if blobs else b""
    start = 0
    for path, oid, size in blobs:
        start += len(oid + b" blob " + str(size).encode() + b"\n")
        body = data[start:start + size]
        if b"\0" not in body:
            found[repo, path] = _rows(body)
        start += size + 1
    return found


def _rows(body):
    """Pair each line with a digest of the line and the less-indented lines that enclose it.

    The same command in another job is a different line. Moving or reindenting a block is not.
    """
    rows, above = [], []
    for raw in body.splitlines():
        line = raw.strip()
        if not line:
            rows.append((line, ""))
            continue
        wide = raw.expandtabs()
        indent = len(wide) - len(wide.lstrip())
        table = indent == 0 and re.fullmatch(rb"\[[^\[\]]+\]|\[\[[^\[\]]+\]\]", line)
        while above and above[-1][0] >= (-1 if table else indent):
            above.pop()
        mark = digest((above[-1][1] if above else "").encode() + b"\n" + line)
        rows.append((line, mark))
        if re.search(rb"\w", line) and not line.startswith((b"#", b"//")):
            # A TOML or INI heading encloses the lines after it without indenting them.
            above.append((-1 if table else indent, mark))
    return rows


def _registered(p):
    import assurance
    import quality

    policy = p["policy"]
    return (assurance.local_checks(policy).keys()
            | {row["id"] for row in policy.get("remote_checks", []) if isinstance(row, dict) and "id" in row}
            | quality._owners(policy.get("quality", {})).keys())


def _survivors(c, p, names):
    """Which of these checks missed a planted fault that no later measurement has caught, on any revision.

    A later commit ends the credit for a pass. It does not repair a check that missed.
    Each case answers for itself, so one case passing cannot excuse another. Renaming a check or
    taking it out of the policy does not repair it either.
    """
    import assurance

    specs, scope = assurance.local_checks(p["policy"]), (p["id"],)
    kept = "FROM records WHERE kind='check_baseline' AND json_extract(data,'$.project')=?"
    result = """(instr(data,'"survived"') OR instr(data,'"detected"'))"""
    recent = [row[0] for row in c.db.execute(f"SELECT id {kept} AND {result} ORDER BY rowid DESC LIMIT 24",
                                             scope)] if names else []
    loaded, results = {}, {name: {} for name in names}
    required = {name: set(specs.get(name, {}).get("cases", [])) for name in names}
    open_ = {name for name in sorted(names)
             if not _measured(c, recent, name, required[name], results[name], loaded)}
    # Recent runs may not have measured a check, so its last results can be further back. Only a miss matters there.
    owed = set()
    for row in c.db.execute(f"""SELECT data {kept} AND instr(data,'"survived"')""", scope) if open_ else ():
        owed |= {name for name in open_ - owed if json.dumps(name) in row[0]}
        if owed == open_:
            break
    for name in sorted(owed):
        older = [row[0] for row in c.db.execute(f"""SELECT id {kept} AND instr(data,?) ORDER BY rowid DESC LIMIT 200""",
                                                (*scope, json.dumps(name)))]
        _measured(c, [i for i in older if i not in recent], name, required[name], results[name], loaded)
    # A renamed or removed case has yet to prove anything. Until it does, the earlier miss stands.
    return {name for name, known in results.items() if "survived" in (
        [known.get(case) for case in required[name]] if required[name] and required[name] <= known.keys()
        else known.values())}


def _measured(c, baselines, name, required, known, loaded):
    """Collect each case's latest result, newest first. Say when nothing older could still matter."""
    import delivery_cases

    for key_ in baselines:
        baseline = loaded.get(key_) or loaded.setdefault(key_, c.need("check_baseline", key_))
        test = delivery_cases.single(baseline, name)
        if not test or test.get("cached"):
            continue
        try:
            measured = set(test.get("expected", []))
            seen = delivery_cases.observe(baseline, dict(check=name, cases=sorted(required | measured)))
        except (Error, KeyError, TypeError, ValueError):
            continue
        for item in seen:
            if item["mutation"] in ("survived", "detected"):
                known.setdefault(item["case"], item["mutation"])
        if required and required <= known.keys():
            return True
        if measured and all(i["mutation"] == "detected" for i in seen if i["case"] in measured):
            # Every case caught its fault here, so nothing older is still owed.
            return True
    return False


def _private(path):
    return delivery_checks.PRIVATE.search(path) or quality_inventory._PRIVATE.search(path)


def _citable(p, item):
    """Refuse a place that can never be evidence, before anything is read from it."""
    path = _text(item.get("path"), 400, "invalid_evidence")
    require(isinstance(item.get("repo"), str) and item["repo"] in p["mirrors"]
            and type(item.get("line")) is int and item["line"] > 0
            and not path.startswith("/") and not set(path.split("/")) & {"", ".", "..", ".git"},
            "invalid_evidence")
    require(not _private(path)
            and item["repo"] + "/" + path not in p["policy"].get("omit_private", {}), "private_file")


# What each kind of evidence has besides its kind.
KEEPS = "Show that no check which ran before a release was removed, runs later or runs less often"
EVIDENCE = dict(source={"repo", "path", "line", "revision"}, check={"id"},
                run={"ref", "at", "until", "caught"}, statement={"from", "note", "at", "until"},
                host={"repo", "setting", "value"})


def _runs(value):
    """When something cited here runs, and whether it stops the work. What nobody could tell is left out."""
    require(isinstance(value, dict) and {"when"} <= set(value) <= {"when", "stops", "skippable", "every_days"}
            and isinstance(value["when"], list) and value["when"] and all(isinstance(w, str) for w in value["when"])
            and len(set(value["when"])) == len(value["when"]) and set(value["when"]) <= set(MOMENTS)
            and all(type(value.get(k, True)) is bool for k in ("stops", "skippable")),
            "invalid_runs", "runs has when, a list from " + ", ".join(MOMENTS) + ", and may have stops and skippable.")
    require("every_days" not in value or "schedule" in value["when"] and type(value["every_days"]) is int
            and 0 < value["every_days"] <= YEAR // 86400, "invalid_runs", "every_days goes with schedule, 1 to 400.")


def _evidence(c, p, pins, items):
    """Validate new evidence. Keep a digest of a cited line, never its text."""
    require(isinstance(items, list) and len(items) <= ITEMS, "invalid_evidence", f"Give at most {ITEMS} items.")
    for item in items:
        require(isinstance(item, dict) and isinstance(item.get("kind"), str) and item["kind"] in EVIDENCE, "invalid_evidence",
                "kind is one of " + ", ".join(EVIDENCE) + ".")
        require(set(item) - {"runs"} == EVIDENCE[item["kind"]] | {"kind"}, "invalid_evidence",
                item["kind"] + " takes " + ", ".join(sorted(EVIDENCE[item["kind"]])) + ".")
        if "runs" in item:
            _runs(item["runs"])
        kind = item["kind"]
        if kind == "source":
            _citable(p, item)
            require(item["revision"] == pins.get(item["repo"]), "stale_source", item["repo"])
        elif kind == "check":
            _text(item["id"], 200, "invalid_evidence")
        elif kind != "host":
            require(all(type(item[k]) is int for k in ("at", "until"))
                    and 0 < item["at"] <= now() + 30 and now() < item["until"] <= item["at"] + YEAR,
                    "invalid_evidence_dates",
                    "at is when it happened. until is still ahead and at most 400 days after at.")
            if kind == "run":
                ref = _text(item["ref"], 300, "invalid_evidence")
                require(not re.search(r"[\s@?#]", ref) and item["caught"] in ("planted", "real", "nothing"),
                        "invalid_evidence",
                        "ref has no spaces, @, ? or #. caught is planted, real or nothing.")
            else:
                _text(item["note"], 300, "invalid_evidence")
                require(item["from"] in ("client", "vendor"), "invalid_evidence")
    require(len(set(map(canonical, items))) == len(items), "duplicate_evidence")
    lines, _ = _lines(p, pins, {(i["repo"], i["path"]) for i in items if i["kind"] == "source"})
    missed = _survivors(c, p, {i["id"] for i in items if i["kind"] == "check"})
    settings = host_settings.current(c, p) if any(i["kind"] == "host" for i in items) else {}
    result = []
    for item in items:
        if item["kind"] == "source":
            rows = lines.get((item["repo"], item["path"]), [])
            require(item["line"] <= len(rows), "evidence_missing", f"{item['path']} has no line {item['line']}.")
            line, mark = rows[item["line"] - 1]
            # Braces and separators repeat everywhere and cannot show that a control is present.
            require(len(re.findall(r"\w", line.decode("utf-8", "replace"))) >= 3, "weak_evidence", item["path"])
            require(not delivery_checks.SECRET.search(line), "private_file")
            item = dict(item, mark=mark, copies=sum(row[1] == mark for row in rows))
        elif item["kind"] == "check":
            require(item["id"] in _registered(p), "evidence_missing", item["id"])
            # A miss the author already knew about is part of the answer, not news.
            item = dict(item, missed=item["id"] in missed)
        elif item["kind"] == "host":
            item = host_settings.cite(settings, item)
        result.append(item)
    return result


def _observe(item, pins, lines, registered, controls, missed, settings):
    """Return what the same citation supports now."""
    kind = item["kind"]
    status, grade = "holds", "declared"
    public = {k: v for k, v in item.items() if k not in ("mark", "copies", "missed")}
    if kind == "source":
        found, unreadable = lines
        matches = found.get((item["repo"], item["path"]), {}).get(item["mark"], [])
        if (item["repo"], item["path"]) in unreadable:
            status = "unavailable"
        # Losing one of several identical lines could mean losing the one that was cited.
        elif len(matches) < item["copies"]:
            status = "gone"
        else:
            public.update(line=min(matches, key=lambda no: abs(no - item["line"])), revision=pins[item["repo"]])
    elif kind == "check":
        rows = controls.get(item["id"], []) + controls.get(digest(item["id"]), [])
        if item["id"] not in registered:
            status = "gone"
        elif item["id"] in missed:
            public["missed"] = "known" if item["missed"] else "new"
        elif any(row["control"] == "paired" and row["authority"] == "blocking" and row.get("repositories", True)
                 for row in rows):
            grade = "verified"
    elif kind == "host":
        status, public = host_settings.observe(settings, item)
    else:
        grade = "stated" if kind == "statement" else "declared" if item["caught"] == "nothing" else "observed"
        if now() >= item["until"]:
            status = "expired"
    return dict(public, status=status, grade=grade)


def _factory(c, p, verified):
    """Protections the factory applies by itself. They cover only changes it delivers."""
    import code_review

    found = defaultdict(list)

    def add(question, ident, grade, scope, **data):
        found[question].append(dict(kind="factory", id=ident, status="holds", grade=grade, scope=scope, **data))

    own = dict(when=["merge"], stops=True, skippable=False)
    # Exercise the real scan. Build the sample so this source never contains a key-shaped value.
    planted, clean = (delivery_checks.scan({"sample.txt": (0o644, raw)}, {})["findings"]
                      for raw in (b"AK" + b"IA" + b"A" * 16, b"nothing here"))
    if [row["rule"] for row in planted] == ["credentials"] and not clean:
        add("secrets.new", "credential_scan", "verified",
            "Common key formats and private file names on every change the factory delivers", runs=own)
    try:
        bound = code_review.policy(p["policy"]) and code_review.binding(c, p)
    except Error:
        bound = None
    if bound:
        caught = c.db.execute(
            """SELECT 1 FROM records WHERE kind='code_review' AND json_extract(data,'$.project')=?
               AND json_extract(data,'$.data.verdict')='changes_requested' AND json_extract(data,'$.data.provider')=?
               AND json_extract(data,'$.updated')>? LIMIT 1""",
            (p["id"], bound["environment"], now() - YEAR)).fetchone()
        add("review.independent", "signed_review", "verified" if caught else "declared",
            "A separate signed review of every change the factory delivers", reviewer=bound["environment"], runs=own)
    undone = [row["updated"] for row in c.all("incident") if row["project"] == p["id"] and row.get("restored")]
    if undone and now() - max(undone) < YEAR:
        add("shipping.undo", "restored_release", "verified", "A release the factory withdrew and replaced",
            at=max(undone))
    import intake

    try:
        tried = intake.ready(c, p)
    except UNREADABLE:
        tried = None
    if tried:
        add("context.newcomer", "fresh_sessions", "verified",
            "New sessions redid finished work without a wrong guess", round=tried["number"], at=tried["began"])
    groups = defaultdict(set)
    for prop, row in verified:
        question = RULES.get(row["rule"]) or CONTROLS.get(prop)
        if (question and row["control"] == "paired" and row["authority"] == "blocking"
                and row.get("repositories", True)):
            groups[question, row["tool"]].add(row["rule"])
    for (question, tool), rules in sorted(groups.items()):
        add(question, tool, "verified", "Registered checks that caught a planted fault"
            if tool == "registered_check" else "Built-in rules that block new findings", controls=len(rules))
    return found


def _leads(question, tools, hosted):
    """Point at what the scan noticed and what the host enforces. An empty list never means the need is unmet."""
    return [dict(property=prop, tools=sorted(tools[prop])) for prop in LEADS.get(question, ()) if tools.get(prop)] + [
        dict(property=name, repositories=sorted(repos)) for name, repos in sorted(hosted.get(question, {}).items())]


def _signals(leads):
    return sorted(row["property"] + ":" + name for row in leads for name in row.get("tools") or row["repositories"])


def _tools(records):
    tools = defaultdict(set)
    for row in records.values():
        for prop, names in row["tools"].items():
            tools[prop].update(names)
    return tools


def _exposed(area, risks, since):
    """Whether the project took on a risk that bears on this area after the given time."""
    return any(area in RISKS[risk] for risk in set(risks) - set(since))


def _settle(record, items, factory, leads, risks, current, joined=()):
    """Reduce the recorded answer to what the evidence still supports."""
    state = record["state"] if record else "unknown"
    reason = "recorded" if record else "not_examined"
    recheck = None
    held = [row for row in items if row["status"] == "holds"]
    lost = next((row["status"] for row in items if row["status"] != "holds"), None)
    missed = {row["missed"] for row in held if row.get("missed")}
    if lost:
        recheck = "evidence_" + lost
        if state in ("covered", "partial", "not_needed") and not held:
            state = "unknown"
        elif state == "covered":
            state = "partial"
    elif missed:
        recheck = "missed_fault" if "new" in missed else None
        if state == "covered":
            state, reason = "partial", "missed_fault"
    if record and not recheck and set(joined) - record.get("pins", {}).keys():
        # Nobody has asked this about the repository that came later. What holds for the others still does.
        recheck = "new_repository"
        if state == "covered":
            state = "partial"
    if factory and state in ("unknown", "missing"):
        state = "partial"
        reason = "factory_only"
    if record and not recheck and current:
        if set(_signals(leads)) - set(record["signals"]):
            recheck = "new_signal"
        choice = record.get("choice", {})
        declined = choice.get("option") == "none"
        if (not recheck and (declined or state == "not_needed" or record["importance"] == "low")
                and _exposed(record["area"], risks, choice["risks"] if declined else record["risks"])):
            recheck = "new_risk"
    return state, recheck or reason, recheck


def _step(record, state, recheck, ticket):
    """The next step for one question. A quiet gap stays visible without asking for work."""
    if recheck:
        return "recheck"
    if not record:
        return "look"
    choice = record.get("choice")
    if ticket and ticket["state"] == "completed":
        return "recheck"
    if state == "unknown" or (state == "partial" and record["state"] == "unknown"):
        return "ask" if record.get("ask_client") else "look"
    if state not in ("missing", "partial") or (choice and choice["option"] == "none"):
        return None
    if ticket and ticket["state"] not in CLOSED:
        return "wait" if ticket.get("authorized") else "approve"
    if record["importance"] == "low":
        return None
    return "choose" if record.get("options") else "offer"


def stored(c, p, name):
    return corrections.recall(c, c.get(KIND, key(p["id"], name)))


def view(c, p, index, records, verified, risks):
    pins = _pins(p)
    everyone = [corrections.recall(c, r) for r in c.all(KIND)]
    rows = {r["question"]: r for r in everyone if r["project"] == p["id"]}
    known = corrections.terms(everyone, p["id"])
    replaced = {r["replaces"] for r in rows.values() if r.get("replaces")}
    cited = {(i["repo"], i["path"]) for r in rows.values() for i in r["evidence"] if i["kind"] == "source"}
    found, unreadable = _lines(p, pins, cited)
    lines = {name: _places(rows) for name, rows in found.items()}, unreadable
    checks, registered = corrections.cited(*rows.values()), _registered(p)
    missed = _survivors(c, p, checks)
    controls = defaultdict(list)
    for _, row in verified:
        controls[row["rule"]].append(row)
    factory, tools = _factory(c, p, verified), _tools(records)
    settings = host_settings.current(c, p)
    hosted = host_settings.leads(settings)
    current = index in ("current", "partial")
    areas, steps = {}, []
    for area, (ask, _) in AREAS.items():
        names = [q for q, spec in QUESTIONS.items() if spec["area"] == area and q not in replaced]
        names += sorted(q for q, r in rows.items() if r["area"] == area and q not in QUESTIONS)
        questions = []
        for name in names:
            record = rows.get(name)
            source = corrections.subject(name, record)
            items = [_observe(i, pins, lines, registered, controls, missed, settings) for i in (record or {}).get("evidence", [])]
            own = factory.get(source, [])
            measured = outcome.rows(c, p, record) if record and source == outcome.QUESTION else []
            leads = _leads(source, tools, hosted)
            state, reason, recheck = _settle(record, items, own, leads, risks, current,
                                             p.get("joined", {}).keys() & pins.keys())
            if measured and state != "not_needed":
                state, reason = outcome.settle(state, measured)
            own = [*own, *measured]
            found_, standing, said, checked = state, None, None, True
            if record:
                state, standing, said, checked = corrections.weigh(
                    record, rows.get(record.get("replaces")), items, state, own, missed,
                    lambda since: current and _exposed(area, risks, since))
            choice = (record or {}).get("choice")
            ticket = c.get("ticket", choice["ticket"]) if choice and choice.get("ticket") else None
            # mission.status already says what an objective needs. Asking here as well would be the same work twice.
            step = _step(record, state, recheck, ticket) if not measured or ticket else None
            if step == "recheck" and not recheck:
                reason = "work_finished"
            todo = [step] if step else []
            # An open ticket needs an answer from a person even after the gap changed.
            if step != "approve" and _open(c, choice or {}) and not ticket.get("authorized"):
                todo.append("approve")
            if standing not in (None, "agrees", "limited", "unsupported"):
                reason = "person_" + (standing if standing in corrections.ASK else "said")
            todo = corrections.steps(standing, checked, todo)
            evidence = [*items, *own]
            # The factory's own partial cover cannot prove a wider claim that somebody only stated.
            proof = items if state == "covered" else evidence
            question = dict(
                # An answer stands under the words it was given to.
                id=name, ask=(record or {}).get("ask") or QUESTIONS[name]["ask"],
                state=state, reason=reason, next=todo[0] if todo else None, evidence=evidence, leads=leads,
                when=_when(evidence),
                # What a person said is not proof, whatever else the agent saw working.
                seen_working=state == found_ and any(
                    r["status"] == "holds" and r["grade"] in GRADES[:2] for r in [*proof, *measured]),
                revision=record["rev"] if record else 0)
            if record:
                question.update({k: record[k] for k in ("why", "importance", "respondent_kind", "options", "ask_client",
                                                        "replaces", "choice") if record.get(k) is not None},
                                recorded=record["state"], at=record["updated"])
                if said:
                    question["said"] = dict(said, standing=standing)
            else:
                question["examples"] = QUESTIONS[name]["examples"]
            if known.get(source):
                question["look_for"] = known[source]
            questions.append(question)
            for step in todo:
                steps.append(dict(do=step, area=area, question=name, why=reason if record else "not_examined",
                                  importance=record["importance"] if record else "medium",
                                  owner=OWNERS.get(step, "agent"), examined=bool(record),
                                  **(dict(ticket=ticket["id"]) if step in ("approve", "wait") else {})))
        areas[area] = dict(ask=ask, state=_roll([q["state"] for q in questions]),
                           counts=dict(Counter(q["state"] for q in questions)), questions=questions)
    return areas, _next(index, steps, risks)


def _when(evidence):
    """When the safeguards that still hold run, earliest first. Empty means that nobody wrote it down."""
    found = {w for row in evidence if row["status"] == "holds" for w in row.get("runs", {}).get("when", ())}
    return [w for w in MOMENTS if w in found]


def _roll(states):
    live = [s for s in states if s != "not_needed"]
    if not live:
        return "not_needed"
    if len(set(live)) == 1:
        return live[0]
    # One known gap says little while other questions are open.
    return "partial" if {"covered", "partial"} & set(live) else "unknown"


def _next(index, steps, risks):
    """Order the work. Group a first look by area so an unexamined project stays readable."""
    exposed = {area for risk in risks for area in RISKS[risk]}
    looks, result = {}, []
    for row in steps:
        if not row.pop("examined"):
            group = looks.setdefault(row["area"], dict({k: v for k, v in row.items() if k != "question"}, questions=[]))
            group["questions"].append(row["question"])
        else:
            result.append({k: v for k, v in row.items() if k != "question"} | dict(questions=[row["question"]]))
    result += looks.values()
    if index not in ("current", "partial"):
        result.append(dict(do="refresh", area=None, questions=[], why="index_" + index, importance="high",
                           owner="agent"))
    order = list(AREAS)
    return sorted(result, key=lambda r: (STEPS.index(r["do"]), IMPORTANCE.index(r["importance"]),
                                         r["area"] not in exposed, order.index(r["area"]) if r["area"] else -1))


def _places(rows):
    """Index a file once, however many citations point into it."""
    places = defaultdict(list)
    for no, (_, mark) in enumerate(rows, 1):
        places[mark].append(no)
    return places


def _options(p, items, about):
    require(isinstance(items, list) and 1 <= len(items) <= 5, "invalid_options")
    for item in items:
        require(about not in RESULTS or isinstance(item, dict) and item.get("effect") in tuple(EFFECTS), "invalid_options",
                "effect says what happens to the checks before a release: " + ", ".join(EFFECTS) + ".")
        more = ({"effect"} if about in RESULTS else
                {"measure"} if about == outcome.QUESTION and isinstance(item, dict) and "measure" in item else set())
        require(isinstance(item, dict) and set(item) == {"id", "title", "tradeoffs", "spending"} | more
                and item["spending"] in ("none", "required", "unknown") and safe(item["id"]) != "none",
                "invalid_options", "An option has id, title, tradeoffs and spending (none, required or unknown)"
                + "".join(f", and {name}" for name in sorted(more)) + ". Its id is not none.")
        for field, limit in (("title", 120), ("tradeoffs", 600)):
            _text(item[field], limit, "invalid_options", field)
        if "measure" in more:
            outcome.check(p, item, _text)
    require(len({item["id"] for item in items}) == len(items), "invalid_options")
    return items


def _open(c, choice):
    ticket = c.get("ticket", choice["ticket"]) if choice.get("ticket") else None
    return bool(ticket) and ticket["state"] not in (*CLOSED, "completed")


def _replacing(c, p, name, besides=None):
    return any(r["project"] == p["id"] and r.get("replaces") == name and r["question"] != besides
               for r in c.all(KIND))


def _decision(c, area, state, risks, *records):
    """Keep what the client decided. Looking again must not reopen it or start the same work twice."""
    choices = [r["choice"] for r in records if r and r.get("choice")]
    live = {choice["ticket"]: choice for choice in choices if _open(c, choice)}
    require(len(live) < 2, "choice_in_progress")
    declined = [choice for choice in choices
                if choice["option"] == "none" and not _exposed(area, risks, choice["risks"])]
    # Once a need is covered, losing that cover later is a new gap. So is one that now carries a new risk.
    return next(iter(live.values()), None) or (declined[0] if declined and state != "covered" else None)


def assess(c, p, a, context, shown=None, repos=None):
    """Record one answer. Evidence must hold now. The result grants no authority.

    `shown` holds the host's settings as the agent saw them. One that was switched on since then is news to it.
    `repos` names the repositories it was given. The answer says nothing about one that joined the project meanwhile.
    """
    require(set(a) <= {"project", "question", "state", "why", "ask", "replaces", "importance", "evidence", "options",
                       "ask_client", "respondent_kind", "expected", "objectives"} and {"question", "state", "why"} <= set(a),
            "invalid_answer")
    name = a["question"]
    require(isinstance(name, str) and re.fullmatch(r"[a-z]+\.[a-z][a-z0-9-]{0,47}", name), "invalid_question")
    area = name.partition(".")[0]
    require(area in AREAS, "unknown_area", area)
    state = a["state"]
    prior = stored(c, p, name)
    importance = a.get("importance", (prior or {}).get("importance", "medium"))
    require(state in STATES and importance in IMPORTANCE and a.get("respondent_kind", "unknown") in PEOPLE
            and type(a.get("expected", 0)) is int, "invalid_answer")
    ask = starter = None
    starting = corrections.starting(name, prior)
    if starting:
        require(not {"ask", "replaces"} & set(a), "fixed_question")
        require(not _replacing(c, p, name), "question_replaced")
        # An older version that does not have this question needs its text to show the report at all.
        ask = QUESTIONS[name]["ask"]
    else:
        ask = _text(a.get("ask", (prior or {}).get("ask")), 200, "question_text_required")
        require(ask.endswith("?"), "question_text_required")
        starter = a["replaces"] if "replaces" in a else (prior or {}).get("replaces")
        require(starter is None or isinstance(starter, str) and QUESTIONS.get(starter, {}).get("area") == area
                and corrections.starting(starter, stored(c, p, starter)),
                "invalid_replacement", "Only a starting question in the same area can be replaced.")
        require(starter is None or not _replacing(c, p, starter, name), "question_replaced")
        require(prior or sum(r["project"] == p["id"] and r["question"] not in QUESTIONS for r in c.all(KIND)) < CUSTOM,
                "question_limit")
    index, records, risks = context
    # Without a current scan, the next refresh would look like news and a new tool would go unnoticed.
    require(index in ("current", "partial"), "index_not_current",
            "Run ontology.index for this project, then record the answer. Use project.refresh to fetch newer source.")
    pins = {name: pin for name, pin in _pins(p).items() if repos is None or name in repos}
    evidence = _evidence(c, p, pins, a.get("evidence", []))
    require(evidence or state not in ("covered", "partial"), "evidence_required")
    require((name if starting else starter) in RESULTS or not any(
        i["kind"] == "run" and i["ref"].startswith(HISTORY) for i in evidence), "invalid_evidence",
            "The check history says how the project's checks ran and nothing else. Only these can cite it: "
            + ", ".join(sorted(RESULTS)) + ".")
    if starting and name in RESULTS and state != "not_needed" and not any(
            i["kind"] in ("run", "statement") for i in evidence):
        # Without a result nobody can tell. That is not the same as a gap.
        require("options" not in a or state not in ("missing", "partial"), "result_required",
                "Options need a gap, and only a result can show one here. Cite the ref in check_history.json or a run "
                "you read. Without one, say unknown and leave the options out.")
        state = "unknown"
    if "options" in a:
        require(state in ("missing", "partial"), "options_need_a_gap")
        _options(p, a["options"], name if starting else starter)
    about = starter or corrections.subject(name, prior)
    require("objectives" not in a or about == outcome.QUESTION, "invalid_answer", "objectives goes with " + outcome.QUESTION + ".")
    if "ask_client" in a:
        _text(a["ask_client"], 300, name="ask_client")
    data = dict(project=p["id"], area=area, question=name, state=state, why=_text(a["why"], 600, name="why"),
                importance=importance, evidence=evidence, respondent_kind=a.get("respondent_kind", "unknown"),
                pins=pins, risks=sorted(risks),
                signals=_signals(_leads(about, _tools(records),
                                        host_settings.leads(host_settings.current(c, p) if shown is None else shown))))
    if starting:
        data["starting"] = True
    for field, value in (("ask", ask), ("replaces", starter), ("ask_client", a.get("ask_client"))):
        if value is not None:
            data[field] = value
    if state in ("missing", "partial"):
        options = a.get("options", (prior or {}).get("options"))
        if options:
            data["options"] = options
    objectives = outcome.listed(c, p, a["objectives"]) if "objectives" in a else (prior or {}).get("objectives")
    # What the owner picked stays, whoever looks again.
    for field, value in (("objectives", objectives), ("picked", (prior or {}).get("picked"))):
        if value:
            data[field] = value
    before = (prior or {}).get("replaces")
    old, new = (stored(c, p, q) if q and starter != before else None for q in (before, starter))
    # A starting question that comes back takes its own decision with it.
    own = None if old and old.get("choice") == (prior or {}).get("choice") else prior
    choice = _decision(c, area, state, risks, own, new)
    if choice:
        data["choice"] = choice
    # What a person said about a starting question also speaks to the one that takes its place.
    replaced = stored(c, p, starter) if starter else None
    data, spoken = corrections.carry(prior, data, replaced)
    saved = c.put(KIND, key(p["id"], name), data, a.get("expected", 0))
    if spoken:
        corrections.pass_on(c, replaced, lambda record: dict(record, said=corrections._kept(record, spoken)))
    return saved


def _pipeline(c, p, offer, checks, alone=False):
    """What the ticket says about the project's own pipeline. `checks`: the question is about how its checks do.
    `alone`: the factory picked it, so nothing in it may need a person.

    The chosen level decides, not what the agent called its own offer. Without a choice every check comes first.
    """
    import assurance
    import publication

    chosen = (assurance.settings_of(c, p) or {}).get("tier")
    looser, effect = chosen in ("prototype", "standard"), offer.get("effect")
    says, shows = "", []
    if checks:
        # One that an older version recorded does not say what it does. Then it may let a check wait.
        require(looser or effect == "same", "level_keeps_every_check",
                "This lets a check wait or run less often, or does not say so. The owner first chooses a level that "
                "allows it with assurance.configure." if not chosen else
                "The chosen level runs every check before a release. Pick an option that keeps them all.")
        # Nobody else would send it out.
        shut = ", ".join(publication.closed(c, p["id"])) if alone else ""
        says = (f" This changes the project's own pipeline: {EFFECTS.get(effect, 'what it does to the checks is not said')}. "
                "Checks for security, payments and sign-in stay before the release, and no other check changes. "
                + ("Change only tests, what helps them, and how the checks run. Leave the product as it is. Each test still "
                   "notices every mistake that it noticed before. Another agent looks for one that it would miss now. The factory "
                   "itself compares later how long changes wait. It must not cost more: all machines together take about as long "
                   "as before. If it cannot be done that way, stop and say so."
                   + (f" The code host does not let the factory change {shut}. Leave these files as they are. If it cannot be "
                      "done without them, stop and say so." if shut else
                      " Name each file of the pipeline that changes in the scope of the ticket.") if alone else
                   "If the code host does not let the factory change pipeline files, hand the finished change to a person. "
                   "Do not ask for wider access."))
        shows = ["Name every check that ran before a release earlier and say when each one runs now",
                 "Compare several real runs from before and after the change: how long a change waits and what failed",
                 "Show that a change with a planted fault is still stopped, or is noticed after the release if that "
                 "check now runs later"]
    if not looser:
        says += (" Every check that runs before a release keeps running there, as often as now. If this cannot be done "
                 "that way, stop and say so. Only the owner can choose a level that allows less.")
        shows.append(KEEPS)
    return says, shows


def choose(c, p, a, risks, areas, *, alone=False):
    """Record the client's pick. A measure with today's value becomes an objective. Anything else opens unapproved work.

    `alone`: the factory picks it by itself. See faster_checks."""
    require({"question", "option", "expected"} <= set(a) <= {"project", "question", "option", "expected", "why",
                                                            "respondent_kind"}
            and type(a["expected"]) is int and a.get("respondent_kind", "unknown") in PEOPLE, "invalid_choice")
    require(isinstance(a["question"], str), "invalid_question")
    record = corrections.recall(c, c.need(KIND, key(p["id"], a["question"])))
    require(record["rev"] == a["expected"], "stale_revision")
    require(not _replacing(c, p, a["question"]), "question_replaced")
    # Go by what the report shows, which includes what a person said since.
    shown = next(q["state"] for q in areas[record["area"]]["questions"] if q["id"] == record["question"])
    require(record["state"] in ("missing", "partial") and shown not in ("covered", "not_needed"), "no_open_gap")
    prior = record.get("choice", {})
    require(not _open(c, prior), "choice_in_progress", prior.get("ticket", ""))
    choice = dict(option=a["option"], at=now(), respondent_kind=a.get("respondent_kind", "unknown"),
                  risks=sorted({*record["risks"], *risks}))
    if "why" in a:
        choice["why"] = _text(a["why"], 600, "invalid_choice")
    offer = next((o for o in record.get("options", []) if o["id"] == a["option"]), None)
    require(offer or a["option"] == "none", "unknown_option")
    if offer and "baseline" in offer.get("measure", {}):
        choice.update(offer=offer, objective=outcome.accept(c, p, offer))
        record = dict(record, picked=[*record.get("picked", []), choice["objective"]])
    elif offer:
        import work

        checks = corrections.subject(record["question"], record) in RESULTS
        extra, shows = _pipeline(c, p, offer, checks, alone)
        if not checks:
            shows = ["Show the result on this project, including a bad case that is stopped where one applies", *shows]
        if "measure" in offer:
            extra += " Find today's value first. Then offer this measure again with it as baseline: " + canonical(offer["measure"])
        ask = record.get("ask") or QUESTIONS[record["question"]]["ask"]
        spending = {"required": " This option needs spending. Get that approved separately before any cost.",
                    "unknown": " Establish the cost first. Get any spending approved separately."}
        task = work.submit(c, dict(
            project=p["id"], kind="guardrail", source="guardrail.choose",
            dedup=digest(["guardrail", p["id"], record["question"], record["rev"], offer]),
            title=offer["title"], value=ask + " " + record["why"],
            instructions="Tradeoffs: " + offer["tradeoffs"] + spending.get(offer["spending"], "") + extra,
            # What can be shown before it lands is for the agent that gets the ticket ready.
            acceptance=[] if alone else [*shows, "Record the answer to " + record["question"] + " again with evidence from the result"],
            # What people asked for goes first. One day later it is this one's turn all the same. See work.order.
            scope=[], authorized=False, **({"priority": -48} if alone else {})), keeps_checks=("picked" if alone else "chosen") if checks and offer.get("effect") == "same" else None)
        choice.update(offer=offer, ticket=task["id"], **({"by": "factory"} if alone else {}))
    return c.put(KIND, record["id"], dict(record, choice=choice), record["rev"])
