"""Leased tickets for engine-rs/shadow/work/attempts.jsonl. Each lease expired long before any
wall-clock time a run can see, so recovery suspends it without launching or probing a process."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import work  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[],
                              policy=dict(intent={})))
local = c.need("worker", "local")
for key, state in (("T-X", "implementing"), ("T-Y", "planning"), ("T-Z", "verifying")):
    t = work.submit(c, dict(id=key, project="demo", title="Change " + key, scope=["docs/" + key],
                            acceptance=["works"], dedup="d-" + key))
    slot = "att-" + key[-1].lower()
    c.put("attempt", slot, dict(ticket=key, worker="local", generation=local["generation"], state="active",
                                started=1766990000, role="implementation", project_revision=1,
                                expires=1766999000, reserved_until=1766999000, profile_expires=None,
                                fence="fence-" + slot, intent={}, version=0,
                                route=dict(profile="offline", profile_revision=1)))
    c.put("reservation", slot, dict(status="settled", ticket=key))
    c.put("ticket", key, dict(t, state=state, attempt=slot, tries=1))
c.unlock()
c.close()
