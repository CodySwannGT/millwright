"""Mission lifecycle through public operations, including actual repair and readback."""

import unittest

from helper import Factory
from test_control import patch, repo


class Readiness(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.m = dict(id="learn", title="Understand completion",
                      needs=[dict(kind="objective", id="completion")])

    def test_enrollment_recurrence_and_ownership(self):
        f = self.f
        f("project.create", id="green", missions=[self.m])
        f("project.create", id="other")
        before = f("audit.verify")
        self.assertEqual(f("mission.portfolio"), [])
        action, = f("mission.status", project="green")["agent"]
        self.assertNotIn("ticket", action)
        self.assertEqual(f("audit.verify"), before)
        f("tick")
        first, = f("mission.status", project="green")["agent"]
        self.assertEqual(first, f("mission.scan", project="green")["agent"][0])
        self.assertFalse(f("record", kind="ticket", id=first["ticket"])["authorized"])
        self.assertEqual(f("mission.status", project="other")["missions"][0]["id"], "auto-project")
        self.assertEqual(f.fail("mission.status", project="other", id="learn"), "missing_mission")
        self.assertEqual(f.fail("mission.set", project="green", **self.m), "stale_revision")
        f("mission.retire", project="green", id="learn", expected=1)
        self.assertEqual(f("record", kind="ticket", id=first["ticket"])["state"], "cancelled")
        f("mission.set", project="green", expected=2, **self.m)
        new, = f("mission.scan", project="green")["agent"]
        self.assertNotEqual(new["ticket"], first["ticket"])
        f("ticket.hold", ticket=new["ticket"], expected=1, hold=True)
        f("mission.retire", project="green", id="learn", expected=3)
        kept = f("record", kind="ticket", id=new["ticket"])
        self.assertTrue(kept["hold"])
        self.assertEqual(kept["state"], "submitted")

    def test_shared_measurement_and_human_scope(self):
        f = self.f
        trial = dict(id="optimize", title="Improve completion",
                     needs=[dict(kind="experiment", id="completion"), dict(kind="automation")])
        f("project.create", id="green", missions=[self.m, trial])
        result = f("mission.scan", project="green")
        item, = result["agent"]
        self.assertCountEqual(item["missions"], ["learn", "optimize"])
        self.assertEqual(item["ticket"], f("mission.portfolio", owner="agent")[0]["ticket"])
        action, = f("mission.portfolio")
        self.assertEqual(action["reason"], "automation_manual")
        self.assertNotIn("ticket", action)
        f("objective.set", project="green", id="completion", metric="completed", source="app",
          cohort="all", denominator="starts", window=60, min_sample=2, baseline=.1, target=.9,
          guardrails={"errors": 0}, privacy="scoped", stop="errors")
        updated = f("mission.scan", project="green")
        self.assertEqual([a["reason"] for a in updated["agent"]], ["measurements_missing"])
        self.assertEqual(f("record", kind="ticket", id=item["ticket"])["state"], "cancelled")
        self.assertCountEqual([a["reason"] for a in updated["human"]], ["automation_manual", "experiment_delegation"])
        f("mission.retire", project="green", id="optimize", expected=1)
        self.assertEqual(f("mission.portfolio"), [])
        f("mission.retire", project="green", id="learn", expected=1)
        self.assertIn("measurements_missing", {a["reason"] for a in f("mission.status", project="green")["agent"]})

    def test_check_repair(self):
        f = self.f
        repo(f.home / "old", {"metric.py": "def count(rows): return 0\n"})
        probe = "exec(open('metric.py').read()); assert count([1,2]) == 2; print('counts input')"
        rule = dict(id="instrument", cwd="app", argv=["python3", "-ISc", probe], cases=["counts input"])
        mission = dict(id="observe", title="Count events", needs=[dict(kind="check", id="instrument")])
        f("project.adopt", id="old", repos={"app": str(f.home / "old")}, missions=[mission],
          policy=dict(checks=[rule]))
        def status():
            return f("mission.status", project="old", id="observe")
        f("mission.scan", project="old")
        action, = status()["agent"]
        self.assertEqual(action["reason"], "check_unverified")
        ticket = action["ticket"]
        self.assertEqual(f("record", kind="ticket", id=ticket)["scope"], [])
        edit = patch("metric.py", "def count(rows): return 0\n", "def count(rows): return len(rows)\n")
        f("ticket.revise", ticket=ticket, expected=1,
          changes=dict(authorized=True, scope=["app/metric.py"], edits=[edit],
                       verification={"Verify check instrument through mission.status": ["instrument"],
                                     "Confirm the original evidence gap is closed": ["instrument"]}))
        done = f("run", ticket=ticket)
        self.assertEqual(done["state"], "completed", done)
        self.assertEqual(status()["state"], "ready", status())
        f("mission.scan", project="old")
        self.assertEqual(f("record", kind="ticket", id=ticket)["state"], "completed")
        f("capability.bind", project="old", id="events.count", environment="local",
          source=dict(kind="check", id="instrument"))
        f("mission.set", project="old", expected=1, **dict(mission, needs=[
            dict(kind="capability", id="events.count", environment="local")]))
        self.assertEqual(status()["state"], "ready")
        p = f("record", kind="project", id="old")
        f("project.policy", project="old", expected=p["rev"], policy=dict(checks=[rule], required=["instrument"]))
        self.assertEqual(status()["state"], "unknown")

    def test_validation(self):
        f = self.f
        self.assertEqual(f.fail("project.create", id="green", missions=[self.m, self.m]), "duplicate_mission")
        f("project.create", id="green")
        for needs in ([], [dict(kind="arbitrary")], [dict(kind="worker", id="local", secret="no")],
                      [dict(kind="delivery")]*2):
            f.fail("mission.set", project="green", **dict(self.m, needs=needs))
        self.assertEqual(f("mission.status", project="green")["missions"][0]["id"], "auto-project")
