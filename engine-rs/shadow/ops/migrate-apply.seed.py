"""Planned migrations with chosen IDs for migrate-apply.jsonl. Each stops before the first effect
outside the database (container replays, sealing, Git objects): plan drift, project and ticket
mismatches, uncommitted controls and unknown ownership."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from lisa_fixture import INITIAL, clean, context, control, fresh, put  # noqa: E402

import ops_lisa  # noqa: E402
from ops_controls import Authority  # noqa: E402

fresh()
base = clean("clean")
uncommitted = clean("uncommitted")
put(uncommitted, "checks/push", "echo changed\n")
ownership = clean("ownership", **{"package.json": '{"name":"portal"}\n'})
controls = {name: control(name + ".json", INITIAL) for name in ("clean", "uncommitted", "ownership")}
c = context()


def plan(mid, root, observed, *, ctl, project=True, repos=None, migration=None, ticket=True, cause=None):
    c.put("migration", mid, dict(root=str(root), control=ctl, observed=observed, phase="planned",
                                 issue_ownership="factory"))
    if project:
        row = dict(project="lisa-" + mid[:10], repos={"app": str(repos or root)}, branch="main")
        if migration:
            row["migration"] = migration
        c.put("project", "lisa-" + mid[:10], row)
    if ticket:
        c.put("ticket", "MIG-" + mid[:10], dict(cause=cause or "managed by plan " + mid, state="planning"))


def real(root, ctl):
    return ops_lisa.observe(root, Authority(c, ctl), None)


fake = dict(unknown=[], head="0" * 40, records=[{"id": "r1"}, {"id": "r2", "state": "x"}])
plan("plan-drift", base, fake, ctl=controls["clean"])
plan("proj-wrong1", base, fake, ctl=controls["clean"], repos="/elsewhere")
plan("proj-taken", base, fake, ctl=controls["clean"], migration="another-plan")
plan("tick-wrong", base, fake, ctl=controls["clean"], cause="someone else")
plan("ctl-none11", base, fake, ctl=None)
plan("held-plan1", base, dict(fake, unknown=["dirty:package.json"]), ctl=controls["clean"])
plan("uncommitted", uncommitted, real(uncommitted, controls["uncommitted"]), ctl=controls["uncommitted"])
plan("ownership1", ownership, real(ownership, controls["ownership"]), ctl=controls["ownership"])
c.unlock()
c.close()
