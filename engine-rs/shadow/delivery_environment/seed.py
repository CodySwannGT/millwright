"""Synthetic projects, tickets, proofs and environments for engine-rs/shadow/delivery_environment.
Every request is refused or answered before a container could start: environments name no
container (so stopping one runs nothing) and an instance that is not a container ID (so a
quarantine never addresses one), and their artifacts are absent."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[])
sqlite = {"adapter": "sqlite", "schema": "create table t(x)", "counts": {"t": 1}, "seed": "insert into t values(1)"}
policies = {
    "demo": {},
    "other": {},
    "badimage": {"image": "not-pinned"},
    "listpolicy": [],
    "envlist": {"environment": ["x"]},
    "sqlbad": {"environment": dict(sqlite, counts={"bad-name": 1})},
    "sqlneg": {"environment": dict(sqlite, counts={"t": -1})},
    "sqlbool": {"environment": dict(sqlite, counts={"t": True})},
    "sqlempty": {"environment": dict(sqlite, counts={})},
    "sqlnoschema": {"environment": {"adapter": "sqlite", "counts": {"t": 1}}},
    "sqlseed": {"environment": dict(sqlite, seed=5)},
    "sqlint": {"environment": dict(sqlite, schema=7)},
    "remote": {"remote_target": {"origin": "https://example.invalid"}},
    "badremote": {"remote_target": ["x"]},
    "product": {"product": True, "environment": 3},
}
for name, policy in policies.items():
    c.put("project", name, dict(base, project=name, policy=policy))
c.put("ticket", "t-demo", dict(project="demo", state="ready"))
c.put("ticket", "t-other", dict(project="other", state="ready"))
c.put("ticket", "t-cand", dict(project="demo", state="ready", candidate="cand-1"))
c.put("ticket", "t-cand2", dict(project="demo", state="ready", candidate="cand-2"))
c.put("ticket", "t-remote", dict(project="remote", state="ready", candidate="cand-9"))
c.put("ticket", "t-badremote", dict(project="badremote", state="ready", candidate="cand-9"))
c.put("ticket", "t-product", dict(project="product", state="ready"))
c.put("ticket", "t-orphan", dict(project="vanished", state="ready"))
c.put("ticket", "t-sqlseed", dict(project="sqlseed", state="ready"))
c.put("diagnostic", "d-1", dict(ticket="t-demo", kind="trace"))
c.put("diagnostic", "d-2", dict(ticket="t-other", kind="trace"))
c.put("verified", "demo", dict(candidate="cand-1"))
manifest = dict(artifact="0" * 64, policy=digest({}))
c.put("proof", "p-1", dict(project="demo", ticket="t-demo", passed=True, plan={}, manifest=manifest))
c.put("proof", "p-other", dict(project="other", ticket="t-other", passed=True, plan={}, manifest=manifest))
c.put("proof", "p-noticket", dict(project="demo", passed=True, plan={}, manifest=manifest))
c.put("proof", "p-orphan", dict(project="vanished", ticket="t-demo", passed=True, plan={}, manifest=manifest))
env = dict(candidate="p-1", artifact="a" * 64, project="demo", plan={"clock": None}, baseline="ready",
           container="", instance="i-1", generation=1, state="ready")
c.put("environment", "e-stopped", dict(env, state="stopped"))
c.put("environment", "e-ready", dict(env, instance="i-2", generation=2))
c.put("environment", "e-quar", dict(env, instance="i-3", state="quarantined"))
c.put("environment", "e-exp", dict(env, instance="i-4", state="experimental"))
c.put("environment", "e-badart", dict(env, instance="i-5", artifact=5))
c.put("environment", "e-shortart", dict(env, instance="i-6", artifact="zz"))
noinst = dict(env)
del noinst["instance"]
c.put("environment", "e-noinst", noinst)
c.put("environment", "e-nocand", dict(env, candidate=None, instance="i-7"))
c.put("environment", "e-ghost", dict(env, candidate="p-missing", instance="i-8"))
c.put("environment", "e-free", dict(env, instance="i-9"))
c.put("environment", "e-numinst", dict(env, instance=12))
c.unlock()
c.close()
