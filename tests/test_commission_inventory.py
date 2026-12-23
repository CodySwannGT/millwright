"""A lost qualification is neither a customer nor permission to hide a mixed-use project."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper import ROOT


class CommissionInventory(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.pop, 0)
        from core import Context
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "home"
        self.c = Context(self.home, "first", True)
        self.addCleanup(lambda: self.c.close())

    def lost(self):
        import agents
        import delivery
        with patch.object(agents, "fingerprint", return_value="different"), \
                patch.object(delivery, "verify", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.c.call("commission", {"worker": "local"})
        self.c.commit()
        self.c.close()
        from core import Context
        self.c = c = Context(self.home, "after")
        x, = c.all("attempt")
        t = c.need("ticket", x["ticket"])
        p = c.need("project", t["project"])
        self.assertEqual(self.visible(), [p["id"]])  # Still a live job.
        c.put("attempt", x["id"], dict(x, expires=0))
        c.call("recover", {})
        t = c.need("ticket", t["id"])
        self.assertEqual((t["state"], t["cause"]), ("suspended", "stale_attempt"))
        self.assertEqual(c.need("reservation", x["id"])["status"], "settled")
        return p, t, c.need("attempt", x["id"])

    def visible(self):
        return [p["id"] for p in self.c.call("list", dict(kind="project", workloads=True))]

    def test_lost_after_claim(self):
        p, t, x = self.lost()
        c = self.c
        self.assertEqual(self.visible(), [])
        self.assertEqual(c.call("mission.portfolio", dict(owner="agent")), [])
        self.assertEqual(c.call("list", {"kind": "project"}), [p])
        self.assertEqual(c.call("mission.status", dict(project=p["id"]))["project"], p["id"])
        self.assertEqual(c.need("attempt", x["id"]), x)
        self.assertFalse(c.need("worker", "local")["qualified"])
        self.assertTrue(c.call("audit.verify", {})["count"])

    def test_mixed_use(self):
        p, t, x = self.lost()
        self.c.call("ticket.submit", dict(project=p["id"], title="Actual work", scope=["app/**"]))
        self.assertEqual(self.visible(), [p["id"]])

    def test_mission_attached(self):
        p, t, x = self.lost()
        self.c.call("mission.set", dict(project=p["id"], id="run", title="Ship", needs=[dict(kind="automation")]))
        self.assertEqual(self.visible(), [p["id"]])
        self.assertIn(p["id"], {v["project"] for v in self.c.call("mission.portfolio", dict(owner="human"))})

    def assert_reported(self, project):
        self.assertEqual(self.visible(), [project])
        portfolio = [v["project"] for owner in ("human", "agent")
                     for v in self.c.call("mission.portfolio", dict(owner=owner))]
        self.assertIn(project, portfolio)

    def test_implicit_objective_mission(self):
        p, t, x = self.lost()
        self.c.call("objective.set", dict(project=p["id"], id="orders", metric="paid", source="orders",
                    denominator="starts", window=60, cohort="routine", baseline=.85, min_sample=10,
                    target=.9, freshness=3600, guardrails={"complaint": 0}, stop="complaint", privacy="aggregate"))
        self.assert_reported(p["id"])

    def test_implicit_decision_mission(self):
        p, t, x = self.lost()
        self.c.call("decision.ask", dict(project=p["id"], rule="refunds", scope="buyer", audience=["owner"],
                    question="Refund?", fields=["apply"], options=[True, False], recommendation="review",
                    tickets=[t["id"]], evidence=["owner"]))
        self.assert_reported(p["id"])

    def test_stale_without_provenance(self):
        p, t, x = self.lost()
        self.c.put("attempt", x["id"], {k: v for k, v in x.items() if k != "commission"})
        self.assertEqual(self.visible(), [p["id"]])

    def test_ambiguous_questions(self):
        p, t, x = self.lost()
        c = self.c
        question = c.need("question", c.need("decision", p["id"])["source"])
        for malformed in (None, 1, [None], {"id": t["id"]}, [t["id"], t["id"]]):
            c.put("question", question["id"], dict(question, tickets=malformed))
            self.assertEqual(self.visible(), [p["id"]])

    def test_restored_mirror_and_evidence_are_retained(self):
        import subprocess
        from core import Context
        p, t, x = self.lost()
        self.c.commit()
        key = self.home.parent / "key"
        image = self.home.parent / "recovery.age"
        subprocess.run(["age-keygen", "-o", key], capture_output=True, check=True)
        recipient = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        receipt = self.c.call("backup", dict(recipient=recipient, output=str(image)))
        self.c.unlock()
        self.c.close()
        self.c = c = Context(self.home.parent / "restore", "readback", True)
        c.commit()
        c.call("restore", dict(identity=str(key), file=str(image), sha256=receipt["sha256"]))
        self.assertEqual(self.visible(), [])
        project, = c.call("list", dict(kind="project"))
        self.assertEqual(project["id"], p["id"])
        path = Path(project["mirrors"]["app"])
        self.assertTrue(path.is_relative_to(c.home))
        subprocess.run(["git", "-C", path, "fsck", "--full"], check=True, capture_output=True)
        self.assertEqual(c.need("attempt", x["id"])["ticket"], t["id"])
        self.assertTrue(c.need("system", "instance")["paused"])
        self.assertTrue(c.call("audit.verify", {})["count"])

    def test_legacy_proofs_and_an_unrelated_candidate(self):
        p, t, x = self.lost()
        c = self.c
        row = {k: v for k, v in x.items() if k != "commission"}
        c.put("attempt", x["id"], dict(row, reason="qualification"))
        c.put("ticket", t["id"], dict(t, cause="qualification"))
        self.assertEqual(self.visible(), [p["id"]])
        candidate, = c.all("candidate")
        receipt = dict(t, cause="qualification", proofs=[dict(candidate=candidate["id"])])
        c.put("ticket", t["id"], receipt)
        self.assertEqual(self.visible(), [])
        c.put("candidate", candidate["id"], dict(candidate, attempt="unrelated"))
        self.assertEqual(self.visible(), [p["id"]])

    def test_operator_input_cannot_mark_a_real_project(self):
        c = self.c
        project = "probe-0123456789"
        c.call("project.create", dict(id=project, commission=True))
        t = c.call("ticket.submit", dict(project=project, title="Actual work", scope=["app/**"],
                     acceptance=["Deliver"], verification={"Deliver": ["product"]}, authorized=True, commission=True))
        q = c.call("decision.ask", dict(project=project, rule=project, scope="disposable",
                   audience=["owner"], question="Permit isolated test?", fields=["isolated"],
                   options=[True, False], recommendation="isolated only", tickets=[t["id"]], evidence=["commission"]))
        c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer={"isolated": True}))
        x = c.call("claim", dict(ticket=t["id"], worker="local", commission=True))
        self.assertNotIn("commission", x)
        c.put("attempt", x["id"], dict(x, expires=0))
        c.call("recover", {})
        self.assertEqual(self.visible(), [project])

    def test_revision_keeps_project_visible(self):
        p, t, x = self.lost()
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(max_attempts=5)))
        self.assertEqual(self.visible(), [p["id"]])
