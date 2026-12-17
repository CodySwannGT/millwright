"""Exercise rolling evidence, persistent ownership and protection through the installed controller."""
import time
import unittest

from helper import Factory


class Standing(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.f("project.create", id="shop")
        self.at = int(time.time())
        self.base = dict(project="shop", metric="paid", source="orders", denominator="starts", window=60,
                         cohort="routine", baseline=.85, min_sample=10, target=.9, freshness=3600,
                         guardrails={"complaint": 0}, stop="complaint", privacy="aggregate",
                         standing={"seconds": 86400})
        self.grant = dict(investigate=True, change=False, expose=False, adopt=False, trials=4,
                          scope=["app/**"], parameters={"size": [1, 2]}, until=self.at+600)
        self.duration = dict(metric="duration", direction="minimize", window=0, baseline=4, target=5,
                             min_sample=1, standing=dict(statistic="mean", seconds=86400))

    def define(self, key="visits", **kw):
        return self.f("objective.set", id=key, **dict(self.base, **kw))

    def event(self, subject, kind, age=300, release="v1", **kw):
        return dict(id=kind+subject, subject=subject, cohort="routine", source="orders",
                    kind=kind, at=self.at-age, release=release, **kw)

    def batch(self, subjects, paid=False, **kw):
        return [self.event(s, k, **kw) for s in subjects
                for k in ["eligible", "exposure", "starts"] + (["paid"] if paid else [])]

    def send(self, events, key="visits", rev=1):
        return self.f("objective.record", id=key, revision=rev, events=events)

    def check(self, key="visits"):
        return next(row for m in self.f("mission.status", project="shop")["missions"] for row in m["checks"]
                    if row["kind"] == "objective" and row["id"] == key)

    def test_recent_regression_and_recovery(self):
        self.define(grant=self.grant)
        self.send(self.batch([f"old{i}" for i in range(100)], paid=True, age=7*86400))
        self.assertFalse(self.f("list", kind="ticket"))
        latest = [f"recent{i}" for i in range(10)]
        events = self.batch(latest, release="v2")
        for _ in range(2):
            result = self.send(events)
            self.assertEqual((result["standing"]["condition"], result["estimate"]), ("drift", 0))
        r = self.f("objective.result", id="visits", history=True)
        self.assertAlmostEqual(r["history"]["estimate"], 100/110)
        self.assertEqual(r["denominator"], 10)
        check = self.check()
        self.assertEqual(check["reason"], "objective_drift")
        first = check["ticket"]
        self.assertFalse(self.f("record", kind="ticket", id=first)["authorized"])
        self.f("mission.scan", project="shop")
        self.assertEqual(first, self.check()["ticket"])
        self.send([self.event(s, "paid", age=290, release="v2") for s in latest])
        self.assertEqual(self.check()["reason"], "objective_holding")
        self.assertEqual(self.f("record", kind="ticket", id=first)["state"], "cancelled")
        self.assertEqual(self.f.fail("experiment.start", id="visits", revision=1, parameter="size", value=1),
                         "objective_met")
        self.send([self.event(s, "refund", age=10, release="v2") for s in latest[:2]])
        self.assertNotEqual(self.check()["ticket"], first)
        self.assertTrue(self.f("audit.verify"))

    def test_cohort_boundaries_and_guardrails(self):
        self.define(min_sample=1)
        rows = self.batch(["mature"], paid=True) + self.batch(["open"], age=5)
        result = self.send(rows)
        self.assertEqual(result["estimate"], 1)
        self.assertEqual(result["denominator"], 1)
        self.assertEqual(self.check()["reason"], "objective_holding")
        result = self.send([self.event("open", "complaint", age=1)])
        self.assertEqual(result["state"], "guardrail")
        self.assertEqual(self.check()["reason"], "guardrail_breach")
        self.define(expected=1, min_sample=1, standing={"seconds": 600})
        rows = [self.event("same", "eligible", age=900), self.event("same", "exposure"),
                self.event("same", "starts", age=900), self.event("same", "paid", age=295)]
        self.assertEqual(self.send(rows, rev=2)["estimate"], 1)
        self.assertEqual(self.f("objective.result", id="visits", revision=1)["state"], "guardrail")

    def test_registered_clock_missing_and_legacy(self):
        self.define(**self.duration)
        self.send([self.event("old", "duration", age=7200, amount=1)])
        self.assertEqual(self.check()["reason"], "measurements_stale")
        self.assertEqual(self.f("record", kind="mission_watch", id="shop")["id"], "shop")
        self.f("tick")
        self.assertEqual(len(self.f("list", kind="ticket")), 1)
        self.send([self.event("fresh", "duration", amount=15)])
        self.assertEqual(self.check()["reason"], "objective_drift")
        self.assertEqual(len(self.f("list", kind="ticket")), 1)
        original = dict(self.base)
        del original["standing"]
        self.f("objective.set", id="visits", expected=1, **original)
        self.assertEqual(self.f.fail("record", kind="mission_watch", id="shop"), "missing")
        result = self.send(self.batch([str(n) for n in range(10)]), rev=2)
        self.assertNotIn("standing", result)
        self.assertEqual(self.check()["reason"], "objective_measured")

    def test_precedence_and_proactive_bounds(self):
        self.define("quality", **self.duration)
        lower = dict(self.duration, grant=dict(self.grant, proactive=True),
                     standing=dict(statistic="mean", seconds=86400, protect=["quality"]))
        self.define("cost", **lower)
        trial = dict(id="cost", parameter="size", value=1, revision=1)
        self.assertEqual(self.f.fail("experiment.start", **trial), "observation_required")
        self.send([self.event("a", "duration", amount=8)], "cost")
        self.assertEqual(self.f.fail("experiment.start", **trial), "protected_objective")
        self.send([self.event("a", "duration", amount=8)], "quality")
        self.f("learning.scan")
        self.assertEqual(self.f("list", kind="experiment"), [])
        self.send([self.event("b", "duration", amount=1)], "quality")
        self.assertEqual(self.f("experiment.start", **trial)["state"], "proposed")
        self.assertEqual(self.f.fail("objective.set", id="quality", expected=1,
                                    **dict(self.base, **dict(lower, standing=dict(seconds=30, protect=["cost"])))),
                         "objective_cycle")
        self.send([self.event("c", "complaint")], "quality")
        self.assertEqual(self.f.fail("experiment.start", **dict(trial, value=2)), "protected_objective")

    def test_trial_permission_and_drift_have_independent_lifetimes(self):
        f = self.f
        self.define(**self.duration)
        f("mission.set", project="shop", id="improve", title="Investigate delays",
          needs=[dict(kind="experiment", id="visits")])
        missing = f("mission.scan", project="shop")
        self.assertEqual(missing["human"][0]["reason"], "experiment_delegation")
        first, = missing["agent"]
        self.assertEqual(first["kind"], "objective")
        self.send([self.event("a", "duration", amount=9)])
        drift = f("mission.scan", project="shop")
        self.assertEqual(drift["agent"][0]["reason"], "objective_drift")
        self.assertEqual(drift["agent"][0]["ticket"], first["ticket"])
        self.assertEqual(len(f("list", kind="ticket")), 1)
        self.send([self.event("b", "duration", amount=1)])
        recovered = f("mission.scan", project="shop")
        self.assertEqual(recovered["agent"], [])
        self.assertEqual(recovered["human"][0]["reason"], "experiment_delegation")
        self.assertEqual(f("record", kind="ticket", id=first["ticket"])["state"], "cancelled")
        f("mission.retire", project="shop", id="improve", expected=1)
        self.assertEqual(f("record", kind="mission_watch", id="shop")["id"], "shop")

    def test_validation_and_no_duplicate_sample(self):
        for spec in ({"seconds": False}, {"seconds": -1}, {"seconds": 10, "extra": True},
                     {"seconds": 10, "statistic": "p100"}, {"seconds": 30, "statistic": "mean"}):
            self.assertEqual(self.f.fail("objective.set", id="visits", **dict(self.base, standing=spec)),
                             "invalid_standing_objective")
        self.f("project.create", id="other")
        self.define("time", **self.duration)
        self.assertEqual(self.f.fail("objective.set", id="other", **dict(self.base, project="other",
                                    standing=dict(seconds=10, protect=["time"]))), "invalid_protection")
        event = self.event("sample", "duration", amount=0)
        self.assertEqual(self.f.fail("objective.record", id="time", revision=1, experiment="",
                                     events=[event]), "invalid_id")
        self.send([event, event], "time")
        self.assertEqual(self.f.fail("objective.record", id="time", revision=1,
                                     events=[dict(event, id="second")]), "measurement_conflict")
        self.assertEqual(self.f.fail("objective.record", id="time", revision=1,
                                     events=[self.event("x", "duration")]), "measurement_schema")
        self.assertEqual(self.f("objective.result", id="time")["estimate"], 0)
