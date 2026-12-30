"""The module seed, then an approval of the demo policy computed before the newest escape was
recorded, kept as a `note` record so superseded.jsonl can send it back (an approval that missed a
newer escape)."""
import os
import runpy
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("seed.py")), run_name="__main__")
sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
import assurance  # noqa: E402
from core import Context, digest  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed-superseded")
p = c.need("project", "demo")
settings = {"tier": "prototype", "placement": {"e2e": {"mode": "periodic", "severity": "low"}}}
scope, _ = assurance.scope_of(c, p, None, settings, [])
history = [e["id"] for e in assurance.escapes(c, p["id"])]
c.put("note", "older", dict(approve=digest(dict(scope, ledger=digest(history[:1])))))
c.unlock()
c.close()
