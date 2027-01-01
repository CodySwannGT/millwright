"""The module seed, without experiment suites (learning.scan would revise their tickets, which
stays in Python until ticket.revise is ported) with a lapsed delegation, a route
pilot and another settled class. Nothing here starts a process."""
import os
import runpy
import sys
from pathlib import Path

runpy.run_path(str(Path(__file__).with_name("seed.py")), run_name="__main__")
from core import Context  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("suite", "s1", dict(c.need("suite", "s1"), kind="route", baseline="base", candidate="cand"))
o = c.need("objective", "o-grant")
c.put("objective", "o-quiet", dict(o, id="o-quiet", grant=dict(o["grant"], proactive=True, until=1)))
c.put("reservation", "a9", dict(c.need("reservation", "a1"), profile="cand", comparable="other"))
c.put("choice", "route-1", dict(profile="cand", revision=1, until=1767900000, stage="pilot",
                                project="demo", baseline="base", evaluation="ev1", comparable="cmp",
                                pins={"base": 1, "cand": 1}))
c.unlock()
c.close()
