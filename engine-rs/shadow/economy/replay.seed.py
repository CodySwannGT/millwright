"""Synthetic tickets, releases, diagnostics and comparisons for replay.jsonl: `reproduce` and
`diagnostic.*`, served by economy through economy_replay. No container or repository is used."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import replay_bundle  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
rev = "a" * 40
c.put("project", "demo", dict(mirrors={"app": "/nonexistent-mw/app"}, managed=True))
c.put("ticket", "t1", dict(project="demo", candidate="k1"))
c.put("ticket", "t2", dict(project="other"))
c.put("release", "r1", dict(project="demo", manifest=dict(pins={"app": rev})))
c.put("release", "r2", dict(project="other", manifest=dict(pins={"app": rev})))
c.put("candidate", "k1", dict(pins={"app": "c" * 40}, bases={"app": "b" * 40}))
c.put("diagnostic", "d1", dict(ticket="t1", project="demo", revision=rev, size=17, queries=17, count=3))
spec = dict(diagnostic=dict(id="d1", ticket="t1", size=17), refs=dict(candidate="c" * 40), image="x",
            probe="p", peer="q", source={})
c.put("comparison", "b1", dict(spec=spec, state="verified_locally", exposure="pending", evidence=[]))
c.put("comparison", "b2", dict(spec=spec, state="running", exposure="pending", evidence=[],
                                environment=replay_bundle.environment(c)))
c.put("comparison", "b4", dict(spec=spec, state="verified_locally", exposure="pending", evidence=[],
                                environment=replay_bundle.environment(c)))
c.put("replay_status", "b1", dict(exposure="confirmed", followup="f"))
c.put("replay_outcome", "o1", dict(bundle="b1", state="pending"))
c.unlock()
