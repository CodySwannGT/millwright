"""Exercise the operator stdio interface against disposable controller projects."""

import json
import unittest

from helper import Factory, ROOT
import test_quality_mcp


def status(**args):
    return "tools/call", dict(name="mission_status", arguments=args)


class ReadinessTools(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)

    def exchange(self, *calls):
        before = self.f("audit.verify")
        replies = test_quality_mcp.QualityTools().exchange(self.f, calls)
        self.assertEqual(self.f("audit.verify"), before)
        return replies

    def test_scope(self):
        invalid = [
            {}, dict(id="launch"), dict(project="../garden"), dict(project="garden", raw=True),
            *(dict(project="garden", id=key) for key in ("", "..", "a..b", "a/b", "a"*101, True, {}, [], None)),
        ]
        denied = ["mission_scan", "mission_set", "mission.portfolio", "record", "credential.use"]
        replies = self.exchange(
            status(project="other"), *(status(**args) for args in invalid),
            *(("tools/call", dict(name=name, arguments={"project": "garden"})) for name in denied),
        )
        tool = next(t for t in replies[2]["result"]["tools"] if t["name"] == "mission_status")
        self.assertTrue(tool["annotations"]["readOnlyHint"])
        self.assertFalse(tool["annotations"]["destructiveHint"])
        schema = tool["inputSchema"]
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["required"], ["project"])
        self.assertEqual(set(schema["properties"]), {"project", "id"})
        self.assertEqual(replies[3]["result"]["structuredContent"], {"error": "project_out_of_scope"})
        for i, args in enumerate(invalid, 4):
            with self.subTest(arguments=args):
                self.assertTrue(replies[i]["result"]["isError"])
                self.assertEqual(replies[i]["result"]["structuredContent"], {"error": "invalid_mission_scope"})
        for i in range(4 + len(invalid), 4 + len(invalid) + len(denied)):
            self.assertEqual(replies[i]["error"]["code"], -32602)
        self.assertIn("mission_status", (ROOT / "skills/millwright-readiness/SKILL.md").read_text())

    def view(self, **args):
        scope = dict(project="garden", **args)
        expected = self.f("mission.status", **scope)
        replies = self.exchange(status(**scope), status(**scope))
        self.assertEqual(replies[3]["result"], replies[4]["result"])
        reply = replies[3]["result"]
        self.assertFalse(reply["isError"], reply)
        self.assertNotIn("PRIVATE", json.dumps(reply))
        data = reply["structuredContent"]
        self.assertEqual(json.loads(reply["content"][0]["text"]), data)
        self.assertEqual(set(data), {"state", "project", "missions", "human", "agent"})
        for key in ("state", "project", "human", "agent"):
            self.assertEqual(data[key], expected[key])
        projected = []
        for mission in expected["missions"]:
            checks = [{k: v for k, v in row.items() if k != "evidence"} for row in mission["checks"]]
            projected.append(dict(id=mission["id"], rev=mission["rev"], state=mission["state"], checks=checks))
        self.assertEqual(data["missions"], projected)
        return data

    def test_project_filter_shared_gaps_and_closure(self):
        f = self.f
        fields = {"hours": {"type": "integer", "label": "How many hours?"}}
        policy = {"intent": {"notice": {"scope": "residential", "audience": ["owner"], "fields": fields}}}
        f("project.create", id="garden", policy=policy)
        f("project.create", id="other")
        f("mission.set", project="other", id="launch", title="PRIVATE other",
          needs=[dict(kind="objective", id="PRIVATE-foreign")])
        f("ticket.submit", project="garden", title="Explain notice", scope=["app/**"],
          acceptance=["State the notice period"], authorized=True, rules=["notice"],
          verification={"State the notice period": {"path": "app/index.html", "contains": "24 hours"}})
        question = f("intent.inspect", project="garden", rule="notice")["question"]
        self.assertEqual(f("mission.portfolio")[0]["question"], question["id"])
        outcome = dict(kind="objective", id="conversion")
        f("mission.set", project="garden", id="launch", title="PRIVATE launch",
          needs=[outcome, dict(kind="decision", id="notice")])
        f("mission.set", project="garden", id="renew", title="PRIVATE renewal", needs=[outcome])
        all_rows = self.view()
        self.assertEqual(all_rows["human"][0]["missions"], ["launch"])
        self.assertCountEqual(all_rows["agent"][0]["missions"], ["launch", "renew"])
        launch = self.view(id="launch")
        self.assertEqual([m["id"] for m in launch["missions"]], ["launch"])
        self.assertEqual(launch["agent"][0]["missions"], ["launch"])
        self.assertNotIn("ticket", launch["agent"][0])
        denied = self.exchange(status(project="garden", id="absent"))[3]["result"]
        self.assertTrue(denied["isError"])
        self.assertEqual(denied["structuredContent"], {"error": "missing_mission"})

        # Only the authorized controller caller can reconcile work or answer the pending question.
        f("mission.scan", project="garden")
        f("decision.answer", question=question["id"], expected=question["rev"], answer={"hours": 24})
        revised = self.view(id="launch")
        self.assertEqual(revised["human"], [])
        ticket = revised["agent"][0]["ticket"]
        self.assertEqual(self.view(id="renew")["agent"][0]["ticket"], ticket)
        self.assertFalse(f("record", kind="ticket", id=ticket)["authorized"])
