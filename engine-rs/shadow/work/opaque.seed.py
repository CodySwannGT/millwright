"""Non-UTF-8 Git names (#257) for engine-rs/shadow/work/opaque.jsonl: see ../opaque.py."""
import os
import runpy
import sys
from pathlib import Path

root = Path(sys.argv[1])
sys.path.insert(0, str(root / "engine"))
shared = runpy.run_path(str(root / "engine-rs/shadow/opaque.py"), init_globals={"MODULE": "work"})
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.call("project.adopt", dict(id="site", repos=dict(app=shared["legacy"]), policy=dict(checks=[{'id': 'probe', 'cwd': 'app', 'argv': ['python3', '-c', "print('count')"], 'cases': ['count']}])))
ticket = c.call("ticket.submit", dict(project="site", title="Count", scope=["app/**"], authorized=True,
                                 acceptance=["count 2"],
                                 verification={"count 2": {"path": "app/count.txt", "equals": "2\n"}}))
c.put("fixture", "ids", dict(ticket=ticket["id"], rev=ticket["rev"]))
c.unlock()
c.close()
