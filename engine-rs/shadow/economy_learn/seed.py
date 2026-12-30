"""Synthetic projects, tickets, profiles, objectives, experiments, evaluations, lessons and
reservations for engine-rs/shadow/economy_learn/*.jsonl. Both signing keys are written here, once,
so both twins sign with the same key. Standing objectives and their measurements go through
Python's own handler (readiness is not in Rust yet). No container or repository is used."""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, canonical, digest  # noqa: E402
import economy_learn  # noqa: E402
import economy_trials  # noqa: E402

home = Path(os.environ["MW_HOME"]).resolve()
c = Context(home, "seed")
NOW = 1767000000
LATER = NOW + 500000
IMAGE = "registry.local/eval@sha256:" + "a" * 64

for name in ("proposals.pem", "endorsement.pem"):
    key = home / "keys" / name
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(key)], check=True,
                   capture_output=True)
    key.chmod(0o600)

base = dict(branch="main", repos={}, mirrors={}, dependencies={}, policy={"mode": "economical"})
c.put("project", "demo", dict(base, project="demo"))
c.put("project", "other", dict(base, project="other"))

external = dict(provider="external", enabled=True, authorized=True, expires=LATER, image=IMAGE,
                argv=["run"], model="m-x")
c.put("profile", "base", dict(external, model="m-base"))
c.put("profile", "cand", dict(external, model="m-cand"))
c.put("profile", "plain", dict(provider="claude", enabled=True, model="m-plain"))

edits = [{"path": "app/config.json", "replace": "{\"limit\": 5}"}]
c.put("ticket", "t1", dict(project="demo", state="ready", title="One", role="implementation",
                           created=NOW - 5000, scope=["app/**"]))
c.put("ticket", "t2", dict(project="demo", state="completed", title="Two", created=NOW - 9000))
c.put("ticket", "t3", dict(project="demo", state="submitted", title="Three", created=NOW - 7000))
c.put("ticket", "t-other", dict(project="other", state="ready", title="Elsewhere"))
c.put("ticket", "t-exp", dict(project="demo", state="observing", title="Canary", scope=["app/**"],
                              canary=True, experiment="e-live", release="r1", profile="offline",
                              edits=edits))

# A rate objective with a delegation, written as objective.set writes it.
grant = dict(trials=3, plateau=2, until=LATER, investigate=True, change=True, expose=True,
             adopt=True, max_percent=50, minimum=0.05, scope=["app/**"], proactive=True,
             parameters={"limit": [1, 9], "ratio": [0.5, 2.5]}, protected=["frozen"],
             plans=[dict(parameter="limit", value=5, edits=edits)])
spec = dict(project="demo", baseline=0.2, metric="purchase", cohort="all", denominator="visit",
            source="shop", window=3600, min_sample=2, guardrails={"complaint": 1}, privacy="aggregate",
            stop="manual", grant=grant)
o = c.put("objective", "o-grant", dict(spec, id="o-grant"))
c.put("definition", "o-grant-1", dict(o, revision=1))
plain = dict(spec)
plain.pop("grant")
o2 = c.put("objective", "o-plain", dict(plain, id="o-plain"))
c.put("definition", "o-plain-1", dict(o2, revision=1))
o3 = c.put("objective", "o-met", dict(spec, id="o-met", target=0.0, baseline=0.0,
                                     grant=dict(grant, plateau=5, trials=9, proactive=False)))

# Experiments: proposed, closed, expired, live on a canary release, and one at an existing key.
def experiment(eid, **changes):
    e = dict(project="demo", objective="o-grant", revision=1, parameter="limit", value=3, plan=None,
             state="proposed", ticket="t1", cohort="all", until=LATER)
    e.update(changes)
    return c.put("experiment", eid, e)


experiment("e-prop")
experiment("e-closed", state="accepted")
experiment("e-old", until=NOW - 10)
experiment("e-stale", revision=7)
experiment(digest(["o-grant", 1, "limit", 4]), value=4)
experiment("e-fail-1", state="regression", objective="o-met")
experiment("e-fail-2", state="withdrawn", objective="o-met")

casebook = c.blob(canonical([{"input": "q"}]).encode())
evidence = c.blob(canonical([{"case": "c"}]).encode())
c.put("suite", "s1", dict(kind="experiment", batch="ev1", until=LATER, state="finished", lesson=None,
                          due=LATER, experiment="e-live", evaluator=economy_trials.fingerprint(),
                          profiles={"base": 1, "cand": 1}, metric="distance"))
c.put("evaluation", "ev1", dict(project="demo", target="t-exp", ticket="t-exp", suite="s1",
                                result={"verdict": "accepted"}, evaluator=economy_trials.fingerprint(),
                                profiles={"base": 1, "cand": 1}, casebook=casebook, evidence=[evidence],
                                seconds=12, pairs=8))
c.put("evaluation", "ev2", dict(project="demo", target="t1", suite="s1", result={"verdict": "unavailable"},
                                evaluator="x", profiles={}, casebook=casebook, evidence=[], seconds=3))
experiment("e-live", state="canary", ticket="t-exp", release="r1", percent=20, started=NOW - 100,
           evaluation="ev1", plan=digest(edits), health=dict(event="ok", at=NOW - 50))
c.put("deployment", "demo", dict(pending="r1", active="r0"))
c.put("release", "r0", dict(project="demo", state="active", manifest={"ticket": "t2"}))
c.put("release", "r1", dict(project="demo", state="canary", exposure=20, flag={"expires": LATER},
                            manifest={"ticket": "t-exp", "previous": "r0", "intent": [], "pins": {}},
                            receipt="rc"))
c.put("release", "r-gone", dict(project="demo", state="withdrawn", manifest={}))
experiment("e-gone", release="r-gone")

# A standing rate objective and a standing numeric objective, through Python's handler.
def owner(op, args):
    return economy_learn.handle(c, op, args)


standing = dict(spec, target=0.3, standing=dict(seconds=86400))
standing.pop("grant")
owner("objective.set", dict(standing, id="o-stand", project="demo"))
owner("objective.set", dict(standing, id="o-num", metric="latency", window=0,
                            standing=dict(seconds=86400, statistic="p50")))
events = []
for i, person in enumerate(("ann", "bob", "cyd")):
    t = NOW - 7200 + 60 * i
    events += [dict(id=f"el-{person}", subject=person, cohort="all", kind="eligible", at=t, release="v1",
                    source="shop"),
               dict(id=f"ex-{person}", subject=person, cohort="all", kind="exposure", at=t + 1,
                    release="v1", source="shop"),
               dict(id=f"vi-{person}", subject=person, cohort="all", kind="visit", at=t + 2,
                    release="v1", source="shop")]
events.append(dict(id="pu-ann", subject="ann", cohort="all", kind="purchase", at=NOW - 7000,
                   release="v1", source="shop"))
events.append(dict(id="co-bob", subject="bob", cohort="all", kind="complaint", at=NOW - 6900,
                   release="v1", source="shop"))
owner("objective.record", dict(id="o-stand", revision=1, events=events))
samples = [dict(id=f"la-{i}", subject=f"s{i}", cohort="all", kind="latency", at=NOW - 3000 + i,
                release="v1", source="shop", amount=100 + 7 * i) for i in range(5)]
owner("objective.record", dict(id="o-num", revision=1, events=samples))

# Lessons, guidance suites and a route choice.
c.put("lesson", "l1", dict(project="demo", profile="base", instruction="Be brief", case="c1", due=LATER,
                           active=True, uses=0, acknowledged_revision=1))
c.put("lesson", "l2", dict(project="demo", profile="base", instruction="Cite", case="c2", due=LATER,
                           active=False, uses=0, acknowledged_revision=9, decisions=2))
c.put("lesson", "l-other", dict(project="other", profile="base", instruction="x", case="c3", due=LATER,
                                active=True))

# Reservations, environments, incidents, schedules and restrictions for learning.status and scan.
limits = dict(cash=0, seconds=900, compute=900, quota=16, storage=1000, experiments=0)
for i, (tid, status) in enumerate((("t1", "settled"), ("t1", "settled"), ("t2", "reserved"))):
    c.put("reservation", f"a{i}", dict(project="demo", ticket=tid, profile="base", comparable="cmp",
                                        status=status, at=NOW - 4000 + 10 * i, debit=dict(limits),
                                        ticket_revision=i, profile_revision=1,
                                        metered=i == 1, actual={"cash": 0} if i == 2 else {},
                                        equivalent=0.25 * i, coverage="reported" if i else "partial",
                                        observed={"outcome": "interrupted"} if i == 2 else {}))
c.put("calibration", digest(["cmp", "base"]), dict(adopt=True, n=9, profile_revision=1, median={}, factor=1))
c.put("environment", "env1", dict(project="demo", state="ready", attestation="x", baseline="docker",
                                  plan={"policy": digest({"mode": "economical"})}))
c.put("environment", "env2", dict(project="demo", state="ready", plan={"policy": "old"}))
c.put("environment", "env3", dict(project="demo", state="failed"))
c.put("incident", "inc1", dict(project="demo", ticket="t2"))
c.put("correction", "t1", dict(project="demo"))
c.put("schedule", "tick", dict(stage="success", time=NOW - 60))
c.put("schedule", "old", dict(stage="failed", time=NOW - 200000))
c.put("restriction", "x1", dict(project="demo", active=True, profile="cand"))
c.put("restriction", "x2", dict(project="demo", active=False, profile="base"))
c.put("trial", "tr1", dict(verdict="unavailable", ticket="t1"))
c.unlock()
c.close()
