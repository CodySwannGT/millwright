"""Synthetic projects, profiles, tickets, reservations, calibrations and capacity controllers for
engine-rs/shadow/economy/*.jsonl. Nothing here starts a process or reads a repository."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402
import economy  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
base = dict(branch="main", repos={}, mirrors={}, dependencies={}, policy={})
for name in ("demo", "other", "calib", "few"):
    c.put("project", name, dict(base, project=name))

fast = {"input": 3, "output": 15, "read": 0.3, "write": 3.75}
c.put("profile", "fast", dict(model="m-fast", provider="claude", enabled=True, price=fast))
c.put("profile", "slow", dict(model="m-slow", provider="codex", enabled=True, price={"input": 0.25, "output": 1.25}))
c.put("profile", "bare", dict(provider="offline", enabled=True))
c.put("profile", "badprice", dict(model="m-bad", price={"input": -1}))
c.put("profile", "strprice", dict(model="m-str", price="cheap"))
c.put("profile", "f", dict(model="m-f", price={"input": 1, "output": 1}))

# A historical estimate adopted for one ticket class (quote uses it).
case = economy._class(dict(project="demo", kind="feature", scope=["app/a.py"]))
c.put("calibration", digest([case, "fast"]), dict(
    adopt=True, profile_revision=1, n=9, factor=2.5,
    median={"input": 12000, "output": 3000, "read": 0, "write": 0}))

pricing = {"m-fast": fast, "m-x": {"input": 1, "output": 2}}
limits = dict(cash=0, seconds=900, compute=900, quota=16, storage=1000, experiments=0)


def reservation(rid, **changes):
    r = dict(project="demo", ticket="t-run", role="implementation", profile="fast", provider="claude",
             model="m-fast", effort=None, requested=dict(model=None, effort=None, mandatory=None),
             profile_revision=1, ticket_revision=1, scopes=["factory", "project:demo", "ticket:t-run"],
             debit=dict(limits), limits=dict(limits), at=1766990000, status="reserved",
             forecast=dict(pricing=pricing, baseline={"input": 15000, "output": 1500}),
             metered=False, comparable="c-run", stratum="s-run", peers={"fast": 1})
    r.update(changes)
    c.put("reservation", rid, r)


c.put("ticket", "t-run", dict(project="demo", state="ready", title="Run"))
c.put("ticket", "t-child", dict(project="demo", state="ready", title="Child", parent="t-run"))
c.put("ticket", "t-elsewhere", dict(project="other", state="ready", title="Elsewhere"))
for rid in ("a-run", "a-seq", "a-cache", "a-link", "a-money", "a-inferred"):
    reservation(rid)
reservation("a-codex", provider="codex", model=None)
reservation("a-done", status="settled", coverage="partial", usage={})

# Enough finished, fully reported tickets of one class for the estimator to be evaluated.
for i in range(14):
    tid = f"t{i}"
    c.put("ticket", tid, dict(project="calib", state="completed" if i % 2 else "done", title=tid))
    usage = {"input": 10000 + 1000 * i + (i % 3) * 377, "output": 2000 + (i % 4) * 500, "read": i * 10}
    reservation(f"r{i}", project="calib", ticket=tid, comparable="c-cal", status="settled",
                coverage="reported", usage=usage, at=1766900000 + 100 * (14 - i) + (i % 5) * 7,
                scopes=["factory", "project:calib", "ticket:" + tid])
# A retry on t1, an incident, a correction, unfinished work and another first route.
reservation("r1b", project="calib", ticket="t1", comparable="c-cal", status="settled", coverage="reported",
            usage={"input": 4000, "output": 900}, ticket_revision=2, at=1766905000)
c.put("incident", "inc-1", dict(ticket="t3"))
c.put("correction", "t4", dict(project="calib"))
c.put("ticket", "t5", dict(project="calib", state="ready", title="t5"))
reservation("r6b", project="calib", ticket="t6", comparable="c-cal", status="settled", coverage="reported",
            usage={"input": 1, "output": 1}, ticket_revision=0, profile="slow")
c.put("ticket", "t-cal", dict(project="calib", state="done", title="late"))
reservation("a-cal", project="calib", ticket="t-cal", comparable="c-cal", status="settled", coverage="partial",
            usage={}, at=1766995000, scopes=["factory", "project:calib", "ticket:t-cal"])

# Too few cases left for a previously adopted estimate.
c.put("ticket", "t-few", dict(project="few", state="done", title="few"))
reservation("a-few", project="few", ticket="t-few", comparable="c-few", status="settled", coverage="partial",
            usage={}, scopes=["factory", "project:few", "ticket:t-few"])
c.put("calibration", digest(["c-few", "fast"]), dict(adopt=True, n=9, profile_revision=1, median={}, factor=1))

# Capacity controllers and one earlier import.
controller = dict(project="demo", floor=1, max=4, rate=10, startup=2, cooldown=30, splittable=True,
                  current=2, changed=0, low=0, cost=0, freshness=30)
c.put("capacity", "seeded", controller)
c.put("capacity", "frozen", dict(controller, current=1, action="admission_control"))
c.put("capacity", "stale", dict(controller, sampled=1766990000))
c.put("capacity", "unhealthy", dict(controller, sample={"healthy": False}))
rows = [{"sku": 1, "quantity": 2}, {"sku": 2, "quantity": 3}]
c.put("import", digest(["demo", "seeded", "job-1"]), dict(
    project="demo", capacity="seeded", revision=1, workers=2, source=digest(rows), snapshot="0" * 64,
    lines=2, distinct=2, started_in=0.001, wall=0.002, throughput=1000.0, slot_seconds=0.004, cash=0,
    cleaned=True))
c.unlock()
c.close()
