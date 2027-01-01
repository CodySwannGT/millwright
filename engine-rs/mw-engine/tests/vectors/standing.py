"""Vectors for engine/standing.py. Run: python3 -I -B engine-rs/mw-engine/tests/vectors/standing.py"""

import copy
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import CLOCK, Cases

import standing as s

PENDING = ()
cases = Cases("standing")


def objective(**kw):
    o = dict(id="o1", rev=1, project="p", standing=dict(seconds=60), target=0.5, window=3600,
             guardrails=["refund_rate"], stop={"max": 1}, privacy={"k": 5}, denominator="visits",
             metric="orders", cohort="all")
    o.update(kw)
    return o


def profile(**kw):
    p = dict(id="adv", rev=3, authorized=True, enabled=True, metered=False, provider="anthropic",
             roles=["foreman"], expires=CLOCK + 1000)
    p.update(kw)
    return p


ADVISOR = dict(profile="adv", revision=3, until=CLOCK + 500, limit=2, seconds=600)


def add(name, fn, args, rows=None, **kw):
    call = CALLS[fn]
    cases.add(name, fn, args, lambda c: call(c, *copy.deepcopy(args)), rows=rows, pending=PENDING, **kw)


CALLS = {
    "numeric": lambda c, o: s.numeric(o),
    "validate": lambda c, o: s.validate(c, o),
    "index": lambda c: s.index(c),
    "check_event": lambda c, o, row, trial, subject: s.check_event(c, o, row, trial, subject),
    "rows": lambda c, o, *since: s.rows(c, o, *since),
    "rate_window": lambda c, o, events, start, end: (
        lambda r: [r[0], [[k, v] for k, v in r[1].items()], r[2]])(s.rate_window(o, events, start, end)),
    "annotate": lambda c, o, result, start, end: s.annotate(o, result, start, end),
    "blocked": lambda c, o, seen: s.blocked(c, o, lambda other: seen[other["id"]]),
    "experiment_blocker": lambda c, o, *current: s.experiment_blocker(c, o, *current),
    "watch": lambda c, project: s.watch(c, project),
    "advisor_available": lambda c, o: s.advisor_available(c, o),
    "queue_advice": lambda c, gap, check: s.queue_advice(c, gap, check),
    "current_advice": lambda c, task: s.current_advice(c, task),
}

# numeric
for i, o in enumerate([{}, {"standing": {}}, {"standing": {"statistic": "p50"}},
                       {"standing": {"statistic": "rate"}}, {"standing": {"statistic": None}},
                       {"standing": 5}, {"standing": None}]):
    add(f"numeric {i}", "numeric", [o])

# validate
valid = objective()
variants = {
    "valid": valid,
    "standing list": objective(standing=[1]),
    "extra key": objective(standing=dict(seconds=60, other=1)),
    "seconds missing": objective(standing=dict(statistic="rate")),
    "seconds bool": objective(standing=dict(seconds=True)),
    "seconds float": objective(standing=dict(seconds=60.0)),
    "seconds huge": objective(standing=dict(seconds=2**53)),
    "statistic unknown": objective(standing=dict(seconds=60, statistic="p42")),
    "statistic list": objective(standing=dict(seconds=60, statistic=["p50"])),
    "no target": {k: v for k, v in valid.items() if k != "target"},
    "freshness zero": objective(freshness=0),
    "freshness string": objective(freshness="x"),
    "window huge": objective(window=2**53),
    "window missing": {k: v for k, v in valid.items() if k != "window"},
    "no guardrails": objective(guardrails=[]),
    "no stop": objective(stop={}),
    "no privacy": objective(privacy=None),
    "denominator is metric": objective(denominator="orders"),
    "guardrail refund": objective(guardrails=["refund"]),
    "guardrail metric": objective(guardrails=["orders"]),
    "denominator click": objective(denominator="click"),
    "numeric window": objective(standing=dict(seconds=60, statistic="p95")),
    "numeric ok": objective(standing=dict(seconds=60, statistic="p95"), window=0),
    "numeric weighted": objective(standing=dict(seconds=60, statistic="mean"), window=0, weighted=True),
    "guardrails dict": objective(guardrails={"a": 1}),
    "guardrail unhashable": objective(guardrails=[["a"]]),
    "protect not list": objective(standing=dict(seconds=60, protect="o2")),
    "protect duplicate": objective(standing=dict(seconds=60, protect=["o2", "o2"])),
    "protect non-str": objective(standing=dict(seconds=60, protect=[2])),
    "protect self": objective(standing=dict(seconds=60, protect=["o1"])),
    "protect bad id": objective(standing=dict(seconds=60, protect=["a b"])),
    "protect missing": objective(standing=dict(seconds=60, protect=["o9"])),
    "protect other project": objective(standing=dict(seconds=60, protect=["o3"])),
    "protect chain": objective(standing=dict(seconds=60, protect=["o2"])),
    "protect cycle": objective(standing=dict(seconds=60, protect=["o4"])),
    "advisor ok": objective(standing=dict(seconds=60, advisor=ADVISOR)),
    "advisor late": objective(standing=dict(seconds=60, advisor=dict(ADVISOR, until=CLOCK))),
    "advisor keys": objective(standing=dict(seconds=60, advisor=dict(ADVISOR, extra=1))),
    "advisor bool": objective(standing=dict(seconds=60, advisor=dict(ADVISOR, limit=True))),
    "advisor revision": objective(standing=dict(seconds=60, advisor=dict(ADVISOR, revision=4))),
    "advisor profile id": objective(standing=dict(seconds=60, advisor=dict(ADVISOR, profile="../x"))),
}
others = [
    ["objective", "o2", objective(id="o2", standing=dict(seconds=60, protect=["o5"]))],
    ["objective", "o3", objective(id="o3", project="q")],
    ["objective", "o4", objective(id="o4", standing=dict(seconds=60, protect=["o1"]))],
    ["objective", "o5", objective(id="o5", standing=dict(seconds=60, protect=["o2"]))],
    ["profile", "adv", profile()],
    ["project", "p", dict(id="p", policy={})],
]
for name, o in variants.items():
    add(f"validate {name}", "validate", [o], rows=others)
add("validate standing missing", "validate", [{"id": "o1"}], rows=[])

# index and check_event
add("index", "index", [], rows=[])
measured = objective(standing=dict(seconds=60, statistic="p50"), window=0)
sample = dict(kind="orders", cohort="all", amount=3, release="r1")
stored = ["measurement", "m1", dict(objective="o1", revision=1, release="r1", subject="u1",
                                    experiment=None, kind="orders", at=CLOCK - 10)]
for name, (o, row, trial, subject) in {
    "rate": (objective(), sample, None, "u1"),
    "kind": (measured, dict(sample, kind="clicks"), None, "u1"),
    "cohort": (measured, dict(sample, cohort="b"), None, "u1"),
    "amount": (measured, {k: v for k, v in sample.items() if k != "amount"}, None, "u1"),
    "guardrail row": (measured, dict(kind="refund_rate", cohort="all"), None, "u1"),
    "fresh": (measured, sample, None, "u2"),
    "duplicate": (measured, sample, None, "u1"),
    "other trial": (measured, sample, "t1", "u1"),
    "missing release": (measured, {k: v for k, v in sample.items() if k != "release"}, None, "u1"),
    "missing kind": (measured, dict(cohort="all"), None, "u1"),
}.items():
    add(f"check_event {name}", "check_event", [o, row, trial, subject], rows=[stored])

# rows
measurements = [
    ["measurement", f"m{i}", dict(objective=obj, revision=rev, release=rel, subject=sub, kind=kind, at=at)]
    for i, (obj, rev, rel, sub, kind, at) in enumerate([
        ("o1", 1, "r1", "u1", "eligible", 100), ("o1", 1, "r1", "u1", "exposure", 200),
        ("o1", 1, "r1", "u2", "exposure", 300), ("o1", 2, "r1", "u1", "orders", 400),
        ("o2", 1, "r1", "u1", "orders", 500), ("o1", 1, "r1", "u1", "orders", 600),
        ("o1", 1, "r2", "u3", "eligible", 50),
    ])]
for name, args in {
    "all": [objective()], "since rate": [objective(), 250], "since numeric": [measured, 250],
    "since none": [objective(), None], "since high": [objective(), 1000],
}.items():
    add(f"rows {name}", "rows", args, rows=measurements)

# rate_window
events = [dict(release=r, subject=u, kind=k, at=a) for r, u, k, a in [
    ("r1", "u1", "eligible", 100), ("r1", "u1", "exposure", 150), ("r1", "u1", "exposure", 120),
    ("r1", "u2", "exposure", 400), ("r1", "u3", "eligible", 900), ("r1", "u1", "refund_rate", 200),
    ("r1", "u2", "refund_rate", 50), ("r1", "u1", "orders", 300), ("r1", "u2", "orders", 500),
]]
for name, args in {
    "window": [objective(guardrails=["refund_rate", "chargeback"]), events, 90, 500],
    "pending": [objective(), events, 0, 300],
    "empty": [objective(), [], 0, 10],
    "late start": [objective(), events, 1000, 2000],
    "string times": [objective(), [dict(release="r", subject="u", kind="exposure", at="5")], 0, 10],
    "missing subject": [objective(), [dict(release="r", kind="exposure", at=5)], 0, 10],
}.items():
    add(f"rate_window {name}", "rate_window", args)

# annotate
for name, args in {
    "guardrail": [objective(), dict(state="guardrail"), 1, 2],
    "maximize met": [objective(), dict(state="measured", estimate=0.6, direction="maximize"), 1, 2],
    "maximize drift": [objective(), dict(state="measured", estimate=0.4, direction="maximize"), 1, 2],
    "minimize": [objective(), dict(state="measured", estimate=0.4, direction="minimize"), 1, 2],
    "unknown": [objective(standing=dict(seconds=1, statistic="p99")), dict(state="pending"), None, 2],
    "no state": [objective(), {}, 1, 2],
}.items():
    add(f"annotate {name}", "annotate", args)

# blocked
holding = {"standing": {"condition": "holding"}}
drifting = {"standing": {"condition": "drift"}}
unknown = {"standing": {"condition": "unknown"}}
protectors = [
    ["objective", "o2", objective(id="o2", standing=dict(seconds=60, protect=["o5"]))],
    ["objective", "o3", objective(id="o3", project="q", standing=dict(seconds=60))],
    ["objective", "o5", objective(id="o5", standing=dict(seconds=60))],
]
for name, (protect, seen) in {
    "none": ([], {}),
    "holding chain": (["o2"], {"o2": holding, "o5": holding}),
    "drift": (["o2"], {"o2": holding, "o5": drifting}),
    "unknown": (["o2"], {"o2": unknown, "o5": holding}),
    "unavailable": (["o3", "o9"], {}),
    "missing observation": (["o2"], {}),
}.items():
    add(f"blocked {name}", "blocked", [objective(standing=dict(seconds=60, protect=protect)), seen],
        rows=protectors)

# experiment_blocker
for name, args in {
    "no standing": [objective(standing=None)],
    "observe": [objective()],
    "unknown": [objective(), dict(state="measured", standing=dict(condition="unknown"))],
    "guardrail": [objective(), dict(state="guardrail", standing=dict(condition="guardrail"))],
    "holding": [objective(), dict(state="measured", standing=dict(condition="holding"))],
    "drift free": [objective(), dict(state="measured", standing=dict(condition="drift"))],
    "drift protected": [objective(standing=dict(seconds=60, protect=["o2"])),
                        dict(state="measured", standing=dict(condition="drift"))],
    "drift unavailable": [objective(standing=dict(seconds=60, protect=["o3"])),
                          dict(state="measured", standing=dict(condition="drift"))],
}.items():
    add(f"experiment_blocker {name}", "experiment_blocker", args, rows=protectors)

# watch
mission = ["mission", "m1", dict(project="p", active=True)]
inactive = ["mission", "m1", dict(project="p", active=False)]
watched = ["mission_watch", "p", dict(due=5, id="p", rev=1, updated=5)]
for name, rows in {
    "declared": [mission], "monitored": [["objective", "o1", objective()]],
    "already": [mission, watched], "neither": [inactive, watched], "nothing": [],
    "unmonitored": [["objective", "o1", objective(standing=None)]],
}.items():
    add(f"watch {name}", "watch", ["p"], rows=rows)
add("watch other project", "watch", ["q"], rows=[mission, ["objective", "o1", objective()]])

# advisor_available
advised = objective(standing=dict(seconds=60, advisor=ADVISOR))
for name, p in {
    "ok": profile(), "revision": profile(rev=2), "unauthorized": profile(authorized=False),
    "metered": profile(metered=True), "offline": profile(provider="offline"),
    "roles": profile(roles=["worker"]), "projects": profile(projects=["q"]),
    "projects ok": profile(projects=["p"]), "expired": profile(expires=CLOCK),
    "no expiry": {k: v for k, v in profile().items() if k != "expires"},
}.items():
    add(f"advisor_available {name}", "advisor_available", [advised],
        rows=[["profile", "adv", p], ["project", "p", dict(id="p", policy={})]])
add("advisor_available missing", "advisor_available", [advised], rows=[["project", "p", dict(id="p", policy={})]])
add("advisor_available no project", "advisor_available", [advised], rows=[["profile", "adv", profile()]])
# The project may name the agents it allows (policy.profiles).
for name, allowed in {"allowed": ["adv"], "not allowed": ["other"], "none named": []}.items():
    add(f"advisor_available {name}", "advisor_available", [advised],
        rows=[["profile", "adv", profile()], ["project", "p", dict(id="p", policy=dict(profiles=allowed))]])

# queue_advice and current_advice
system = ["system", "instance", dict(uuid="u", paused=False, autonomous=True, slots=1)]
ticket = ["ticket", "t1", dict(id="t1", rev=1, state="submitted")]
project = ["project", "p", dict(id="p", policy={})]
base = [system, ["objective", "o1", advised], ["profile", "adv", profile()], project, ticket]
gap = dict(id="g1", ticket="t1")
check = dict(kind="objective", id="o1", reason="objective_drift", evidence=dict(measurement=dict(
    estimate=1, denominator=2, direction="maximize", breaches=0, period=[1, 2], standing={})))
for name, (rows, g, ch) in {
    "queue": (base, gap, check),
    "manual": ([["system", "instance", dict(uuid="u", paused=False, autonomous=False)], *base[1:]], gap, check),
    "paused": ([["system", "instance", dict(uuid="u", paused=True, autonomous=True)], *base[1:]], gap, check),
    "reason": (base, gap, dict(check, reason="other")),
    "kind": (base, gap, dict(check, kind="mission")),
    "no advisor": ([system, ["objective", "o1", objective()], project, ticket], gap, check),
    "unavailable": ([system, ["objective", "o1", advised], project, ticket], gap, check),
    "ticket revised": ([*base[:4], ["ticket", "t1", dict(id="t1", rev=2, state="submitted")]], gap, check),
    "used up": ([*base, ["advisor_usage", "__key__", dict(count=2)]], gap, check),
    "missing ticket": (base[:4], gap, check),
}.items():
    from core import digest
    rows = [[k, digest(["o1", 1]) if i == "__key__" else i, d] for k, i, d in rows]
    add(f"queue_advice {name}", "queue_advice", [g, ch], rows=rows)

task = dict(monitor=dict(id="o1", revision=1, gap="g1", issue="t1"), profile="adv",
            budget=dict(cash=0, seconds=600))
active_gap = ["mission_gap", "g1", dict(ticket="t1", active=True)]
for name, (rows, t) in {
    "current": ([*base, active_gap], task),
    "revision": ([*base, active_gap], dict(task, monitor=dict(task["monitor"], revision=2))),
    "gap inactive": ([*base, ["mission_gap", "g1", dict(ticket="t1", active=False)]], task),
    "profiles": ([*base, active_gap], dict(task, profiles=["x"])),
    "budget": ([*base, active_gap], dict(task, budget=dict(cash=1, seconds=600))),
    "paused": ([["system", "instance", dict(uuid="u", paused=True, autonomous=True)], *base[1:], active_gap], task),
}.items():
    add(f"current_advice {name}", "current_advice", [t], rows=rows)

cases.write()
