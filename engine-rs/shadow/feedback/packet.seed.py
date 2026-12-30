"""Tickets for engine-rs/shadow/feedback/packet.jsonl: handoff packets with pinned decisions (in force,
future with an earlier revision in the journal, withdrawn, other project), a PRD, notes, usage,
attempts, checks, incidents, a correction and an effort. Synthetic data only."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(branch="main", policy={}, repos={}, mirrors={}, dependencies={}))
c.put("decision", "d-live", dict(project="demo", answer={"x": 1}))
c.put("decision", "d-live", dict(project="demo", answer={"x": 2}), 1)
c.put("decision", "d-later", dict(project="demo", answer={"y": 1}, effective=1))
c.put("decision", "d-later", dict(project="demo", answer={"y": 2}, effective=1999999999), 1)
c.put("decision", "d-future", dict(project="demo", answer={}, effective=1999999999))
c.put("decision", "d-gone", dict(project="demo", answer={}, withdrawn=True))
c.put("decision", "d-other", dict(project="other", answer={}))
c.put("prd", "prd-1", dict(project="demo", title="P"))
full = dict(project="demo", title="T", value="V", acceptance=["a"], scope=["app/x.py"], state="ready",
            cause=None, dependencies=[], version=2, checkpoint="cp", release=None)
c.put("ticket", "t-full", dict(full, rules=["d-live", "d-later", "d-future", "d-gone", "d-other", "d-none"],
                              prd="prd-1", candidate="k1"))
c.put("ticket", "t-plain", dict(full, rules=[]))
c.put("ticket", "t-badprd", dict(full, rules=[], prd="prd-missing"))
c.put("ticket", "t-notitle", dict({k: v for k, v in full.items() if k != "title"}, rules=[]))
c.put("ticket", "t-norules", {k: v for k, v in full.items()})
c.put("handoff", "h1", dict(ticket="t-full", kind="next", summary="s", evidence=["e"], session="w1", revision=1,
                            version=2, share=True, project="demo"))
c.put("handoff", "h2", dict(ticket="t-full", kind="failed", summary="f", evidence=["e"], revision=1, version=1))
c.put("external_usage", "x1", dict(ticket="t-full", stream="b" * 64, stage="plan", tokens={"input": 3, "output": 1},
                                   api_equivalent=0.5, project="demo"))
c.put("reservation", "r1", dict(ticket="t-full", profile="fast", model="m", effort="high", status="settled",
                                coverage="reported", extra=1))
c.put("verification", "v1", dict(ticket="t-full", passed=True, run="run-1", manifest={}))
c.put("incident", "i1", dict(ticket="t-full", state="open"))
c.put("correction", "t-full", dict(ticket="t-full"))
c.put("effort", "t-full", dict(ticket="t-full", stage="plan"))
c.unlock()
c.close()
