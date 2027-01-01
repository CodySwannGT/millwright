"""A journal row whose body is not a dict (engine-rs/shadow/metrics/attribute.jsonl): projection
raises AttributeError, which metrics.scan does not absorb."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
os.environ["MW_SHADOW_CLOCK"] = "1766990000"
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
c.event("system", "instance", ["not", "a", "dict"])
c.unlock()
c.close()
