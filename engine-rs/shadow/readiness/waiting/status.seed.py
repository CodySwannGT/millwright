"""Waiting for `delivery_readiness` and `economy_learn` in Rust. Synthetic projects, signals and missions for engine-rs/shadow/readiness.

Nothing here is a measured objective: `economy_learn` (every objective measurement) and
`delivery_readiness` (every full readiness report) are not in Rust yet, so the requests in this
directory stop short of both. Clock: the comparison runs request N at 1767000000 + 10 * N.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(project="demo", policy={}, gaps=[], repos={}, mirrors={}, managed=False))
c.put("project", "tracked", dict(project="tracked", policy={}, gaps=[], repos={}, mirrors={},
                                 managed=False, tracker="board"))
c.put("project", "quiet", dict(project="quiet", policy={}, gaps=[], repos={}, mirrors={}, managed=False))
signals = [
    ("web", "signup", "observation"), ("web", "signup", "observation"), ("web", "checkout", "observation"),
    ("app", "signup", "observation"), ("app", "signup", "noise"), ("web", None, "observation"),
    ("app", "signup", "observation"), ("web", "checkout", "observation"), ("api", "latency", None),
]
for n, (route, metric, disposition) in enumerate(signals):
    row = dict(project="demo", route=route, disposition=disposition)
    if metric is not None:
        row["metric"] = metric
    c.put("signal", f"s{n}", row)
c.put("signal", "elsewhere", dict(project="quiet", route="web", metric="signup", disposition="observation"))
# Needs that `product.discover` reads without measuring anything: no objective exists for them.
c.put("mission", "m-discover", dict(name="discover", project="demo", title="Grow signups", active=True, needs=[
    dict(kind="instrumentation", id="signup-rate", route="web", metric="signup"),
    dict(kind="proxy", id="clicks", outcome="revenue"),
    dict(kind="path", id="intake", environment="prod"),
    dict(kind="intake"),
]))
c.put("mission", "m-off", dict(name="off", project="demo", title="Retired", active=False, needs=[
    dict(kind="instrumentation", id="old", route="web", metric="old")]))
c.put("mission", "m-tracked", dict(name="t", project="tracked", title="Track", active=True, needs=[
    dict(kind="path", id="intake", environment="prod")]))
c.unlock()
c.close()
