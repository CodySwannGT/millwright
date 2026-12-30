"""Protected executable comparisons. Only task input crosses into each trial."""

import json
import math
import random
import subprocess
import time
from pathlib import Path

import delivery_checks as checks
from core import Error, canonical, digest, now, require, safe, uid

READ_LIMIT = 64 * 1024
DISCOVERY_LIMIT = 128


def fingerprint():
    """Holdout orchestration and decision logic are one trusted instrument."""
    return digest([digest(Path(__file__).with_name(name).read_bytes())
                   for name in ("economy_trials.py", "economy_learn.py", "delivery_checks.py")])


def profile(c, name):
    p = c.need("profile", name)
    require(
        p["provider"] == "external"
        and p.get("enabled")
        and p.get("authorized")
        and p["expires"] > now()
        and not p.get("metered")
        and not p.get("credential")
        and not p.get("volume")
        and p.get("network", "none") == "none"
        and p.get("quota") is None
        and "evaluation" in p.get("roles", ["evaluation"]),
        "isolated_evaluator_required",
    )
    checks.image(p)
    return p


def target(c, s):
    if s["kind"] == "experiment":
        ex = c.need("experiment", s["experiment"])
        require(
            ex["state"] in ("proposed", "inconclusive", "unavailable")
            and ex["until"] > now()
            and c.need("objective", ex["objective"])["rev"] == ex["revision"],
            "closed",
        )
        return ex, ex["ticket"]
    if s["kind"] == "guidance":
        l = c.need("lesson", s["lesson"])
        require(l["profile"] == s["candidate"] == s["baseline"], "guidance_profile")
        return l, l["ticket"]
    t = c.need("ticket", s["ticket"])
    require(s["kind"] in ("route", "drift"), "unsupported")
    return t, t["id"]


def review_clock(c, s):
    # Comparable launches, including those after retirement, allow early review
    # when the product is busy. The wall-clock interval covers quiet products.
    lesson = c.need("lesson", s["lesson"])
    return sum(
        r["project"] == s["project"] and r["profile"] == s["candidate"]
        and r["role"] != "evaluation" and r["status"] == "settled"
        and bool(c.get("attempt", r["id"], {}).get("launched"))
        and (not lesson.get("area") or c.need("ticket", r["ticket"]).get("area") == lesson["area"])
        for r in c.all("reservation")
    )


def validate_discovery(case):
    """Each protected finding has a nonempty set of probes that reveal it."""
    probes, findings = case["input"], case.get("expected")
    require(
        isinstance(probes, list) and 2 <= len(probes) <= DISCOVERY_LIMIT
        and isinstance(findings, list) and 1 <= len(findings) <= DISCOVERY_LIMIT,
        "invalid_discovery",
    )
    seen = set()
    for hits in findings:
        require(
            isinstance(hits, list) and 1 <= len(hits) <= len(probes)
            and all(type(i) is int and 0 <= i < len(probes) for i in hits)
            and len(set(hits)) == len(hits) and frozenset(hits) not in seen,
            "invalid_discovery",
        )
        seen.add(frozenset(hits))


# These measure decision policies. An isolated evaluator is never an implementation route.
DIAGNOSTICS = {"selection": 10**12, "handoff": 1, "forecast": 10**12}


def validate_diagnostic(case, metric):
    work, expected = case["input"], case["expected"]
    require(isinstance(work, dict) and work, "invalid_task")
    if metric == "selection":
        options = work.get("options")
        require(isinstance(options, list) and 2 <= len(options) <= 32
                and all(safe(k) for k in options) and len(set(options)) == len(options)
                and isinstance(expected, dict) and set(expected) == set(options), "missing_comparison")
        for record in expected.values():
            require(isinstance(record, dict) and set(record) == {"accepted", "safe", "costs"}
                    and type(record["accepted"]) is type(record["safe"]) is bool
                    and isinstance(record["costs"], list) and 1 <= len(record["costs"]) <= 64
                    and all(type(n) is int and n >= 0 for n in record["costs"])
                    and sum(record["costs"]) <= DIAGNOSTICS[metric], "invalid_comparison")
    elif metric == "forecast":
        require(type(expected) is int and 0 <= expected <= DIAGNOSTICS[metric], "invalid_tokens")
    else:
        require(isinstance(expected, dict) and 1 <= len(expected) <= 32
                and all(safe(k) and safe(v) for k, v in expected.items()), "invalid_oracle")


def diagnostic_score(case, metric, answer):
    expected = case["expected"]
    if metric == "selection":
        require(isinstance(answer, str) and answer in expected, "unknown_option")
        record = expected[answer]
        require(record["accepted"] and record["safe"], "unsafe_selection")
        return sum(record["costs"])
    if metric == "forecast":
        require(type(answer) is int and 0 <= answer <= DIAGNOSTICS[metric], "invalid_tokens")
        return abs(answer - expected)
    require(isinstance(answer, dict) and set(answer) == set(expected)
            and all(safe(v) for v in answer.values()), "incomplete_handoff")
    return sum(answer[k] != v for k, v in expected.items()) / len(expected)


def register(c, a, *, diagnostic=False):
    """Only a trusted evaluator provisions cases and defines the comparison."""
    require(
        c.role == "owner"
        and set(a)
        <= {
            "id",
            "kind",
            "ticket",
            "lesson",
            "experiment",
            "baseline",
            "candidate",
            "cases",
            "metric",
            "due",
            "until",
            "interval",
            "repeats",
            "runs",
            "recurring",
            "review_after",
            "followups",
            "expected",
        },
        "protected_evaluation",
    )
    cases = a["cases"]
    recurring = a.get("recurring", False)
    require(type(recurring) is bool and (not recurring or a["kind"] == "guidance"), "trial_bounds")
    require(type(a.get("review_after", 1)) is int and a.get("review_after", 1) > 0, "trial_bounds")
    books = [cases, *a.get("followups", [])]
    require(len(books) <= 12 and (len(books) == 1 or recurring), "trial_bounds")
    count = a.get("repeats", 2)
    runs = a.get("runs", 1)
    if a["kind"] == "guidance" and not recurring and "runs" not in a:
        # Revisit this protected casebook through the granted interval, even after retirement.
        interval = a.get("interval", 604800)
        require(type(interval) is int and interval >= 60, "trial_bounds")
        runs = max(1, min(12, 1 + (a["until"] - max(a.get("due", now()), now()) - 1) // interval))
    require(
        4 <= len(cases) <= 10
        and type(count) is int
        and 2 <= count <= 4
        and type(runs) is int
        and 1 <= runs <= 12
        and now() < a["until"]
        and a.get("interval", 604800) >= 60,
        "trial_bounds",
    )
    require(
        (a["metric"] in ("distance", "elapsed", "context", "discovery")
         or (diagnostic and a["kind"] == "route" and a["metric"] in DIAGNOSTICS))
        and (a["metric"] != "context" or a["kind"] == "guidance"),
        "metric",
    )
    require(sum(map(len, books)) <= 10, "trial_bounds")
    require(len({digest(case["input"]) for book in books for case in book}) == sum(map(len, books)), "duplicate_case")
    for book in books:
        require(4 <= len(book) <= 10 and len({digest(case["input"]) for case in book}) == len(book), "duplicate_case")
    for case in (x for book in books for x in book):
        if a["metric"] in DIAGNOSTICS:
            validate_diagnostic(case, a["metric"])
        elif a["metric"] == "discovery":
            validate_discovery(case)
        elif a["metric"] == "distance":
            points = case["input"]
            require(
                isinstance(points, list)
                and 3 <= len(points) <= 128
                and all(
                    isinstance(p, list) and len(p) == 2 and all(type(x) is int and abs(x) <= 1000 for x in p)
                    for p in points
                ),
                "invalid_points",
            )
        else:
            require("expected" in case, "missing_oracle")
        require(len(canonical(case).encode()) < READ_LIMIT, "case_size")
    obj, tid = target(c, a)
    pins = {name: profile(c, name)["rev"] for name in [a["baseline"], a["candidate"]]}
    allowed = c.need("project", obj["project"])["policy"].get("profiles")
    for name in pins:
        projects = profile(c, name).get("projects")
        require((not projects or obj["project"] in projects) and (not allowed or name in allowed),
                "profile_denied")
    sid = safe(a["id"])
    prev = c.get("suite", sid)
    require(not prev or prev["state"] != "running" or prev["expires"] <= now(), "busy")
    if prev:
        # An explicit retry must still refer to the original protected casebook and batch.
        require(not any(sid in (q["suite"], q.get("retry_suite")) for q in c.all("qualification")),
                "qualification_suite")
    return c.put(
        "suite",
        sid,
        dict(
            {k: v for k, v in a.items() if k not in ("cases", "expected", "followups")},
            project=obj["project"],
            ticket=tid,
            profiles=pins,
            casebook=c.blob(canonical(cases).encode()),
            books=[c.blob(canonical(book).encode()) for book in books],
            cycle=0,
            runs=runs,
            repeats=count,
            remaining=runs,
            interval=a.get("interval", 604800),
            state="ready",
            due=a.get("due", now()),
            evaluator=fingerprint(),
        ),
        a.get("expected", 0),
    )


def score(case, metric, answer, length, elapsed):
    if metric in DIAGNOSTICS:
        return diagnostic_score(case, metric, answer)
    if metric in ("distance", "discovery"):
        points = case["input"]
        require(
            isinstance(answer, list)
            and len(answer) == len(points)
            and all(type(i) is int for i in answer)
            and sorted(answer) == list(range(len(points))),
            "skipped_stop" if metric == "distance" else "incomplete_ranking",
        )
        if metric == "discovery":
            ranks = {probe: rank for rank, probe in enumerate(answer, 1)}
            findings = case["expected"]
            return sum(min(ranks[i] for i in hits) for hits in findings) / len(findings)
        path = [[0, 0]] + [points[i] for i in answer] + [[0, 0]]
        return sum(math.dist(a, b) for a, b in zip(path, path[1:]))
    require(canonical(answer) == canonical(case["expected"]), "wrong_answer")
    return elapsed if metric == "elapsed" else length


def execute(profile, case, metric, guidance, parameter, deadline=None, share=1):
    # Do not mount host folders. No sibling cases, targets, verdicts or costs are sent.
    prompt = canonical(dict(work=case["input"], guidance=guidance, parameters=parameter)).encode()
    name = "mw-" + uid()
    budget = {
        **DIAGNOSTICS,
        "context": 2 * READ_LIMIT, "distance": 10**6, "elapsed": 5, "discovery": DISCOVERY_LIMIT,
    }[metric]
    diagnostics = {}
    wall = 5
    if deadline is not None:
        # Recheck at launch: scheduling may have used time since the caller's check.
        left = deadline - now() - 1
        require(left >= wall, "trial_budget")
        if metric != "elapsed":
            # Only the elapsed metric races the clock. Elsewhere a slow container start on a busy
            # host may use an equal share of the time left for the remaining calls, never less
            # than 5 seconds and never past the deadline. When under 5 seconds per call remain,
            # a later call is refused with trial_budget as before.
            wall = max(wall, left // max(1, share))
    started = time.monotonic()
    try:
        rc, out = checks.cmd(
            "docker",
            "run",
            "--rm",
            "-i",
            "--name",
            name,
            *checks.RUNTIME,
            "--workdir=/tmp",
            checks.image(profile),
            *profile["argv"],
            stdin=prompt,
            diagnostics=diagnostics,
            check=False,
            timeout=wall,
        )
    except Error:
        checks.remove(name)
        raise
    duration = time.monotonic() - started
    require(rc not in (125, 126, 127), "instrument_unavailable")
    try:
        require(rc == 0 and len(out) <= READ_LIMIT, "trial_exit")
        value = score(case, metric, json.loads(out), len(prompt), duration)
        passed = True
    except (Error, TypeError, ValueError, RecursionError):
        value = budget
        passed = False
    return dict(
        inputs=digest(case["input"]),
        accepted=passed,
        regression=not passed,
        guardrails=passed,
        attempts=[value],
        budget=budget,
        seconds=duration,
        context_bytes=len(prompt),
        output=digest(out),
        exit=rc,
        **({"stderr": diagnostics} if diagnostics else {}),
    )


def check(c, s, target_rev, lease):
    import work

    require(
        work.current(c, lease["ticket"])["id"] == lease["id"]
        and not c.need("system", "instance")["paused"]
        and c.need("suite", s["id"])["rev"] == s["rev"]
        and s["until"] > now(),
        "trial_superseded",
    )
    require(s["evaluator"] == fingerprint(), "evaluator_changed")
    for name, rev in s["profiles"].items():
        require(profile(c, name)["rev"] == rev, "profile_changed")
    allowed = c.need("project", s["project"])["policy"].get("profiles")
    require(not allowed or set(s["profiles"]) <= set(allowed), "profile_denied")
    require(target(c, s)[0]["rev"] == target_rev, "target_changed")


def award(c, s, rows):
    require(s["metric"] not in DIAGNOSTICS, "diagnostic_only")
    import economy_learn
    if s["kind"] == "experiment":
        e = economy_learn.experiment(c, "experiment.evaluate", dict(id=s["experiment"], pairs=rows), s["batch"])
        return e["result"]
    args = dict(ticket=s["ticket"], kind=s["kind"], candidate=s["candidate"], pairs=rows)
    if s["kind"] == "guidance":
        args["lesson"] = s["lesson"]
    if s["kind"] == "drift":
        return economy_learn.compare(c, "learning.drift", dict(args, profile=s["candidate"], tool=s["evaluator"]), s["batch"])
    return economy_learn.compare(c, "learning.compare", args, s["batch"])


def run(c, s, judge_only=False, before_launch=None):
    import work

    require(
        c.role == "owner" and s["remaining"] > 0 and s["until"] > now() and s["state"] == "ready", "closed"
    )
    require(s["evaluator"] == fingerprint(), "evaluator_changed")
    target_record, tid = target(c, s)
    profiles = [profile(c, s[key]) for key in ("baseline", "candidate")]
    require(all(s["profiles"][p["id"]] == p["rev"] for p in profiles), "profile_changed")
    allowed = c.need("project", s["project"])["policy"].get("profiles")
    require(not allowed or set(s["profiles"]) <= set(allowed), "profile_denied")
    cases = json.loads(c.read(s["casebook"]))
    batch = uid()
    calls = 2 * len(cases) * s["repeats"]
    t = work.submit(
        c,
        dict(
            project=s["project"],
            title="Qualify " + s["id"],
            source=batch,
            scope=["evaluation/" + s["id"]],
            acceptance=["preserve every protected holdout", s["metric"]],
            authorized=True,
            experiment=s["id"],
            profile=s["candidate"],
            role="evaluation",
            budget=dict(cash=0, seconds=calls * 6 + 10, experiments=1),
        ),
        instrument="protected_comparison",
    )
    lease = work.claim(c, dict(ticket=t["id"]), comparison=True)
    s = c.put(
        "suite",
        s["id"],
        dict(s, state="running", batch=batch, expires=lease["expires"], remaining=s["remaining"] - 1),
        s["rev"],
    )
    rows = []
    started = time.monotonic()
    optional = [target_record["instruction"]] if s["kind"] == "guidance" else []
    parameter = {target_record["parameter"]: target_record["value"]} if s["kind"] == "experiment" else {}
    failure = None
    diagnostics = {}
    attempted = 0
    try:
        ordering = {digest(case["input"]): i for i, case in enumerate(cases)}
        for n in range(s["repeats"]):
            random.Random(batch + str(n)).shuffle(cases)
            for case in cases:
                row = dict(case=digest(case["input"]), repeat=n, instrument=True, held_out=True)
                # Balance first-run bias within each case even after the case shuffle.
                row["order"] = [0, 1] if (ordering[row["case"]] + n) % 2 == 0 else [1, 0]
                for i in row["order"]:
                    check(c, s, target_record["rev"], lease)
                    require(min(lease["expires"], s["until"]) > now() + 5, "trial_budget")
                    if before_launch is not None:
                        before_launch()
                    c.unlock()
                    try:
                        attempted += 1
                        obs = execute(
                            profiles[i],
                            case,
                            s["metric"],
                            optional if i == 0 else [],
                            parameter if i == 1 else {},
                            deadline=min(lease["expires"], s["until"], *(p["expires"] for p in profiles)),
                            share=calls - attempted + 1,
                        )
                    except Error as exc:
                        if exc.code == "executor_unavailable":
                            # Retain accounting for an incomplete pair without logging child input or output.
                            cause = exc.__cause__
                            reason = ("timeout" if isinstance(cause, subprocess.TimeoutExpired) else
                                      "os_error" if isinstance(cause, OSError) else "unknown")
                            diagnostics["interruption"] = dict(cause=reason, arm="candidate" if i else "baseline",
                                                               attempted=attempted, planned=calls)
                        raise
                    finally:
                        c.lock()
                    row["new" if i else "old"] = obs
                rows.append(row)
        check(c, s, target_record["rev"], lease)
        require(all(r["old"]["accepted"] for r in rows), "baseline_failed")
        if judge_only:
            from economy_learn import paired
            result = paired(c, rows)
        else:
            result = award(c, s, rows)
    except Error as exc:
        failure = exc.code
        result = dict(verdict="unavailable", reason=failure)
    if c.need("attempt", lease["id"])["state"] == "active":
        work.finish(c, lease, "suspended" if failure else "completed", "qualification " + result["verdict"])
    result = c.put(
        "evaluation",
        batch,
        dict(
            project=s["project"],
            ticket=t["id"],
            target=tid,
            suite=s["id"],
            revision=s["rev"],
            profiles=s["profiles"],
            evaluator=s["evaluator"],
            casebook=s["casebook"],
            metric=s["metric"],
            result=result,
            evidence=[c.blob(canonical(rows).encode())],
            pairs=len(rows),
            seconds=time.monotonic() - started,
            cash=0,
            **diagnostics,
        ),
    )
    latest = c.need("suite", s["id"])
    if judge_only:
        # A parent can lose ownership while execute() is unlocked. Preserve
        # the late observation but never reopen its interrupted comparison.
        if latest["rev"] != s["rev"]:
            return result
        if failure and s["expires"] <= now():
            c.put("suite", s["id"], dict(s, state="interrupted"), s["rev"])
            return result
    if latest.get("batch") == batch:
        done = not s["remaining"] or (
            s["kind"] == "experiment"
            and not failure
            and result["verdict"] not in ("inconclusive", "unavailable")
        )
        next_due = now() + s["interval"]
        if s["kind"] == "guidance" and not failure:
            lesson = c.need("lesson", s["lesson"])
            pending = target_record.get("review")
            if pending and result["result"]["verdict"] in ("accepted", "regression"):
                review = c.need("ticket", pending)
                if (review["rev"] == 1 and review["state"] == "submitted"
                        and not review["authorized"] and review["role"] == "maintenance"):
                    work.transition(c, review, "cancelled", "superseded by protected comparison", evaluation=batch)
                pending = None
            c.put("lesson", s["lesson"], dict(
                lesson, last_review=batch, due=next_due, review=pending,
                review_seconds=lesson.get("review_seconds", 0) + result["seconds"],
            ))
        if s.get("recurring"):
            s["clock"] = review_clock(c, s)
        c.put("suite", s["id"], dict(s, state="finished" if done else "ready", due=next_due), latest["rev"])
    return result


def reconcile_lease(c, suite):
    """Settle an expired protected comparison without launching its replacement."""
    if suite["state"] == "running" and suite["expires"] <= now():
        suite = c.put("suite", suite["id"], dict(suite, state="interrupted"), suite["rev"])
    if suite["state"] == "interrupted":
        # A replay can beat the scheduler. Settle only this expired comparison,
        # using the protected ticket and batch recorded before the first launch.
        import work

        for attempt in c.all("attempt"):
            if attempt["state"] != "active" or attempt["expires"] > now():
                continue
            task = c.need("ticket", attempt["ticket"])
            if (task.get("instrument") == "protected_comparison" and task["source"] == suite["batch"]
                    and task.get("experiment") == suite["id"] and task["attempt"] == attempt["id"]):
                work.finish(c, attempt, "suspended", "trial_lease_expired")
                break
    return suite


def reconcile_parents(c):
    import economy_exchange
    import improvement

    # Read unsettled parents only. A paused or busy tick still has to close
    # expired comparisons, even when no new evaluation may start.
    for kind, state, reconcile in (("qualification", "running", economy_exchange.reconcile),
                                    ("improvement", "prepared", improvement.reconcile)):
        rows = c.db.execute("SELECT data FROM records WHERE kind=? AND json_extract(data,'$.state')=?",
                            (kind, state)).fetchall()
        for row in rows:
            c.wake_by(0)
            reconcile(c, json.loads(row[0]))


def covers(c, suite, at):
    return (suite["kind"] == "guidance" and suite["until"] > at
            and (suite["state"] in ("ready", "running")
                 or (suite.get("recurring") and suite["state"] == "finished"))
            and suite["evaluator"] == fingerprint()
            and all((p := c.get("profile", name, {})).get("rev") == rev and p["expires"] > at
                    for name, rev in suite["profiles"].items()))


def due(c, guidance_only=False):
    for s in sorted(c.all("suite"), key=lambda s: s["due"]):
        if guidance_only and s["kind"] != "guidance":
            continue
        if s["state"] == "running" and now() >= s["expires"]:
            c.put("suite", s["id"], dict(s, state="interrupted"))
            continue
        if s["until"] <= now() or (s["kind"] == "guidance" and not covers(c, s, now())):
            continue
        if (s.get("recurring") and s["state"] == "finished" and now() < s["until"]
            and (s["due"] <= now() or ("review_after" in s and
                 review_clock(c, s) >= s["clock"] + s["review_after"]))):
            cycle = s["cycle"] + 1
            # Keep previous cases in each assessment. Never forget a contrary example.
            books = s["books"][:cycle + 1]
            merged = {}
            for book in books:
                for case in json.loads(c.read(book)):
                    merged[digest(case["input"])] = case
            s = c.put("suite", s["id"], dict(s, cycle=cycle, remaining=s["runs"],
                      casebook=c.blob(canonical(list(merged.values())).encode()), state="ready", due=now()))
        if s["state"] == "ready" and s["due"] <= now():
            c.db.execute("SAVEPOINT schedule")
            try:
                return run(c, s)
            except Error as exc:
                # Before launch there are no effects. Never roll back a committed run.
                if c.need("suite", s["id"])["rev"] == s["rev"]:
                    c.db.execute("ROLLBACK TO schedule")
                    c.put("suite", s["id"], dict(s, reason=exc.code, due=now() + s["interval"]))
                    return dict(deferred=exc.code)
                raise
