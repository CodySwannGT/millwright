"""Synthetic journal for engine-rs/shadow/metrics/*.jsonl: one controller event of each measured
kind, peer pins and a peer page, written through Python's Context on a fresh home before the
twins are copied. Ticket records are written without journal events: every ticket event carries
an economy label, and economy is not in Rust yet."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, canonical, digest  # noqa: E402
import metrics  # noqa: E402

T = 1766990000
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")


def clock(offset):
    os.environ["MW_SHADOW_CLOCK"] = str(T + offset)


def raw(kind, key, data):
    # A record without a journal event (see the module note).
    c.db.execute("insert or replace into records values(?,?,?)",
                 (kind, key, canonical(dict(data, id=key, rev=1, updated=T))))


clock(0)
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
c.put("project", "other", dict(project="other", branch="main", policy={}))
s = c.need("system", "instance")
clock(100)
c.put("system", "instance", dict(s, paused=True, pause_reason="maintenance"))
clock(400)
c.put("system", "instance", dict(s, paused=False, slots=2))
w = c.need("worker", "local")
clock(450)
c.put("worker", "local", dict(w, slots=2, generation=2))
clock(500)
c.event("telemetry", "scheduler", dict(host={"host.free_bytes": 5000, "host.load": 0.75,
                                             "host.peak_bytes": 1024}))
route = dict(project="demo", profile="p1", profile_revision=3, role="implementation",
             provider="openai", model="m-1", comparable="ab" * 32)
for n, (key, ticket) in enumerate((("a1", "t1"), ("a2", "t2"), ("a3", "t1"))):
    clock(600 + n * 10)
    c.put("attempt", key, dict(ticket=ticket, worker="local", generation=2, route=route,
                               ended=T + 700 + n))
clock(700)
c.put("workspace", "a1", dict(project="demo", prepare_seconds=4.5))
c.put("checkpoint_restored", "a1", dict(project="demo", seconds=7))
c.event("worker_span", "a1", dict(project="demo", replay=False, seconds=3.25, assignment_bytes=2048))
c.event("worker_span", "a2", dict(project="demo", replay=True, seconds=1, assignment_bytes=512))
clock(800)
for key, cash, unpriced in (("a1", 0.5, False), ("a2", 1.75, True)):
    c.put("reservation", key, dict(
        project="demo", status="settled", at=T + 700, elapsed=40, slot_elapsed=45,
        observed=dict(outcome="completed", effort="high", model="m-2"), coverage="reported",
        forecast=dict(pricing={"m": [1, 2]}), debit=dict(storage=1024, quota=2, compute=30.5),
        net_cash=cash, equivalent=1.25, unpriced=unpriced,
        usage=dict(input=10, output=20, read=0)))
clock(900)
c.put("candidate", "k1", dict(attempt="a1", source_tree="f" * 40))
tests = [
    dict(rule="r1", state="passed", elapsed=2, controls=[dict(outcome="detected", hits=2),
                                                         dict(outcome="missed")]),
    dict(rule="r2", state="failed", cached=True),
    dict(rule="r3", state="failed", elapsed=1.5),
]
c.put("verification", "v1", dict(project="demo", ticket="t1", candidate="k1", seconds=12,
                                 passed=True, state="passed", manifest=dict(policy="pol"),
                                 tests=tests))
c.put("verification", "v2", dict(project="demo", ticket="t2", seconds=None, passed=False,
                                 state="unavailable"))
clock(1000)
c.put("question", "q1", dict(project="demo", state="pending"))
clock(1300)
c.put("question", "q1", dict(project="demo", state="answered", respondent_kind="human"))
c.put("friction", "f1", dict(project="demo", ticket="t1", history=[
    dict(episode=1, seconds=30, ended=T + 1200, category="held", outcome="ready"),
    dict(episode=2, seconds=5.5, ended=T + 1250, category="capacity", outcome="ready",
         classification="necessary")]))
clock(1400)
row = dict(case="c1", policy="pol", defects=["d1", "d2"], covered=["d1"],
           findings=["d1", "d2", "x"], review_seconds=60)
c.put("quality_case", digest(["c1", "r0"]), dict(project="demo", rule="r0",
                                                 row=dict(row, covered=[], defects=["d1"])))
c.put("quality_case", digest(["c1", "r1"]), dict(project="demo", rule="r1", covered_by="r0", row=row))
c.put("quality_scan", "s1", dict(project="demo", candidate="k1", policy="pol",
                                 seconds={"lint": 2, "types": 3.5}))
c.put("guidance_receipt", "g1", dict(project="demo", ticket="t1", attempt="a1", lesson="l1",
                                     profile="p1", revision=4, bytes=900, acknowledged=True))
c.put("evaluation", "e1", dict(project="demo", ticket="t1", suite="s", seconds=33,
                               result=dict(verdict="better")))
c.put("experiment", "x1", dict(project="demo", state="draft"))
clock(1500)
c.put("experiment", "x1", dict(project="demo", state="running", ticket="t1"))
c.put("incident", "i1", dict(project="demo", ticket="t9"))
c.put("correction", "t9", dict(project="demo", report="fix"))
c.put("observed_delivery", "d1", dict(
    project="demo", proof="1" * 64, producer="peerA", release="r1", verify=dict(tree="b" * 40),
    actor="agent", cause="rollback", state="delivered", recovery=False, human=None, at=T + 1490))
c.put("observed_decision", "d2", dict(
    project="demo", proof="2" * 64, producer="peerB", study="s1", design="agent", case="a" * 64,
    truth="defective", baseline="block", candidate="allow", at=T + 1495))
# Tickets for operator dispositions (no journal events; see the module note).
raw("ticket", "t1", dict(project="demo", state="completed", last_attempt="a3"))
raw("ticket", "t2", dict(project="demo", state="cancelled", last_attempt="a2"))
raw("ticket", "t3", dict(project="other", state="completed", last_attempt="a1"))
raw("ticket", "t4", dict(project="demo", state="running", attempt="a9", last_attempt="a1"))
# Peers: one current factory observer, one stale, one disabled evidence observer with a receipt.
clock(1600)
pin = dict(project="demo", source="factory", enabled=True, metrics=["ci.job_seconds", "attempt.started", "release.verified"],
           freshness=86400, observed=T + 1600, complete=True, sequence=3)
c.put("metric_peer", "pin1", dict(pin, peer="peerhost1"))
c.put("metric_peer", "pin2", dict(pin, peer="peerhost2", observed=T - 90000, metrics=["ci.job_seconds"]))
c.put("metric_peer", "pin3", dict(pin, peer="peerhost3", project="other"))
c.put("metric_peer", "pin4", dict(pin, peer="observer", source="evidence", enabled=False,
                                  receipt="r" * 64))
# The projection reads committed history only.
c.commit()
# A local provider page and a peer page that observe the same CI job, one with another duration.
job = dict(project="demo", metric="ci.job_seconds", id="9001", at=T + 1650, amount=42,
           tags=dict(repository="77", run_id="5", attempt="1", job_id="9001", conclusion="success"))
clock(1700)
metrics.record(c, dict(project="demo", source="github-actions", feed="actions", events=[
    job, dict(job, id="9002", amount=10, tags=dict(job["tags"], job_id="9002"))]))
metrics.record(c, dict(project="demo", source="factory", events=[
    dict(job, source="github-actions", amount=43),
    dict(job, metric="attempt.started", id="peer-a1", amount=1, source="controller",
         tags=dict(ticket="t1", role="implementation"))]), origin="peerhost1", stamp=T + 1700)
c.unlock()
c.close()
