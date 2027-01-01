"""A lost attempt for engine-rs/shadow/work/lost.jsonl (#311): its process ended while it waited for
another ticket's turn, and the worker has since been re-enrolled (a later generation), so recovery
suspends it without launching or probing a process. Ending it closes the wait, keeps it on the
attempt and its reservation, and counts only the time worked."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import work  # noqa: E402

DEAD = 4194303  # Beyond any process ID the host hands out.
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[],
                              policy=dict(intent={})))
local = c.need("worker", "local")
for key, state, extra in (("T-W", "implementing", dict(waiting=1766995000, waits=[[1766991000, 1766992000]])),
                          ("T-V", "implementing", dict(waits=[[1766991000, 1766991500]])),
                          ("T-R", "integrating", {})):
    t = work.submit(c, dict(id=key, project="demo", title="Change " + key, scope=["docs/" + key],
                            acceptance=["works"], dedup="d-" + key))
    slot = "att-" + key[-1].lower()
    c.put("attempt", slot, dict(ticket=key, worker="local", generation=local["generation"] - 1, state="active",
                                started=1766990000, role="implementation", project_revision=1,
                                expires=1766999000, reserved_until=1766999000, profile_expires=None,
                                fence="fence-" + slot, intent={}, version=0, automatic=True, driver=DEAD,
                                route=dict(profile="offline", profile_revision=1), **extra))
    c.put("reservation", slot, dict(status="settled", ticket=key))
    c.put("ticket", key, dict(t, state=state, attempt=slot, tries=1,
                              **(dict(review_target="x") if state == "integrating" else {})))
c.unlock()
c.close()
