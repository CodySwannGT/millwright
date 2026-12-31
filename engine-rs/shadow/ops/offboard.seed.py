"""An environment still serving traffic, so offboard.jsonl's retention plan asks to drain first.
Synthetic data only."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("environment", "env-1", dict(project="demo", state="ready"))
c.unlock()
c.close()
