"""Non-UTF-8 Git names (#257) for engine-rs/shadow/quality/opaque.jsonl: see ../opaque.py."""
import os
import runpy
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
shared = runpy.run_path(str(root / "engine-rs/shadow/opaque.py"), init_globals={"MODULE": "quality"})
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.call("project.adopt", dict(id="q", repos=dict(app=shared["legacy"]),
                             policy=dict(static_only=True, quality=dict(packs=["python"]))))
c.unlock()
c.close()
