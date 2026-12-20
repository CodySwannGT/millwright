"""Exercise measurement and self-observation through the scoped mission surface."""

import json
import time
import unittest

from helper import Factory
from test_control import patch, repo


class ReadinessOutcomes(unittest.TestCase):
    def setUp(self):
        self.f = f = Factory()
        self.addCleanup(f.close)
        repo(f.home / "instrument", {"level": "1\n"})
        f("project.adopt", id="garden", repos={"probe": str(f.home / "instrument")},
          policy={"static_only": True})
        f("mission.set", id="capacity", project="garden", title="Measure occupancy",
          needs=[dict(kind="objective", id="visits"), dict(kind="experiment", id="visits"),
                 dict(kind="factory")])
        self.grant = dict(investigate=True, change=True, expose=True, adopt=False, max_percent=5,
                          trials=2, scope=["probe/**"], parameters={"level": [1, 5]}, until=int(time.time())+600)
        self.rev = 0

    def checks(self, kind):
        result = self.f("mission.status", project="garden")
        mission, = [m for m in result["missions"] if m["id"] == "capacity"]
        self.assertNotIn("private-ledger", json.dumps(mission))
        return [item for item in mission["checks"] if item["kind"] == kind]

    def define(self, **kw):
        spec = dict(id="visits", project="garden", metric="paid", cohort="standard", source="private-ledger",
                    window=10, denominator="slots", min_sample=2, baseline=.25, target=.9, expected=self.rev,
                    guardrails={"complaints": 0}, stop="complaints", privacy="scoped")
        self.rev = self.f("objective.set", **dict(spec, **kw))["rev"]

    def send(self, kinds=("eligible", "exposure", "slots"), people=("one", "two"), age=30):
        events = [dict(id=kind+person, subject=person, source="private-ledger", release="stable",
                       at=int(time.time())-age, kind=kind, cohort="standard") for person in people for kind in kinds]
        self.f("objective.record", id="visits", revision=self.rev, events=events)

    def test_measurement_coverage_and_guardrails(self):
        def coverage():
            return self.f("learning.status", project="garden")["objective_coverage"]
        self.assertEqual(coverage()["state"], "unknown")
        self.assertEqual(self.checks("objective")[0]["reason"], "objective_missing")
        self.define()
        self.assertEqual(self.checks("objective")[0]["reason"], "measurements_missing")
        self.assertEqual(coverage()["missing"], 1)
        self.send(("eligible", "exposure"), ("one",))
        self.assertEqual(self.checks("objective")[0]["reason"], "instrument_incomplete")
        self.send(("slots", "paid"), ("one",))
        self.assertEqual(self.checks("objective")[0]["reason"], "sample_incomplete")
        self.send(people=("two",))
        objective = self.checks("objective")[0]
        self.assertEqual(objective["state"], "ready")
        self.assertEqual((coverage()["measured"], coverage()["state"]), (1, "ready"))
        m = objective["evidence"]["measurement"]
        self.assertEqual((m["estimate"], m["gain_from_baseline"], m["target_met"]), (.5, .25, False))
        self.assertEqual(self.checks("experiment")[0]["owner"], "human")
        self.send(("refund",), ("one",), age=5)
        self.assertEqual(self.checks("objective")[0]["evidence"]["measurement"]["estimate"], 0)
        self.send(("complaints",), ("two",), age=5)
        self.assertEqual((coverage()["guardrail"], coverage()["state"]), (1, "partial"))
        for kind in ("objective", "experiment"):
            self.assertEqual(self.checks(kind)[0]["reason"], "guardrail_breach")
        self.define(freshness=2)
        self.send()
        self.assertEqual(self.checks("objective")[0]["reason"], "measurements_stale")
        self.assertEqual(coverage()["stale"], 1)
        self.define(window=1800)
        self.send()
        self.assertEqual(self.checks("objective")[0]["reason"], "sample_incomplete")

    def test_readiness_precedes_results(self):
        self.define(grant=self.grant)
        self.send()
        check = self.checks("experiment")[0]
        self.assertEqual((check["reason"], check["state"]), ("experiment_ready", "ready"))
        self.assertFalse(check["evidence"]["grant"]["adopt"])
        proposal = self.f("experiment.start", id="visits", revision=1, parameter="level", value=2)
        metrics = self.checks("factory")[0]["evidence"]["improvements"]
        self.assertEqual(metrics["proposals"], 1)
        self.assertIsNone(metrics["measured_win_fraction"])
        self.f("experiment.reverse", id=proposal["id"], reason="withdraw unexposed trial")
        self.define(grant=dict(self.grant, until=int(time.time())-1))
        self.send()
        self.assertEqual(self.checks("experiment")[0]["reason"], "grant_expired")
        self.define(grant=dict(self.grant, protected=["level"]))
        self.send()
        self.assertEqual(self.checks("experiment")[0]["reason"], "parameters_protected")
        self.define()
        self.send()
        self.assertEqual(self.checks("experiment")[0]["reason"], "experiment_delegation")
        self.assertEqual(self.checks("objective")[0]["state"], "ready")

    def test_other_project_not_evidence(self):
        self.f("project.create", id="elsewhere")
        self.f("objective.set", project="elsewhere", id="visits", metric="paid", denominator="slots",
               cohort="other", source="private-ledger", baseline=.52, window=0, min_sample=1,
               guardrails={"complaints": 0}, privacy="scoped", stop="complaints")
        self.rev = 1
        self.assertEqual(self.checks("objective")[0]["reason"], "objective_missing")
        t = self.f("ticket.submit", project="elsewhere", title="Elsewhere", scope=["app/**"],
                   acceptance=["verify"], authorized=True, verification={"verify": ["product"]})
        self.f("claim", ticket=t["id"])
        self.assertEqual(self.checks("factory")[0]["evidence"]["attempts"], 0)

    def test_intervention_attribution(self):
        f = self.f
        ticket = f("ticket.submit", project="garden", title="Answer", scope=["probe/**"],
                   acceptance=["Calibrate"], authorized=False)
        self.assertNotIn("intervention_attribution", {x["reason"] for x in self.checks("factory")})
        for index, actor in enumerate(("human", "agent", None)):
            q = f("decision.ask", project="garden", rule="capacity"+str(index), scope="probe",
                  audience=["owner"], tickets=[ticket["id"]], question="Which level?",
                  fields=["level"], options={"level":[1, 2]}, recommendation="one", evidence=["observed"])
            self.assertEqual(self.checks("factory")[0]["evidence"]["human_interventions"]["pending_questions"], 1)
            f("decision.answer", question=q["id"], expected=q["rev"], answer={"level":1},
              **({"respondent_kind":actor} if actor else {}))
        stats = self.checks("factory")[0]["evidence"]["human_interventions"]
        self.assertEqual((stats["count"], stats["agents"], stats["missing_attribution"]), (1, 1, 1))
        self.assertEqual(stats["answered_questions"], 3)
        self.assertIn("intervention_attribution", {x["reason"] for x in self.checks("factory")})

    def test_verified_delivery_and_partial_costs(self):
        f = self.f
        def stats():
            return self.checks("factory")[0]["evidence"]
        self.assertIsNone(stats()["lead_seconds_median"])
        f("cost.policy", id="garden", prices={"patch": dict(input=5, output=10, source="test", date="2026-01-01")})
        t = f("ticket.submit", project="garden", title="Calibrate level", authorized=True,
              acceptance=["Record level"], scope=["probe/level"], edits=[patch("level", "1\n", "2\n")],
              verification={"Record level": {"path": "probe/level", "equals": "2\n"}})
        finished = f("run", ticket=t["id"])
        self.assertEqual(finished["state"], "completed", finished)
        self.assertEqual(stats()["verified_outcomes"], 1)
        self.assertIsNone(stats()["cost"]["outcomes_per_usd"])
        f("cost.usage", attempt=finished["last_attempt"], source="backend",
          usage=dict(model="patch", input=100000, output=0))
        s = stats()
        self.assertEqual(s["cost"]["outcomes_per_usd"], 2)
        self.assertEqual(s["verification"]["passed"], 1)
        self.assertIsNone(s["verification"]["detection_fraction"])
        self.assertEqual(s["human_interventions"]["count"], 0)
        self.assertEqual(s["compute"]["input_tokens_subtotal"], 100000)
        intake = f("ticket.submit", project="garden", title="Recheck level", authorized=True,
                   acceptance=["Check level"], scope=["probe/level"],
                   verification={"Check level": {"path": "probe/level", "equals": "2\n"}})
        f("claim", ticket=intake["id"])
        self.assertEqual(stats()["cost"]["unknown_attempts"], 1)
        self.assertIsNone(stats()["cost"]["outcomes_per_usd"])
