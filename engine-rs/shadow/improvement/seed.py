"""Synthetic projects, tickets, isolated evaluator profiles, journal events behind one metric
fact, and prepared, pilot and closed interventions for engine-rs/shadow/improvement/*.jsonl.
Written through Python's Context; nothing here starts a process or reads a repository."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, canonical, digest  # noqa: E402
import improvement  # noqa: E402

T = 1766990000
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")


def clock(offset):
    os.environ["MW_SHADOW_CLOCK"] = str(T + offset)


clock(0)
c.put("project", "demo", dict(project="demo", branch="main", policy={}, repos={}, mirrors={}))
c.put("project", "other", dict(project="other", branch="main", policy={}, repos={}, mirrors={}))
c.put("ticket", "t1", dict(project="demo", state="ready", title="One", role="implementation",
                           kind="feature", scope=["app/a.py"]))
c.put("ticket", "t-other", dict(project="other", state="ready", title="Elsewhere"))
image = "registry.local/eval@sha256:" + "b" * 64
for name in ("base", "cand"):
    c.put("profile", name, dict(provider="external", enabled=True, authorized=True, expires=T + 900000,
                                image=image, argv=["run"], model="m-" + name))
c.put("profile", "plain", dict(provider="claude", enabled=True, model="m-plain"))
clock(500)
c.event("worker_span", "a1", dict(project="demo", replay=False, seconds=3.25, assignment_bytes=2048))
c.event("worker_span", "a2", dict(project="demo", replay=True, seconds=1, assignment_bytes=512))
# Repeated checks of one tree, a known-outcome verification failure and a reserved attempt.
c.put("candidate", "k1", dict(attempt="a1", source_tree="tree1"))
c.put("candidate", "k2", dict(attempt="a2", source_tree="tree2"))
for n, (cand, seconds, passed) in enumerate((("k1", 30, True), ("k1", 42.5, False), ("k2", 7, True),
                                             ("k1", None, False))):
    clock(510 + n)
    c.put("verification", f"v{n}", dict(project="demo", ticket="t1", candidate=cand, seconds=seconds,
                                        state="passed" if passed else "failed", passed=passed))
c.put("objective", "o1", dict(project="demo", metric="purchase", min_sample=3, target=0.2))
c.put("objective", "o2", dict(project="other", metric="purchase", min_sample=3))
c.put("reservation", "r1", dict(project="demo", ticket="t1", status="reserved", at=T + 520,
                                debit=dict(cash=1.5, seconds=120, experiments=1)))
c.put("reservation", "r2", dict(project="other", ticket="t-other", status="reserved", at=T + 520,
                                debit=dict(cash=0, seconds=60)))
clock(600)
c.unlock()  # the metric store reads committed journal rows
c.lock()
# The ticket.created fact for t1 is what a plan observes (metric "ticket.created").
with __import__("metric_store").opened(c, __import__("metrics").definition()) as (db, progress):
    ref, fact = db.execute("SELECT ref, hash FROM facts WHERE project='demo' AND metric='ticket.created'").fetchone()
book = c.blob(canonical([{"input": f"q{i}", "expected": i} for i in range(4)]).encode())
policy = c.need("project", "demo")["rev"]
far = T + 900000


def suite(sid, *states, **changes):
    for state in states:
        old = c.get("suite", sid)
        s = c.put("suite", sid, dict(old or dict(kind="route", ticket="t1", baseline="base", candidate="cand",
                                                metric="elapsed", until=far, casebook=book, repeats=2, runs=4,
                                                project="demo", profiles={"base": 1, "cand": 1}, due=T),
                                     state=state, **changes))
    return s


def plan(pid, suite_revision, **changes):
    p = dict(project="demo", policy=policy, ticket="t1", ticket_revision=1, route="route-1", metric="ticket.created",
             ref=ref, observation=fact, hypothesis="Shorter prompts", minimum=0.05,
             evaluator=improvement._fingerprint(), controls={}, profiles={"base": 1, "cand": 1}, score="elapsed",
             baseline="base", candidate="cand", count=4, repeats=2, ceiling=136, cash=0,
             grant=dict(automatic=False, pilot=False, until=far, seconds=500), state="prepared",
             suite_revision=suite_revision, book=book, batches=[], seconds=0)
    p.update(changes)
    return c.put("improvement", pid, p)


plan("imp-busy", suite("imp-busy", "running", expires=far)["rev"])
plan("imp-int", suite("imp-int", "prepared", "running", expires=T + 5)["rev"] - 1)
plan("imp-gone", suite("imp-gone", "prepared", "interrupted", expires=T + 5)["rev"] - 1)
plan("imp-stale", suite("imp-stale", "prepared", "prepared")["rev"] - 1)
plan("imp-exp", suite("imp-exp", "prepared")["rev"], grant=dict(automatic=True, pilot=True, until=1767000003,
                                                                  seconds=500))
plan("imp-env", suite("imp-env", "prepared")["rev"], policy=99)
plan("imp-tkt", suite("imp-tkt", "prepared")["rev"], ticket_revision=5)
plan("imp-fpr", suite("imp-fpr", "prepared")["rev"], evaluator="0" * 64)
plan("imp-obs", suite("imp-obs", "prepared")["rev"], observation="0" * 64)
plan("imp-ready", suite("imp-ready", "prepared")["rev"], batches=["ev-a"], seconds=12)
plan("imp-paused", suite("imp-paused", "prepared")["rev"])
plan("imp-done", suite("imp-done", "prepared", "finished")["rev"], state="accepted", verdict="accepted",
     summary={"relative_gain": 0.25})
c.put("choice", "route-1", dict(profile="cand", revision=1, until=far, stage="observing", evaluation="ev-p",
                                reason=None, project="demo"))
c.put("choice", "route-2", dict(profile=None, revision=1, until=T, stage="reverted", evaluation="ev-q"))
c.put("choice", "route-3", dict(profile="cand", revision=1, until=T + 5, stage="pilot", evaluation="ev-r"))
plan("imp-pilot", 1, state="pilot", evaluation="ev-p")
plan("imp-pilot2", 1, state="pilot", evaluation="ev-p", route="route-2")
plan("imp-pilot3", 1, state="pilot", evaluation="ev-q", route="route-2")
plan("imp-pilot4", 1, state="pilot", evaluation="ev-r", route="route-3")
plan("imp-other", 1, project="other", state="withdrawn")
c.unlock()
c.close()
