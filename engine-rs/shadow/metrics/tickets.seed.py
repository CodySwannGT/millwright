"""Ticket lifecycles for engine-rs/shadow/metrics/tickets.jsonl: authorization, holds, retries,
checkpoints, every terminal state, a verified release and a later escape."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

T = 1766990000
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")


def at(offset):
    os.environ["MW_SHADOW_CLOCK"] = str(T + offset)


at(0)
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
base = dict(project="demo", area="api", kind="bug", scope=["b", "a"], dependencies=["x"],
            created=T, frozen=dict(api_equivalent=0.25))
# t1: queued, authorized, held, released, started, checkpointed, retried, completed with a release.
at(10)
c.put("ticket", "t1", dict(base, state="queued", risk="routine"))
at(20)
c.put("ticket", "t1", dict(base, state="queued", risk="routine", authorized=True))
at(30)
c.put("ticket", "t1", dict(base, state="queued", risk="routine", authorized=True, hold="review"))
at(90)
c.put("ticket", "t1", dict(base, state="queued", risk="routine", authorized=True))
at(100)
c.put("ticket", "t1", dict(base, state="running", risk="routine", authorized=True, tries=1, attempt="a1"))
at(150)
c.put("ticket", "t1", dict(base, state="running", risk="routine", authorized=True, tries=1, attempt="a1",
                           checkpoint="k1"))
at(200)
c.put("ticket", "t1", dict(base, state="running", risk="routine", authorized=True, tries=2, attempt="a2",
                           checkpoint="k1"))
at(250)
c.put("candidate", "c1", dict(attempt="a2", source_tree="e" * 40))
c.put("verification", "v1", dict(project="demo", ticket="t1", candidate="c1", seconds=5, passed=True,
                                 state="passed"))
c.put("release", "r1", dict(project="demo", state="active", receipt="z" * 64,
                            manifest=dict(ticket="t1", run="v1", candidate="c1")))
at(300)
c.put("ticket", "t1", dict(base, state="completed", risk="routine", authorized=True, tries=2, attempt="a2",
                           checkpoint="k1", release="r1"))
# A later edit of a completed, released ticket.
at(400)
c.put("ticket", "t1", dict(base, state="running", risk="routine", authorized=True, tries=2, attempt="a2",
                           checkpoint="k1", release="r1"))
at(410)
c.put("incident", "i1", dict(project="demo", ticket="t1"))
at(420)
c.put("correction", "t1", dict(project="demo", report="amended"))
# t2..t5: other risks, roles and terminal states.
for n, (risk, state, role) in enumerate((("critical", "cancelled", "review"), ("odd", "rejected", None),
                                         (None, "suspended", "implementation"), ("high", "completed", "product"))):
    key = "t%d" % (n + 2)
    data = dict(base, risk=risk, role=role) if role else dict(base, risk=risk)
    at(500 + n * 20)
    c.put("ticket", key, dict(data, state="queued"))
    at(505 + n * 20)
    c.put("ticket", key, dict(data, state="running", tries=1, attempt="b%d" % n, created="late"))
    at(510 + n * 20)
    c.put("ticket", key, dict(data, state=state, tries=1, attempt="b%d" % n))
c.unlock()
c.close()
