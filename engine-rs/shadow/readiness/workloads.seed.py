"""Qualification probes and near misses for `list` with workloads. Clock: request N runs at 1767000000 + 10 * N."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")


def probe(name, tickets=1, commission=True, **extra):
    c.put("project", name, dict(project=name, policy={}, gaps=[], repos={}, mirrors={}, managed=True, **extra))
    c.put("decision", name, dict(project=name, scope="disposable", source="q-" + name))
    c.put("question", "q-" + name, dict(project=name, state="answered", evidence=["commission"],
                                        tickets=["t-" + name], rule="disposable"))
    c.put("ticket", "t-" + name, dict(project=name, state="completed", attempt=None, tries=1,
                                      last_attempt="a-" + name, version=0, cause="qualification",
                                      proofs=[dict(candidate="c-" + name)]))
    for n in range(1, tickets):
        c.put("ticket", f"t-{name}-{n}", dict(project=name, state="submitted"))
    attempt = dict(ticket="t-" + name, state="completed", version=0, reason="qualification")
    if commission is not None:
        attempt["commission"] = commission
    c.put("attempt", "a-" + name, attempt)
    c.put("candidate", "c-" + name, dict(attempt="a-" + name))


probe("probe")
probe("legacy", commission=None)
probe("busy", tickets=2)
probe("unconfirmed", commission="yes")
probe("tracked", tracker="board")
probe("declared")
c.put("mission", "m-declared", dict(name="m", project="declared", title="t", active=False, needs=[]))
probe("asked")
c.put("question", "q-pending", dict(project="asked", state="pending", rule="r"))
probe("measured")
c.put("objective", "o-measured", dict(project="measured"))
c.put("project", "plain", dict(project="plain", policy={}, gaps=[], repos={}, mirrors={}))
c.unlock()
c.close()
