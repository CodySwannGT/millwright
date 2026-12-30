"""Synthetic lessons and launched attempts for engine-rs/shadow/quality/guidance.jsonl. Each
attempt's selection is made by Python's own `guidance_delivery.select` at seed time; lessons written
afterwards must not change what `guidance.selection` reconstructs."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]) / "engine"))
from core import Context, canonical  # noqa: E402
import guidance_delivery  # noqa: E402

c = Context(Path(os.environ["MW_HOME"]).resolve(), "seed")


def lesson(project, ident, instruction, case, area=None, active=True, profile="p1"):
    data = dict(project=project, profile=profile, active=active, instruction=instruction, case=case)
    if area is not None:
        data["area"] = area
    c.put("lesson", ident, data)


def launch(attempt, ticket, project, work, area=None, mode="bounded", limit=70, **extra):
    c.put("project", project, dict(policy={"guidance": {"mode": mode, "bytes": limit}}, mirrors={}, gaps={}))
    t = dict(project=project, route={"profile": "p1"})
    if area is not None:
        t["area"] = area
    t = c.put("ticket", ticket, t)
    _, _, summary = guidance_delivery.select(c, t, work)
    context = c.blob(canonical({"work": work}).encode())
    c.put("attempt", attempt, dict(dict(ticket=ticket, route={"profile": "p1"}, context=context,
                                        guidance_selection=summary), **extra))
    return summary


lesson("gdemo", "l1", "Run the migration check before deploy", "migration deploy failed")
lesson("gdemo", "l2", "Keep the cache warm", "cache misses on deploy", area="ops")
lesson("gdemo", "l3", "Pin the toolchain", "fix the flaky login test", area="web")
lesson("gdemo", "l4", "Retry the login test only once", "flaky login")
lesson("gdemo", "l5", "Inactive advice", "login", active=False)
lesson("gdemo", "l6", "Another profile", "login", profile="p2")
lesson("gother", "l7", "Another project", "login")
work = dict(title="Fix the flaky login test", acceptance="Login passes and deploy succeeds")
summary = launch("a1", "t1", "gdemo", work, area="ops", launched=True)
launch("a2", "t2", "gdemo", work, mode="shadow", limit=60)
c.put("attempt", "a-tampered", dict(c.need("attempt", "a1"), guidance_selection=dict(summary, proposed=0)))
c.put("attempt", "a-none", dict(ticket="t1", route={"profile": "p1"}, context="0" * 64))
c.put("attempt", "a-v2", dict(c.need("attempt", "a1"), guidance_selection=dict(summary, version=2)))
# Written after the launches: history up to each selection's `through` decides.
lesson("gdemo", "l8", "Late lesson about the flaky login test", "fix the flaky login test")
lesson("gdemo", "l1", "Changed later", "fix the flaky login test")
c.put("ticket", "t1", dict(c.need("ticket", "t1"), project="gmoved"))
for i in range(130):
    lesson("gbig", "b%03d" % i, "tip %d" % i, "case %d" % (i % 7))
launch("a-big", "t-big", "gbig", dict(title="case 3", acceptance="tip"), mode="shadow", limit=65536)
c.unlock()
c.close()
