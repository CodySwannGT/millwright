"""One verification with more facts than a projection page and an unreadable check after the
first page (engine-rs/shadow/metrics/lazy.jsonl): the first page succeeds, the next one raises."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
os.environ["MW_SHADOW_CLOCK"] = "1766990000"
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
tests = [dict(rule="r%d" % i, state="passed", elapsed=1, controls=[dict(outcome="detected", hits=1)])
         for i in range(200)]
tests.append(dict(rule="late", state="passed", elapsed=1, controls=[dict(outcome="detected", hits="x")]))
c.put("verification", "v1", dict(project="demo", ticket="t1", seconds=3, passed=True,
                                 state="passed", tests=tests))
c.unlock()
c.close()
