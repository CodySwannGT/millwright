"""Synthetic attempts, environments, proofs and inspection grants for engine-rs/shadow/access: run
by run.sh with the checkout root, on a fresh home, before the twins are copied."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
now = int(os.environ["MW_SHADOW_CLOCK"])
c.put("project", "demo", dict(policy={}, missions=[]))
c.put("ticket", "t1", dict(project="demo", title="first", state="running"))
c.put("ticket", "t2", dict(project="demo", title="second", state="ready"))
c.put("worker", "w1", dict(enabled=True, generation=3))
c.put("worker", "w2", dict(enabled=False, generation=1))
c.put("attempt", "a1", dict(ticket="t1", worker="w1", generation=3, state="active", started=1))
c.put("attempt", "a2", dict(ticket="t2", worker="w1", generation=3, state="active", started=2))
c.put("attempt", "a3", dict(ticket="t1", worker="w2", generation=1, state="active", started=3))
c.put("candidate", "cand1", dict(attempt="a1"))
c.put("candidate", "cand2", dict(attempt="a2"))
c.put("environment", "e1", dict(state="ready", candidate="cand1", generation=2))
c.put("environment", "e2", dict(state="stopped", candidate="cand1", generation=1))
c.put("environment", "e3", dict(state="ready", candidate="cand2", generation=1))
public, archive, cached, private = (c.blob(x) for x in (b"public log", b"source archive", b"cached run", b"private"))
c.put("workspace", "a1", dict(candidate="cand1"))
c.put("workspace", "a3", dict(candidate=None))
c.put("proof", "cand1", dict(evidence=[public, archive, cached, private], manifest=dict(artifact=archive),
                             intermediate=[dict(checks=[dict(artifact=cached)])], private_evidence=[private]))
base = dict(project="demo", ticket="t1", attempt="a1", generation=3, actor="ana", service="web",
            actions=["evidence", "status", "preview", "context"], expires=now + 3600, enabled=True,
            environment="e1", env_generation=2)
for token, changes in (("known", {}), ("old", dict(expires=now - 1)), ("off", dict(enabled=False)),
                       ("stale", dict(generation=2)), ("narrow", dict(actions=["status"])),
                       ("other", dict(attempt="a3", generation=1)), ("float", dict(expires=now + 99.5))):
    c.put("access", digest("inspect:" + token), dict(base, **changes))
c.unlock()
c.close()
