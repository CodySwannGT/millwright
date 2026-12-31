"""Synthetic candidates for engine-rs/shadow/code_review/checks.jsonl. Every request here stops before
delivery.guard, which is not in Rust yet."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("candidate", "no-ticket", dict(project="demo", changed={"app": ["x.py"]}, attempt="a1"))
c.put("candidate", "no-attempt", dict(project="demo", changed={"app": ["x.py"]}, ticket="t1"))
c.unlock()
c.close()
