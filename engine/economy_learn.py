"""Versioned denominators, scoped trials and reversible local interventions."""

import collections
import math
import re
import statistics

from core import Error, canonical, digest, now, require, safe, uid
from knowledge import curate
import economy_exchange

OPS = {
    **economy_exchange.OPS,
    "learning.register": "id,kind,baseline,candidate,metric,cases,until — authorize protected executable holdouts",
    "learning.run": "id — execute both arms of an approved local evaluation suite",
    "objective.set": "id,project,baseline,metric,cohort,denominator,source,window,min_sample,guardrails,privacy,stop,[grant]",
    "objective.record": "id,revision,events — idempotent minimized backend observations",
    "objective.result": "id,[revision] — recompute outcome with delayed corrections",
    "experiment.start": "id (objective),parameter,value,revision — authorized scoped intervention",
    "experiment.evaluate": "id (experiment),pairs — controlled paired trial with independent evidence",
    "experiment.expose": "id,expected,cohort,percent — record authorized decision and delivery ticket",
    "experiment.reverse": "id,reason — withdraw decision",
    "learning.scan": "Reconcile local history, review triggers and delegated objectives",
    "learning.add": "id,ticket,case,instruction,profile,due — optional guidance",
    "learning.compare": "ticket,pairs,kind (route or guidance),candidate,[lesson] — assess blinded comparisons",
    "learning.drift": "ticket,profile,pairs,tool — qualify against incumbent",
    "learning.report": "project,surface,theme,expected,[first,current,intent] — investigate previous design outcome",
    "learning.status": "project — outcome and telemetry coverage",
    "learning.sharing": "enabled,expected — allow synthetic vocabulary only",
    "learning.identity": "Return public verification key",
    "learning.propose": "topic — sign a generic synthetic case",
    "learning.trust": "public — trust a proposal verification key",
    "learning.receive": "project,proposal — independently verify and deduplicate generic proposal",
}


def outcome(c, o):
    rows = [
        x
        for x in c.all("measurement")
        if x["objective"] == o["id"] and x["revision"] == o["rev"] and x["cohort"] == o["cohort"]
    ]
    grouped = collections.defaultdict(set)
    for row in rows:
        grouped[row["kind"]].add(row["subject"])
    exposure = {r["subject"]: r["at"] for r in rows if r["kind"] == "exposure"}
    exposed = grouped["exposure"] & grouped["eligible"]
    numerator = {
        r["subject"]
        for r in rows
        if r["kind"] == o["metric"] and r["subject"] in exposed and exposure[r["subject"]] <= r["at"]
    } - grouped["refund"]
    denom = (
        sum(x["amount"] for x in rows if x["kind"] == o["denominator"])
        if o.get("weighted")
        else len(grouped[o["denominator"]])
    )
    guard = {k: len(grouped[k] & exposed) for k in o["guardrails"]}
    danger = any(n > o["guardrails"][k] for k, n in guard.items())
    material = [x["at"] for x in rows if x["kind"] != "click"]
    healthy = bool(material) and now() - max(material) <= o.get("freshness", 86400)
    adequate = (
        len(exposed) >= o["min_sample"]
        and denom > 0
        and healthy
        and len(exposed) == len(grouped["eligible"])
        and all(x["at"] + o["window"] <= now() for x in rows if x["kind"] == "exposure")
    )
    return dict(
        revision=o["rev"],
        source=o["source"],
        cohort=o["cohort"],
        events=len(rows),
        guards=guard,
        exposure=len(exposed),
        denominator=denom,
        numerator=len(numerator),
        estimate=len(numerator) / denom if denom else None,
        fresh=healthy,
        state="guardrail" if danger else ("measured" if adequate else "insufficient"),
    )


def o_valid(o):
    if o["metric"] in ("eligible", "exposure", "refund", "click") or o["metric"] == o["denominator"]:
        return False
    g = o.get("grant")
    return not g or (
        0 < g.get("trials", 1) <= 256
        and 0 < g.get("max_percent", 1) <= 100
        and g.get("minimum", 0.05) > 0
        and g.get("scope")
        and isinstance(g.get("parameters"), dict)
    )


def objective(c, op, a):
    oid = safe(a["id"])
    if op == "objective.set":
        c.need("project", a["project"])
        require(
            set(
                (
                    "baseline",
                    "metric",
                    "cohort",
                    "denominator",
                    "source",
                    "window",
                    "min_sample",
                    "guardrails",
                    "privacy",
                    "stop",
                )
            )
            <= a.keys()
            and a["window"] >= 0
            and a["min_sample"] > 0,
            "incomplete_objective",
        )
        require(o_valid(a), "invalid_objective")
        prior = c.get("objective", oid)
        require(not prior or prior["project"] == a["project"], "wrong_project")
        o = c.put("objective", oid, a, a.get("expected", 0))
        c.put("definition", oid + "-" + str(o["rev"]), dict(o, revision=o["rev"]))
        return curate(c, "objective", o)
    o = c.need("objective", oid)
    if op == "objective.result":
        if "revision" in a and a["revision"] != o["rev"]:
            d = c.need("definition", oid + "-" + str(a["revision"]))
            o = dict(d, rev=d["revision"], id=oid)
        return outcome(c, o)
    require(a["revision"] == o["rev"], "stale_objective")
    for row in a["events"]:
        require(
            set(row) <= {"id", "subject", "cohort", "kind", "at", "release", "amount", "source"}
            and row["kind"]
            in {"eligible", "exposure", "refund", "click", o["denominator"], o["metric"], *o["guardrails"]}
            and row["source"] == o["source"]
            and row["at"] <= now()
            and row.get("amount", 1) >= 0,
            "measurement_schema",
        )
        safe(row["subject"])
        safe(row["release"])
        safe(row["id"])
        safe(row["cohort"])
        key = digest([oid, o["rev"], row["source"], row["id"]])
        prior = c.get("measurement", key)
        require(not prior or prior["hash"] == digest(row), "measurement_conflict")
        if not prior:
            c.put(
                "measurement",
                key,
                dict(
                    row,
                    subject=digest([c.instance, o["project"], row["subject"]]),
                    hash=digest(row),
                    objective=oid,
                    revision=o["rev"],
                    amount=row.get("amount", 1),
                ),
            )
    result = outcome(c, o)
    if result["state"] == "guardrail":
        for ex in c.all("experiment"):
            if ex["objective"] == oid and ex["state"] in ("canary", "adopted", "accepted"):
                reverse(c, ex, "guardrail")
    return result


def paired(c, rows, minimum=0.05):
    require(c.role == "owner" and 1 <= len(rows) <= 5000, "protected_evaluation")
    # Positive gain means less cost per successful result. Unsuccessful work counts against the arm.
    if any(not r.get("instrument") or r.get("old") is None or r.get("new") is None for r in rows):
        return dict(verdict="unavailable", n=len(rows))
    require(len(set((r["case"], r["repeat"]) for r in rows)) == len(rows), "duplicate_case")
    gains = []
    broken = False
    costs = [0.0, 0.0]
    ok = [0, 0]
    for r in rows:
        old, new = r["old"], r["new"]
        require(
            r["held_out"] is True
            and old["budget"] == new["budget"]
            and old["budget"] > 0
            and old.get("guardrails") is True
            and old["inputs"] == new["inputs"]
            and old["inputs"]
            and old["inputs"] == r["case"],
            "incomparable",
        )
        dollars = []
        for i, run in enumerate((old, new)):
            require(
                type(run["accepted"]) is bool and type(run["regression"]) is bool and run["attempts"],
                "invalid_trial",
            )
            expense = sum(run["attempts"])
            require(
                all(x >= 0 for x in run["attempts"]) and expense <= run["budget"] and math.isfinite(expense),
                "trial_budget",
            )
            costs[i] += expense
            ok[i] += int(run["accepted"])
            dollars.append(expense if run["accepted"] else run["budget"])
        broken |= bool(
            new["regression"] or not new.get("guardrails") or (old["accepted"] and not new["accepted"])
        )
        gains.append((dollars[0] - dollars[1]) / max(dollars[0], 1e-9))
    n = len(gains)
    delta = statistics.mean(gains)
    margin = 2 * statistics.stdev(gains) / math.sqrt(n) if n > 1 else 1
    verdict = "regression" if broken else "inconclusive"
    if (
        not broken
        and n >= 8
        and len({r["case"] for r in rows}) >= 4
        and len({r["repeat"] for r in rows}) >= 2
    ):
        if delta - margin >= minimum and ok[1] and costs[1] / ok[1] <= costs[0] / max(1, ok[0]):
            verdict = "accepted"
        if delta + margin < -minimum:
            verdict = "regression"
    return dict(
        n=n,
        accepted=ok,
        totals=costs,
        relative_gain=delta,
        approx_margin=margin,
        verdict=verdict,
        cost_per_acceptance=[v / n if n else None for v, n in zip(costs, ok)],
        evidence=[c.blob(canonical(rows).encode())],
        evaluator=c.actor,
    )


def propose(c, o, parameter, value):
    g = o.get("grant", {})
    require(g.get("investigate") and g.get("change") and g.get("until", 0) > now(), "delegation_required")
    low, high = g["parameters"].get(parameter, (1, 0))
    require(low <= value <= high and parameter not in g.get("protected", []), "protected_commitment")
    key = digest([o["id"], o["rev"], parameter, value])
    if c.get("experiment", key):
        return c.need("experiment", key)
    count = sum(1 for e in c.all("experiment") if e["objective"] == o["id"] and e["revision"] == o["rev"])
    require(count < g["trials"], "trial_limit")
    t = c.call(
        "ticket.submit",
        dict(
            project=o["project"],
            title=f"Evaluate {parameter} at {value} for {o['id']}",
            scope=g["scope"],
            acceptance=[o["metric"], "preserve " + str(o["guardrails"])],
            risk="low",
            experiment=key,
            authorized=False,
            budget={"cash": 0, "experiments": 1},
        ),
    )
    return c.put(
        "experiment",
        key,
        dict(
            project=o["project"],
            objective=o["id"],
            revision=o["rev"],
            parameter=parameter,
            value=value,
            state="proposed",
            ticket=t["id"],
            cohort=o["cohort"],
            until=g["until"],
        ),
    )


def reverse(c, e, reason):
    return c.put("experiment", e["id"], dict(e, state="withdrawn", percent=0, reason=reason))


def experiment(c, op, a):
    if op == "experiment.start":
        o = c.need("objective", a["id"])
        require(o["rev"] == a["revision"], "stale_objective")
        return propose(c, o, a["parameter"], a["value"])
    e = c.need("experiment", a["id"])
    if op == "experiment.reverse":
        return reverse(c, e, a["reason"])
    o = c.need("objective", e["objective"])
    require(e["revision"] == o["rev"] and e["until"] > now(), "stale_objective")
    if op == "experiment.evaluate":
        require(e["state"] in ("proposed", "inconclusive", "unavailable"), "closed")
        result = paired(c, a["pairs"], o["grant"].get("minimum", 0.05))
        return c.put("experiment", e["id"], dict(e, result=result, state=result["verdict"]))
    g = o["grant"]
    require(
        g.get("expose")
        and e["state"] in ("accepted", "canary")
        and a["cohort"] == o["cohort"]
        and 0 < a["percent"] <= g["max_percent"],
        "exposure_denied",
    )
    result = outcome(c, o)
    require(result["state"] != "guardrail", "guardrail")
    if a["percent"] > 10:
        require(
            g.get("adopt")
            and e["state"] == "canary"
            and result["state"] == "measured"
            and result["estimate"] >= o["baseline"] + g.get("minimum", 0.05),
            "adoption_denied",
        )
    return c.put(
        "experiment",
        e["id"],
        dict(
            e,
            percent=a["percent"],
            state="canary" if a["percent"] <= 10 else "adopted",
            decision=result,
            actor=c.actor,
        ),
        a["expected"],
    )


def lessons(c, ticket):
    selected = []
    for l in c.all("lesson"):
        profile = ticket.get("route", {}).get("profile") or ticket.get("profile", "offline")
        if (
            l["project"] == ticket["project"]
            and l["profile"] == profile
            and l["active"]
            and (not l.get("area") or ticket.get("area") == l["area"])
        ):
            selected.append(l["instruction"])
            c.put(
                "lesson",
                l["id"],
                dict(l, uses=l["uses"] + 1, bytes=l["bytes"] + len(l["instruction"].encode())),
            )
    return selected


def maintain(c):
    import economy

    groups = {(x["profile"], x["comparable"]): x for x in c.all("reservation") if x["status"] == "settled"}
    for x in groups.values():
        economy.calibrate(c, x)
    for l in c.all("lesson"):
        if l["due"] <= now() and l["active"] and not l.get("review"):
            t = c.call(
                "ticket.submit",
                dict(
                    project=l["project"],
                    title="Test removal of guidance " + l["id"],
                    role="maintenance",
                    scope=["intelligence/**"],
                    acceptance=[l["case"]],
                    authorized=False,
                ),
            )
            c.put("lesson", l["id"], dict(l, review=t["id"]))
    for e in c.all("experiment"):
        if e["state"] != "withdrawn" and (
            e["until"] <= now() or c.need("objective", e["objective"])["rev"] != e["revision"]
        ):
            reverse(c, e, "expired")
    for o in c.all("objective"):
        g = o.get("grant", {})
        if g.get("proactive") and g.get("until", 0) > now():
            for name, (low, high) in g["parameters"].items():
                for value in (low, high):
                    try:
                        propose(c, o, name, value)
                    except Error as e:
                        if e.code not in ("protected_commitment", "trial_limit", "delegation_required"):
                            raise
    import economy_trials

    return dict(
        lessons=len(c.all("lesson")), experiments=len(c.all("experiment")), evaluation=economy_trials.due(c)
    )


def compare(c, op, a):
    from economy import _class

    t = c.need("ticket", a["ticket"])
    key = digest([_class(t), t.get("role", "implementation")])
    r = paired(c, a["pairs"])
    accepted = r["verdict"] == "accepted"
    failed = r["verdict"] == "regression"
    if op == "learning.drift":
        ident = digest([a["profile"], _class(t)])
        if failed or accepted:
            c.put("restriction", ident, dict(profile=a["profile"], tool=a["tool"], active=failed, result=r))
    elif a["kind"] == "route":
        if accepted or failed:
            profile = c.need("profile", a["candidate"])
            c.put(
                "choice",
                key,
                dict(
                    profile=a["candidate"] if accepted else None,
                    revision=profile["rev"],
                    result=r,
                    until=now() + 7 * 86400,
                ),
            )
    elif a["kind"] == "guidance":
        l = c.need("lesson", a["lesson"])
        require(l["project"] == t["project"], "scope")
        if not l["uses"] and accepted:
            r["verdict"] = "unobserved"
        else:
            c.put(
                "lesson",
                l["id"],
                dict(
                    l,
                    active=False if accepted else True if failed else l["active"],
                    assessment=r,
                    due=now() + 604800,
                    review=None,
                ),
            )
    else:
        raise Error("unsupported")
    return c.put(
        "trial", uid(), dict(r, ticket=t["id"], kind=a.get("kind", "drift"), candidate=a.get("candidate"))
    )


def upstream(c, op, a):
    import base64
    import subprocess

    from delivery_checks import cmd

    key = c.home / "keys" / "proposals.pem"
    if not key.exists():
        cmd("openssl", "genpkey", "-algorithm", "ed25519", "-out", str(key))
    public = cmd("openssl", "pkey", "-in", str(key), "-pubout")[1]
    if op == "learning.identity":
        return {"public": public}
    if op == "learning.trust":
        require(not c.get("publisher",digest(a["public"])), "publisher_key")
        require(
            re.fullmatch(
                "-----BEGIN PUBLIC KEY-----\n[A-Za-z0-9+/=]+\n-----END PUBLIC KEY-----\n", a["public"]
            ),
            "invalid_public",
        )
        return c.put("contributor", digest(a["public"]), dict(public=a["public"]))
    if op == "learning.sharing":
        return c.put("preference", "sharing", dict(enabled=a["enabled"] is True), a.get("expected", 0))
    cases = {
        "routing": "Shorten a synthetic tour while visiting every assigned stop",
        "pagination": "Check that a failed continuation leaves the prior cursor intact",
        "timeout": "Repeat a synthetic request after losing its receipt",
        "contradiction": "Report overlapping incompatible decision ranges",
    }
    if op == "learning.propose":
        require(
            c.get("preference", "sharing", {}).get("enabled") and set(a) == {"topic"} and a["topic"] in cases,
            "sharing_denied",
        )
        payload = dict(topic=a["topic"], case=cases[a["topic"]], schema=1)
        from tempfile import NamedTemporaryFile

        with NamedTemporaryFile() as tmp:
            tmp.write(canonical(payload).encode())
            tmp.flush()
            sig = subprocess.check_output(
                ["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", tmp.name]
            )
        return dict(payload=payload, signature=base64.b64encode(sig).decode(), public=public)
    require(op == "learning.receive", "unsupported")
    p = a["proposal"]
    c.need("contributor", digest(p["public"]))
    data = p["payload"]
    require(
        data.get("topic") in cases and data == dict(topic=data["topic"], case=cases[data["topic"]], schema=1),
        "untrusted_payload",
    )
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        pub, sig, msg = [Path(tmp) / f for f in ("pub", "sig", "msg")]
        pub.write_text(p["public"])
        sig.write_bytes(base64.b64decode(p["signature"], validate=True))
        msg.write_text(canonical(data))
        rc, _ = cmd(
            "openssl",
            "pkeyutl",
            "-verify",
            "-pubin",
            "-rawin",
            "-inkey",
            str(pub),
            "-sigfile",
            str(sig),
            "-in",
            str(msg),
            check=False,
        )
        require(rc == 0, "bad_signature")
    ident = digest([data, a["project"]])
    if c.get("proposal", ident):
        return c.need("proposal", ident)
    t = c.call(
        "ticket.submit",
        dict(
            project=a["project"],
            title=data["case"],
            scope=["engine/**"],
            acceptance=["independently reproduce " + data["topic"]],
            authorized=False,
        ),
    )
    return c.put("proposal", ident, dict(ticket=t["id"], state="untrusted", payload=data, contributor=digest(p["public"])))


def handle(c, op, a):
    if op in economy_exchange.OPS:
        return economy_exchange.handle(c,op,a)
    if op in ("learning.register", "learning.run"):
        import economy_trials

        if op == "learning.register":
            return economy_trials.register(c, a)
        require(set(a) == {"id"}, "protected_evaluation")
        return economy_trials.run(c, c.need("suite", a["id"]))
    if op.startswith("objective."):
        return objective(c, op, a)
    if op.startswith("experiment."):
        return experiment(c, op, a)
    if op == "learning.add":
        t = c.need("ticket", a["ticket"])
        require(
            a.get("instruction")
            and len(a["instruction"].encode()) <= 4096
            and a.get("case")
            and type(a.get("due")) is int
            and c.get("profile", a["profile"]),
            "invalid_lesson",
        )
        return c.put("lesson", safe(a["id"]), dict(a, project=t["project"], active=True, uses=0, bytes=0), 0)
    if op in ("learning.compare", "learning.drift"):
        return compare(c, op, a)
    if op == "learning.scan":
        return maintain(c)
    if op == "learning.report":
        from economy_report import report

        return report(c, a)
    if op == "learning.status":
        attempts = [x for x in c.all("reservation") if x["project"] == a["project"]]
        tickets = [x for x in c.all("ticket") if x["project"] == a["project"]]
        return dict(
            states=dict(collections.Counter(x["state"] for x in tickets)),
            blocked=sum(x["state"] in ("waiting", "suspended") for x in tickets),
            seconds_since_oldest_submission=max(
                [now() - t["created"] for t in tickets if t["state"] == "submitted" and t.get("created")]
                or [0]
            ),
            missing_instruments=sum(
                x["verdict"] == "unavailable" and any(t["id"] == x["ticket"] for t in tickets)
                for x in c.all("trial")
            ),
            incidents=sum(x.get("project") == a["project"] for x in c.all("incident")),
            closed=sum(x["state"] == "completed" for x in tickets),
            attempts=len(attempts),
            retries=len(attempts) - len({x["ticket"] for x in attempts}),
            occupancy=sum(x["debit"]["seconds"] for x in attempts),
            cash=sum(x["debit"]["cash"] for x in attempts),
            corrections=sum(bool(c.get("correction", t["id"])) for t in tickets),
            usage_missing=sum(x.get("coverage") != "reported" for x in attempts),
        )
    return upstream(c, op, a)
