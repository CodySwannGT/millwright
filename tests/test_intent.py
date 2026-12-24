"""Discovery is project-bound. Observations alone never decide policy."""

import tempfile
import time
import unittest
from pathlib import Path

from helper import Factory
from test_control import git, repo


class Intent(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source = Path(tmp.name) / "books"
        repo(self.source, {"config.json": '{"days":7}', "manual": "Hold for 14 days"})
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.fields = dict(days=dict(type="integer", label="How many days?", sources=[
            dict(repo="app", path="config.json", pointer="/days"),
            dict(repo="app", path="manual", before="Hold for ", after=" days")]))
        self.spec = dict(scope="Library holds", audience=["owner"], fields=self.fields)
        self.policy = dict(intent=dict(hold=self.spec))
        self.project = self.f("project.adopt", id="library", repos=dict(app=str(self.source)), policy=self.policy)
        self.args = dict(project="library", rule="hold")

    def submit(self, title="Expire reservations"):
        return self.f("ticket.submit", project="library", title=title, rules=["hold"],
                      scope=["app/**"], acceptance=["Publish the hold period"], authorized=True,
                      verification={"Publish the hold period": {"path": "app/manual", "contains": "Hold for "}})

    def read(self):
        return self.f("intent.inspect", **self.args)

    def change(self):
        self.project = self.f("project.policy", project="library", expected=self.project["rev"], policy=self.policy)

    def reply(self, q, **answer):
        return self.f("decision.answer", question=q["id"], expected=q["rev"], answer=answer)

    def test_scoped_checks(self):
        bound = dict(id="limit", argv=["python3", "verify.py", dict(decision="hold",field="days")])
        self.policy["checks"] = [bound]
        self.change()
        def submit(name):
            path = name.replace("**", "receipt")
            return self.f("ticket.submit", project="library", title=name, scope=[name],
                          authorized=True, acceptance=["independent check"],
                          verification={"independent check": {"path": path, "equals": "reviewed"}})["id"]
        def reasons(ticket):
            return self.f("explain",ticket=ticket)["reasons"]
        change = submit("app/billing.py")
        artwork = submit("app/header.svg")
        self.assertIn("unbound_intent:hold", reasons(artwork))
        self.assertIn("unbound_intent:hold", reasons(submit("app/limit.txt")))
        self.assertIn("unbound_intent:hold",reasons(change))
        self.assertEqual(self.f.fail("claim",ticket=change),"ineligible")
        bound["applies_to"] = ["app/reservations/**"]
        self.change()
        self.assertEqual(reasons(artwork), [])
        self.assertIn("missing_check",reasons(change))
        self.assertIn("independent check", self.f("explain", ticket=change)["next"])
        self.policy["checks"].append(dict(id="base",argv=["python3","base.py"]))
        self.change()
        self.assertEqual(reasons(change),[])
        plan = self.f("check.plan",ticket=change)
        self.assertEqual([c["id"] for c in plan["commands"]],["base"])
        self.assertEqual(plan["outside_scope"][0]["decisions"],["hold"])
        for path in ("app/config.json","app/reservations/**","app/**","app/manual"):
            self.assertIn("unbound_intent:hold",reasons(submit(path)))
        self.policy["required"] = ["limit"]
        self.change()
        self.assertIn("unbound_intent:hold",reasons(artwork))
        self.assertEqual(self.f.fail("claim",ticket=artwork),"ineligible")

    def test_material_only(self):
        self.assertIsNone(self.read()["question"])
        t = self.submit()
        r = self.read()
        self.assertEqual(r["conflicting"], ["days"])
        self.assertEqual(r["options"], dict(days=[7, 14]))
        q = r["question"]
        self.assertIn("Sources disagree on days", q["question"])
        self.assertEqual(q, self.f("intent.reconcile", **self.args)["question"])
        self.reply(q, days=10)
        self.submit("Tell patrons")
        self.assertIsNone(self.read()["question"])
        self.assertTrue(self.f("explain", ticket=t["id"])["eligible"])
        self.fields.update(weekends=dict(type="boolean", label="Count weekends?"))
        self.change()
        narrower = self.read()["question"]
        self.assertEqual(narrower["fields"], ["weekends"])
        self.assertNotIn("How many", narrower["question"])
        self.assertFalse(self.f("explain", ticket=t["id"])["eligible"])
        answer = self.reply(narrower, weekends=False)
        self.assertEqual(answer["answer"], dict(days=10, weekends=False))
        self.assertEqual(self.f("context", ticket=t["id"])["pins"], dict(hold=2))
        self.assertEqual(self.read()["missing"], [])
        self.fields["days"]["label"] = "How many hours?"
        self.change()
        self.assertEqual(self.read()["missing"], ["days"])

    def test_partial_tracks_content(self):
        self.fields.update(calendar=dict(type="boolean", label="Calendar days?"))
        self.change()
        self.submit()
        self.reply(self.read()["question"], days=17)
        q = self.read()["question"]
        for name, text in (("wiki.md", "Style"), ("manual", "Hold for 14 days\n")):
            (self.source / name).write_text(text)
            git(self.source, "add", name)
            git(self.source, "commit", "-m", name)
            self.f("project.refresh", project="library", expected=self.project["rev"])
            self.project["rev"] += 1
            report = self.read()
            if name == "wiki.md":
                self.assertEqual(report["question"], q)
                self.assertNotEqual(report["observations"][0]["revision"], q["evidence"][0]["revision"])
            else:
                self.assertEqual(report["question"]["partial"], {})
                self.assertGreater(report["question"]["rev"], q["rev"])

    def test_stale_sources(self):
        t = self.submit()
        q = self.read()["question"]
        (self.source / "manual").write_text("Hold for 7 days")
        git(self.source, "commit", "-am", "Align manual")
        self.assertEqual(self.read()["question"], q)
        self.f("project.refresh", project="library", expected=self.project["rev"])
        current = self.read()
        self.assertEqual(current["conflicting"], [])
        self.assertEqual(current["options"]["days"], [7])
        self.assertIsNone(current["decision"])
        self.assertGreater(current["question"]["rev"], q["rev"])
        self.assertEqual(self.f.fail("decision.answer", question=q["id"], expected=q["rev"], answer=dict(days=7)),
                         "stale_revision")
        self.assertFalse(self.f("explain", ticket=t["id"])["eligible"])

    def test_audience_types_and_revocation(self):
        t = self.submit()
        q = self.read()["question"]
        for answer in [dict(days=True), dict(days="4"), dict(days=7, bypass=True), {}]:
            self.assertEqual(self.f.fail("decision.answer", question=q["id"], expected=q["rev"], answer=answer),
                             "invalid_answer")
        self.spec.update(audience=["librarian"])
        self.change()
        q = self.read()["question"]
        self.assertEqual(self.f.fail("decision.answer", question=q["id"], expected=q["rev"], answer=dict(days=7)),
                         "decision_denied")
        self.assertEqual(self.f.fail("decision.ask", **self.args, audience=["owner"], tickets=[t["id"]],
                                    scope=self.spec["scope"], fields=["days"], options=[1], recommendation="1",
                                    question="Override?", evidence=["book"]), "scope")
        self.f("project.create", id="other")
        self.assertEqual(self.f("intent.inspect", project="other", rule="hold"),
                         dict(project="other", rule="hold", configured=False))
        self.assertEqual(self.f.fail("project.policy", project="other", expected=1, policy=self.policy), "scope")

    def test_detach_and_cancel(self):
        first = self.submit()
        second = self.submit("Reminder")
        q = self.read()["question"]
        self.f("ticket.revise", ticket=first["id"], expected=first["rev"], changes=dict(rules=[]))
        self.assertEqual(self.read()["question"]["tickets"], [second["id"]])
        self.assertTrue(self.f("explain", ticket=first["id"])["eligible"])
        self.f("ticket.cancel", ticket=second["id"], expected=second["rev"], reason="No longer needed")
        self.assertIsNone(self.read()["question"])
        self.submit("Review")
        self.assertGreater(self.read()["question"]["rev"], q["rev"])
        self.assertEqual(self.f.fail("decision.answer", question=q["id"], expected=q["rev"], answer=dict(days=7)),
                         "stale_revision")

    def test_future_and_withdrawal(self):
        t = self.submit()
        decision = self.reply(self.read()["question"], days=10)
        later = self.f("decision.revise", rule="hold", expected=decision["rev"], answer=dict(days=5),
                       effective=int(time.time()) + 3600)
        report = self.read()
        self.assertEqual(report["known"], dict(days=10))
        self.assertTrue(report["scheduled"])
        self.assertIsNone(report["question"])
        self.f("decision.revise", rule="hold", expected=later["rev"], withdraw=True)
        report = self.read()
        self.assertEqual(report["known"], {})
        self.assertEqual(report["question"]["fields"], ["days"])
        self.assertFalse(self.f("explain", ticket=t["id"])["eligible"])
