"""A retired release still restoring its predecessor: offboard_restoring.jsonl must stop at
DRAIN_FIRST before the scope walk (ops_retirement.check_scope, #232). Synthetic data only."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("release", "r-1", dict(project="demo", state="retired", restoring=True))
c.put("release", "r-2", dict(project="demo", state="retired", restoring=False))
c.unlock()
c.close()
