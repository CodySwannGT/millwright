"""Synthetic projects for engine-rs/shadow/route_study: run by run.sh with the checkout root, on a
fresh home, before the twins are copied."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
for name in ("demo", "other"):
    c.put("project", name, dict(policy={}, missions=[]))
c.unlock()
c.close()
