"""Non-UTF-8 Git names (#257) for engine-rs/shadow/delivery/opaque.jsonl: see ../opaque.py."""
import os
import runpy
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
shared = runpy.run_path(str(root / "engine-rs/shadow/opaque.py"), init_globals={"MODULE": "delivery"})
import subprocess  # noqa: E402

import time  # noqa: E402

import core  # noqa: E402
from core import Context  # noqa: E402

# claim compares its lease with the wall clock: here it follows the fixture's clock.
time.time = lambda: float(core.now())

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
project = c.call("project.adopt", dict(id="site", repos=dict(app=shared["plain"], data=shared["late"]),
                                       policy=dict(checks=[{'id': 'probe', 'cwd': 'app', 'argv': ['python3', '-c', "print('count')"], 'cases': ['count']}])))
ticket = c.call("ticket.submit", dict(project="site", title="Count", scope=["app/**"], authorized=True,
                                 acceptance=["count 2"],
                                 verification={"count 2": {"path": "app/count.txt", "equals": "2\n"}}))
lease = c.call("claim", dict(ticket=ticket["id"], expected=ticket["rev"]))
# git.prepare compares the lease with the real clock: this one stays open for the comparison.
c.put("attempt", lease["id"], dict(c.need("attempt", lease["id"]), expires=4102444800))
shared["late_names"]()
subprocess.run(shared["GIT"] + ["-C", project["mirrors"]["data"], "fetch", "-q", shared["late"],
                                "main:refs/heads/main"], env=shared["ENV"], check=True, capture_output=True)
c.put("fixture", "ids", dict(ticket=ticket["id"], attempt=lease["id"], project=project["rev"]))
c.unlock()
c.close()
