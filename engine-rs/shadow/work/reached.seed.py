"""engine-rs/shadow/work/reached.jsonl: the empty queue of queue.seed.py with two machines the
factory reaches, one that runs sessions and checks and one switched off. Nothing here connects to
them: `run` and `dispatch` find no work, and `worker.reach` is asked only what it refuses or
switches off before it would ask the machine."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[], policy={}))
c.put("worker", "spare", dict(roles=["implementation"], generation=1, fingerprint="f-spare"))
c.put("reach", "m1", dict(host="m1.invalid", slots=2, checks=1, grant="g-m1", providers=["claude"], enabled=True,
                          failed=0, away=0, system="Linux", machine="x86_64"))
c.put("reach", "m2", dict(host="m2.invalid", slots=1, checks=0, grant="g-m2", providers=["codex"], enabled=False,
                          failed=2, away=0, system="", machine=""))
c.unlock()
c.close()
