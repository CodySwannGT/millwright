"""Tickets for engine-rs/shadow/ticket_start: local work of several shapes, one enrolled agent,
recent work that started by itself, and work begun under other terms."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, digest  # noqa: E402
import work  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")
c.put("project", "demo", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[],
                              policy=dict(intent={})))
c.put("project", "lane", dict(branch="main", repos={}, mirrors={}, dependencies={}, gaps=[],
                              policy=dict(intent={}), delivery_lane=dict(project="x", lane="y", revision=1)))
c.put("profile", "agent", dict(provider="claude", authorized=True, enabled=True, expires=1999999999,
                               roles=["implementation"]))
c.put("profile", "paid", dict(provider="codex", authorized=True, enabled=True, expires=1999999999,
                              metered=True, enforced_cash=5))
c.put("profile", "lapsed", dict(provider="claude", authorized=True, enabled=True, expires=1000))


def ticket(key, **extra):
    t = work.submit(c, dict(id=key, project="demo", title="Change " + key, scope=["docs/" + key],
                            acceptance=["works"], dedup="d-" + key, value="Why " + key,
                            risk=extra.pop("risk", "routine"), recovery="revert",
                            budget=extra.pop("budget", dict(cash=0, seconds=600))))
    return c.put("ticket", key, dict(t, **extra))


ticket("T-A")
ticket("T-B", risk="high")
ticket("T-C", budget=dict(cash=0, seconds=7200))
ticket("T-D", depth=5)
ticket("T-E", authorized=True)
ticket("T-F", profiles=["agent"])
ticket("T-G", budget=dict(cash="lots", seconds=600))
ticket("T-H", hold=True)
# Work begun under the owner's earlier yes, with the text it had then.
h = ticket("T-S")
c.put("ticket", "T-S", dict(h, state="suspended", cause="ineligible", last_attempt="att-s",
                            start=dict(project="demo", rule=1, terms=dict(tickets="chosen", ready=["go"], authors=[]),
                                       text=digest([h["title"], h.get("tracker_body_hash")]), origin="team")))
# Work that started by itself in the last day, and earlier.
for slot, key, started, state, ended in (("att-1", "T-E", 1766999000, "ended", 1766999600),
                                         ("att-2", "T-E", 1766900000, "ended", 1766990000),
                                         ("att-s", "T-S", 1766998000, "suspended", 1766998300)):
    c.put("attempt", slot, dict(ticket=key, worker="local", state=state, started=started, expires=started + 3600,
                                ended=ended, reason="ineligible",
                                start=dict(project="demo", rule=1, terms={}, text="x", origin="team")))
    c.put("reservation", slot, dict(status="settled", ticket=key, debit=dict(cash=0.25)))
c.unlock()
c.close()
