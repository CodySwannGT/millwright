"""Synthetic project and tickets for engine-rs/shadow/work/*.jsonl, submitted through Python's own
work.submit. No request here reaches a path that is still pending in Rust (ticket_refinement)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import work  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[],
                              policy=dict(intent={})))


def submit(key, **extra):
    return work.submit(c, dict(dict(id=key, project="demo", title="Change " + key, scope=["docs/" + key],
                                    acceptance=["works"], dedup="d-" + key), **extra))


for key in ("T-A", "T-B", "T-C", "T-D"):
    submit(key)
t = submit("T-E")
c.put("ticket", "T-E", dict(t, state="completed"))
t = submit("T-W")
wait = dict(project="demo", repo="app", run=7, commit="abc123", number=3, check="unit")
c.put("ticket", "T-W", dict(t, state="waiting", wait=wait))
t = submit("T-R", release_request=None)
c.put("ticket", "T-R", dict(t, release_request=dict(revision=1)))
c.unlock()
c.close()
