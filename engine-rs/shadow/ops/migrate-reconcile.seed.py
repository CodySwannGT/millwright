"""Prepared, active and rolled-back migrations with chosen IDs for migrate-reconcile.jsonl. Every
reconcile stops at a writer or project check before any effect outside the database."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from lisa_fixture import INITIAL, clean, context, control, fresh  # noqa: E402

fresh()
root = clean("clean")
c = context()


def plan(mid, phase, state, *, original=INITIAL, project="lisa-none", **extra):
    ctl = control(mid + ".json", state)
    c.put("migration", mid, dict(root=str(root), control=ctl, phase=phase, issue_ownership="factory",
                                 observed=dict(unknown=[], head="0" * 40, controls=original, common="/x/.git"),
                                 project=project, ticket="MIG-" + mid[:10], commit="1" * 40, **extra))


plan("rc-bad", "prepared", "[]")
plan("rc-unsupported", "prepared", dict(INITIAL, writer="other"))
plan("rc-drain", "prepared", dict(INITIAL, callbacks=["cb"]))
plan("rc-collide", "prepared", INITIAL, original=dict(INITIAL, writer="millwright"))
plan("rc-mixed", "prepared", INITIAL, original=dict(INITIAL, checks=["lisa", "millwright"]))
plan("rc-drift", "prepared", dict(INITIAL, generation=9))
plan("rc-noproj", "prepared", INITIAL)
plan("rc-proj", "fenced", INITIAL, project="lisa-wrong")
fenced = dict(INITIAL, plan="rc-fence", generation=2, writer="none", checks=["lisa", "millwright", "ci"], schedules=[])
plan("rc-fence", "fenced", fenced)
plan("rc-active", "active", dict(INITIAL, plan="rc-active", generation=3, writer="millwright",
                                 checks=["millwright", "ci"], schedules=["millwright"]))
plan("rc-reversing", "reversing", INITIAL)
plan("rc-early", "prepared", INITIAL, reverse_early=True)
plan("rc-served", "active", INITIAL, worker_source="1" * 40)
plan("rc-rolled", "rolled_back", INITIAL)
c.put("project", "lisa-wrong", dict(project="lisa-wrong", repos={"app": str(root)}, mirrors={"app": "/nowhere"},
                                    managed=False, branch="main"))
c.unlock()
c.close()
