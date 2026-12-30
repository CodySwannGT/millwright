"""A journal row the projection cannot read (engine-rs/shadow/metrics/broken.jsonl): a settled
reservation with a text clock raises TypeError while facts are projected."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
os.environ["MW_SHADOW_CLOCK"] = "1766990000"
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
c.put("reservation", "a1", dict(project="demo", status="settled", at="soon", elapsed=4))
c.unlock()
c.close()
