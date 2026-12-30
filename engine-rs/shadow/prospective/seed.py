"""Synthetic state for engine-rs/shadow/prospective/*.jsonl: tickets for measured efforts, a native
worker session, a sealed effort with its delivery evidence and an observed build, written through
Python's Context before the twins are copied."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402

T = 1767000000
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
c.put("project", "other", dict(project="other", branch="main", policy={}))
pricing = {"m-1": {"input": 1, "output": 2}, "m-2": {"input": 3}}


def ticket(key, project="demo", **extra):
    c.put("ticket", key, dict(dict(project=project, state="submitted", tries=0, title=f"Ticket {key}",
                                   value="Synthetic outcome", acceptance=["Works"], scope=["app/x.py"],
                                   cause=None, dependencies=[], rules=[], forecast=dict(pricing=pricing)),
                              **extra))


for key in ("t1", "t2", "t6", "t7"):
    ticket(key)
ticket("t3", state="running")
ticket("t4", tries=1)
ticket("t5", project="other")
c.put("attempt", "a1", dict(ticket="t9", session="sess-x"))
worker = digest(b"codex/sess-x")
# A sealed effort with one measured interval and confirmed delivery evidence.
ticket("t8", state="refined")
t8 = c.need("ticket", "t8")
work = digest(["demo", "build-8"])
stream = "c" * 64
mark = dict(stream=stream, model="m-1", counts=dict(input=900, output=400))
c.put("effort", "t8", dict(ticket="t8", project="demo", revision=t8["rev"], group="g1", model="m-1",
                            tokens=dict(input=700, output=300), started=T - 900, reference=None,
                            reference_cases=0, probability=0.75, mark=mark, state="sealed",
                            streams=[stream], reviews=[dict(packet="p" * 64, note="n1", previous="n0",
                                                            challenge=False, model="m-1",
                                                            probability=0.5)],
                            receipts=1, sealed=T - 500, tree="d" * 40, build="build-8", work=work))
c.put("external_usage", digest([stream, "x"]), dict(
    ticket="t8", stream=stream, stage="implement", model="m-1", start=dict(input=100, output=50),
    end=dict(input=900, output=400), project="demo", tokens=dict(input=800, output=350),
    api_equivalent=0.0015))
c.put("observed_delivery", digest(["demo", work]), dict(
    project="demo", proof="1" * 64, producer="obs", release="r1", verify=dict(tree="d" * 40),
    actor="agent", cause="none", state="delivered", recovery=False, human=None, at=T - 400))
c.put("metric_peer", "pin-obs", dict(project="demo", peer="obs", source="evidence", enabled=True,
                                      complete=True, observed=T - 100, freshness=86400))
# A build another controller has already observed.
c.put("observed_delivery", digest(["demo", digest(["demo", "build-9"])]), dict(
    project="demo", proof="2" * 64, producer="obs", release="r2", verify=dict(tree="e" * 40),
    actor="agent", cause="none", state="delivered", recovery=False, human=None, at=T - 300))
c.put("fixture", "prospective", dict(worker=worker))
c.commit()
c.unlock()
c.close()
