"""Long synthetic history for engine-rs/shadow/metrics/paging.jsonl: more journal rows and facts
than one projection page, including one verification whose facts span a page boundary."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

T = 1766990000
c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
os.environ["MW_SHADOW_CLOCK"] = str(T)
c.put("project", "demo", dict(project="demo", branch="main", policy={}))
tests = [dict(rule="r%d" % i, state="passed" if i % 4 else "failed", elapsed=i % 5,
              controls=[dict(outcome="detected", hits=i % 2)]) for i in range(70)]


def span(n):
    os.environ["MW_SHADOW_CLOCK"] = str(T + n)
    c.event("worker_span", "a%d" % (n % 7), dict(project="demo", replay=n % 3 == 0, seconds=n / 4,
                                                assignment_bytes=n * 10))


# 249 spans give 498 facts: the verification's facts then cross the first page boundary.
for n in range(249):
    span(n)
os.environ["MW_SHADOW_CLOCK"] = str(T + 300)
c.put("verification", "v1", dict(project="demo", ticket="t1", seconds=3, passed=True,
                                 state="passed", tests=tests))
for n in range(310, 480):
    span(n)
for n in range(120):
    os.environ["MW_SHADOW_CLOCK"] = str(T + 600 + n)
    c.put("question", "q%d" % n, dict(project="demo", state="pending"))
c.unlock()
c.close()
