"""Active, rolled-back and planned migrations with local controls for migrate-callback.jsonl."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from lisa_fixture import INITIAL, context, control, fresh  # noqa: E402

fresh()
c = context()


def plan(mid, phase, state, generation=3, ctl=True):
    path = control(mid + ".json", state) if ctl else None
    c.put("migration", mid, dict(root="/x", control=path, phase=phase, generation=generation,
                                 observed=dict(common="/x/.git", unknown=[]), issue_ownership="factory"))


active = dict(INITIAL, plan="cb-active", generation=3, writer="millwright", checks=["millwright"], schedules=[])
plan("cb-active", "active", active)
plan("cb-rolled", "rolled_back", dict(INITIAL, plan="cb-rolled", generation=5), generation=5)
plan("cb-planned", "planned", dict(active, plan="cb-planned"))
plan("cb-other", "active", active)
plan("cb-float", "active", dict(active, plan="cb-float"), generation=3.0)
plan("cb-none", "active", None, ctl=False)
plan("cb-fenced", "active", dict(active, plan="cb-fenced", writer="none"))
c.unlock()
c.close()
