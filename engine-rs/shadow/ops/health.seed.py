"""A scheduler run with its telemetry ring for health.jsonl, and a health policy without a disk
floor, so the comparison never depends on the host's free space or load. Synthetic data only."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import metric_events  # noqa: E402
import ops_health  # noqa: E402

# The host sample reads live load; its time is recorded here so no request in health.jsonl is
# due another one.
metric_events.host_sample = lambda home: {"synthetic": True}
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("health_policy", "limits", ops_health.limits(c, dict(disk_floor=0)))
now = 1767000000
for stage, t in (("expected", now - 60), ("started", now - 50), ("success", now - 40)):
    ops_health.schedule(c, dict(id="scheduler-1", stage=stage, due=now - 55, time=t))
c.unlock()
c.close()
