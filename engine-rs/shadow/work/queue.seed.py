"""An empty queue for engine-rs/shadow/work/queue.jsonl: one project, no open tickets, so no
admission check reaches ticket_refinement (still pending in Rust)."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[], policy={}))
c.put("worker", "spare", dict(roles=["implementation"], generation=1, fingerprint="f-spare"))
c.unlock()
c.close()
