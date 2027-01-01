"""Synthetic friction history for engine-rs/shadow/friction/review.jsonl: run by run.sh with the
checkout root, on a fresh home, before the twins are copied."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context  # noqa: E402
import friction  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
s = c.need("system", "instance")
c.put("system", "instance", dict(s, autonomous=True))


def at(clock, t, reasons):
    os.environ["MW_SHADOW_CLOCK"] = str(clock)
    friction.observe(c, t, reasons)


def ticket(**k):
    return dict(dict(project="demo", id="t1", state="ready", rev=1, updated=1766990000), **k)


at(1766990000, ticket(), ["held", "decision:x", "capacity"])
at(1766995000, ticket(rev=2), ["held"])
at(1766996000, ticket(id="t2"), ["conflict:a", "worker_busy"])
at(1766997000, ticket(id="t2", state="cancelled", rev=2, updated=1766996500), [])
at(1766998000, ticket(id="t3", project="other"), ["mystery", "missing_scope"])
c.unlock()
c.close()
