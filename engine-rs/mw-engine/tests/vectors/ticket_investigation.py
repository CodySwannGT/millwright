"""Vectors for engine/ticket_investigation.py.
Run: python3 -I -B engine-rs/mw-engine/tests/vectors/ticket_investigation.py"""

import copy
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from common import Cases  # noqa: E402

import ticket_investigation as ti  # noqa: E402

PENDING = ()
cases = Cases("ticket_investigation")

CALLS = {
    "validate": lambda c, policy: ti.validate(policy),
    "mapped_outcomes": lambda c, review, signals: ti.mapped_outcomes(review, signals),
    "suggest": lambda c, p, t, signals: ti.suggest(p, t, signals),
    "draft": lambda c, p, t, *rest: ti.draft(p, t, *rest),
    "episode_for": lambda c, t: ti.episode_for(c, t),
    "witnessed": lambda c, t, episode: ti.witnessed(c, t, episode),
    "missing_inputs": lambda c, t: ti.missing_inputs(c, t),
    "current": lambda c, p, t: ti.current(c, p, t),
    "query": lambda c, t, report: ti.query(t, report),
    "index_links": lambda c: ti.index_links(c),
    "linked": lambda c, signal: ti.linked(c, signal),
    "tracker_signals": lambda c, p, t: ti.tracker_signals(c, p, t),
}


def add(name, fn, args, rows=None):
    call = CALLS[fn]
    cases.add(name, fn, args, lambda c: call(c, *copy.deepcopy(args)), rows=rows, pending=PENDING)


RULE = dict(match=dict(route="web", service="api"), outcome="checkout works")
REVIEW = dict(bindings={"checkout works": ["e2e"]}, signals=[RULE])

# validate
for name, policy in {
    "empty": {}, "review list": dict(review=[]), "bindings list": dict(review=dict(bindings=[])),
    "ok": dict(review=REVIEW), "signals dict": dict(review=dict(signals={})),
    "too many": dict(review=dict(bindings={"x": ["a"]}, signals=[dict(match=dict(route="a", service="b"),
                                                                       outcome="x")] * 65)),
    "rule keys": dict(review=dict(REVIEW, signals=[dict(RULE, extra=1)])),
    "match missing service": dict(review=dict(REVIEW, signals=[dict(RULE, match=dict(route="web"))])),
    "match extra": dict(review=dict(REVIEW, signals=[dict(RULE, match=dict(route="w", service="s", x="1"))])),
    "match blank": dict(review=dict(REVIEW, signals=[dict(RULE, match=dict(route=" ", service="s"))])),
    "match metric": dict(review=dict(REVIEW, signals=[dict(RULE, match=dict(route="w", service="s",
                                                                              metric="m"))])),
    "outcome blank": dict(review=dict(REVIEW, signals=[dict(RULE, outcome="  ")])),
    "unbound": dict(review=dict(bindings={}, signals=[RULE])),
    "empty binding": dict(review=dict(bindings={"checkout works": []}, signals=[RULE])),
    "rule not dict": dict(review=dict(REVIEW, signals=["x"])),
    "match list": dict(review=dict(REVIEW, signals=[dict(RULE, match=["route", "service"])])),
}.items():
    add(f"validate {name}", "validate", [policy])

# mapped_outcomes
sig = dict(route="web", service="api", environment="prod")
other = dict(route="web", service="db")
review2 = dict(signals=[RULE, dict(match=dict(route="web", service="db"), outcome="db ok")])
for name, args in {
    "one": [REVIEW, [sig]], "none": [REVIEW, [other]], "two": [review2, [sig, other]],
    "empty": [{}, [sig]], "no signals": [REVIEW, []],
}.items():
    add(f"mapped_outcomes {name}", "mapped_outcomes", args)

# suggest
policy = dict(review=REVIEW, checks=[dict(id="e2e", compare_paths=["app/src/checkout.py", "app/tests/t.py"])])
project = dict(id="p", rev=2, policy=policy, mirrors={"app": "/m/app"})
ticket = dict(id="t1", title="checkout works", acceptance=[], scope=[], value="v", state="submitted",
              project="p")
for name, (p, t, signals) in {
    "complete": (project, dict(ticket, acceptance=["a"], scope=["x"]), []),
    "title claim": (project, ticket, []),
    "signal claim": (project, dict(ticket, title="t", episode="e", value="t"), [sig]),
    "ambiguous": ({**project, "policy": dict(policy, review=review2)}, ticket, [sig, other]),
    "unmapped": (project, ticket, [other]),
    "no binding": (project, dict(ticket, title="other"), []),
    "two checks": ({**project, "policy": dict(policy, checks=policy["checks"] * 2)}, ticket, []),
    "bad paths": ({**project, "policy": dict(policy, checks=[dict(id="e2e", compare_paths="x")])}, ticket, []),
    "outside mirror": ({**project, "mirrors": {}}, ticket, []),
    "glob": ({**project, "policy": dict(policy, checks=[dict(id="e2e", compare_paths=["app/*.py"])])},
             ticket, []),
    "dotdot": ({**project, "policy": dict(policy, checks=[dict(id="e2e", compare_paths=["app/../x"])])},
               ticket, []),
    "unprintable": ({**project, "policy": dict(policy, checks=[dict(id="e2e", compare_paths=["app/a\u200b"])])},
                    ticket, []),
    "omit private": ({**project, "policy": dict(policy, omit_private={"app/tests/t.py": 1})}, ticket, []),
    "allowed scope": ({**project, "policy": dict(policy, allowed_scope=["app/"])}, ticket, []),
    "scoped already": (project, dict(ticket, scope=["x"]), []),
    "assertion path": ({**project, "policy": dict(policy, review=dict(bindings={}))},
                       dict(ticket, verification={"checkout works": {"path": "app/x.py"}}), []),
    "assertion required": ({**project, "policy": dict(policy, review=dict(bindings={}, require_bindings=True))},
                           dict(ticket, verification={"checkout works": {"path": "app/x.py"}}), []),
    "assertion exists": ({**project, "policy": dict(policy, review=dict(bindings={}))},
                         dict(ticket, verification={"checkout works": {"path": "app/x.py", "exists": True}}), []),
    "many paths": ({**project, "policy": dict(policy, checks=[dict(id="e2e", compare_paths=[
        f"app/{i}.py" for i in range(17)])])}, ticket, []),
    "missing title": (project, {k: v for k, v in ticket.items() if k != "title"}, []),
}.items():
    add(f"suggest {name}", "suggest", [p, t, signals])

# draft
for name, args in {
    "plain": [project, ticket],
    "signal": [project, ticket, [dict(sig, metric="latency", id="s1", extra="x")]],
    "advisory": [project, ticket, [dict(advisory="GHSA-1", id="s2")]],
    "no target": [project, ticket, [dict(id="s3")]],
    "held": [project, dict(ticket, hold=True)],
    "closed": [project, dict(ticket, state="completed")],
    "external closed": [project, dict(ticket, external_closed=True, signal_hold=True)],
    "episode": [project, dict(ticket, episode="e1")],
    "gaps": [project, dict(ticket, value="", acceptance=[], scope=[])],
    "episode value": [project, dict(ticket, episode="e1", value="checkout works"), [sig]],
    "source changed": [project, dict(ticket, source_changed=True)],
    "recovered": [project, ticket, [], dict(recovered=True)],
    "count": [project, ticket, [sig], dict(count=3)],
    "source fields": [project, dict(ticket, source="tracker", external="X-1", tracker_revision=2)],
    "prd": [project, dict(ticket, prd=True)],
    "missing state": [project, {k: v for k, v in ticket.items() if k != "state"}],
}.items():
    add(f"draft {name}", "draft", args)

# episode_for and witnessed
episode = dict(id="e1", rev=2, project="p", ticket="t1", latest="s2", at=50, first=10, count=3,
               recovered=False, recent=["s1", "s2"],
               sources={"a": dict(signal="s1", at=40), "b": dict(signal="s9", at=45, recovered=True)})
signal_rows = [
    ["signal", "s1", dict(id="s1", project="p", ticket="t1", episode="e1", disposition="episode", at=40,
                          route="web", service="api")],
    ["signal", "s2", dict(id="s2", project="p", ticket="t1", episode="e1", disposition="episode", at=50,
                          service="api", metric="errors")],
    ["signal", "s3", dict(id="s3", project="p", ticket="t1", episode="e1", disposition="ignored", at=60)],
]
rows = [["episode", "e1", episode], *signal_rows]
for name, t in {
    "pointer": dict(ticket, episode="e1"), "dedup": dict(ticket, kind="incident", dedup="e1"),
    "other ticket": dict(ticket, id="t2", episode="e1"), "missing": dict(ticket, episode="e9"),
    "not str": dict(ticket, episode=5), "none": ticket,
}.items():
    add(f"episode_for {name}", "episode_for", [t], rows=rows)
for name, (t, ep) in {
    "latest": (ticket, episode), "none": (ticket, None), "no latest": (ticket, dict(episode, latest=None)),
    "stale": (ticket, dict(episode, at=49, sources={})), "source": (ticket, dict(episode, latest="s3")),
    "other project": (dict(ticket, project="q"), episode),
}.items():
    add(f"witnessed {name}", "witnessed", [t, ep], rows=rows)

# missing_inputs
for name, t in {
    "none": dict(ticket, acceptance=["a"]),
    "given": dict(ticket, acceptance=["a", "b"], value="use 42 here",
                  verification={"a": {"equals": "42"}, "b": {"contains": "zz"}}),
    "quoted": dict(ticket, acceptance=["a"], instructions='set "x" now', verification={"a": {"equals": "x"}}),
    "in claim": dict(ticket, acceptance=["needs 7"], verification={"needs 7": {"equals": "7"}}),
    "number": dict(ticket, acceptance=["a"], value="5", verification={"a": {"equals": 5}}),
    "empty literal": dict(ticket, acceptance=["a"], verification={"a": {"equals": ""}}),
    "rules": dict(ticket, acceptance=["a"], rules=["r1"], verification={"a": {"equals": "x"}}),
    "no acceptance": {k: v for k, v in ticket.items() if k != "acceptance"},
}.items():
    add(f"missing_inputs {name}", "missing_inputs", [t], rows=[])

# current
links = [["signal", f"l{i}", dict(id=f"l{i}", project="p", ticket="t1", disposition="linked",
                                  route="web", service="api" if i % 3 else "db", at=i)] for i in range(11)]
for name, (p, t, extra) in {
    "episode": (project, dict(ticket, episode="e1"), rows),
    "episode unwitnessed": (project, dict(ticket, episode="e1"), [["episode", "e1", dict(episode, latest="s3")],
                                                                    *signal_rows]),
    "legacy episode": (project, dict(ticket, kind="incident", dedup="e1"),
                       [["episode", "e1", {k: v for k, v in episode.items() if k != "recent"}], *signal_rows]),
    # A ticket always has a role (work.submit sets it). The ones above lack it, and a ticket with
    # an episode now asks ticket_start.steady, which reads it: KeyError in Python and Rust alike.
    "episode with role": (project, dict(ticket, episode="e1", role="implementation"), rows),
    "legacy episode with role": (project, dict(ticket, kind="incident", dedup="e1", role="implementation"),
                                 [["episode", "e1", {k: v for k, v in episode.items() if k != "recent"}],
                                  *signal_rows]),
    "external": (project, dict(ticket, external="X-1"), links[:3]),
    "external many": ({**project, "policy": dict(policy, review=review2)}, dict(ticket, external="X-1"), links),
    "nothing": (project, ticket, []),
}.items():
    add(f"current {name}", "current", [p, t], rows=extra)

# query
add("query hints", "query", [ticket, dict(signals=[dict(service="api", metric="m"), dict(service="api"),
                                                    dict(advisory="A")])])
add("query none", "query", [ticket, dict(signals=[])])
add("query number", "query", [ticket, dict(signals=[dict(metric=5)])])

# index_links, linked, tracker_signals
add("index_links", "index_links", [], rows=[])
add("linked ticket", "linked", [dict(ticket="t1", disposition="linked")], rows=[])
add("linked other", "linked", [dict(ticket="t1", disposition="episode")], rows=[])
add("linked missing", "linked", [dict(ticket="t1")], rows=[])
for name, (p, extra) in {
    "few": (project, links[:3]), "many": (project, links),
    "many two outcomes": ({**project, "policy": dict(policy, review=review2)}, links),
    "metric rule": ({**project, "policy": dict(policy, review=dict(signals=[dict(
        match=dict(route="web", service="api", metric="m"), outcome="x")]))}, links),
}.items():
    add(f"tracker_signals {name}", "tracker_signals", [p, dict(ticket, external="X-1")], rows=extra)

cases.write()
