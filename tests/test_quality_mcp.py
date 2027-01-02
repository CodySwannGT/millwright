import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helper import Factory, ROOT


class QualityTools(unittest.TestCase):
    def exchange(self, f, calls):
        messages = [
            (
                "initialize",
                dict(
                    protocolVersion="2025-11-25", capabilities={}, clientInfo=dict(name="test", version="1")
                ),
            ),
            ("notifications/initialized", {}),
            ("tools/list", {}),
            *calls,
        ]
        requests = [
            dict(jsonrpc="2.0", method=m, params=p, **({} if i == 1 else {"id": i}))
            for i, (m, p) in enumerate(messages)
        ]
        run = subprocess.run(
            [sys.executable, "-IB", ROOT / "scripts/millwright_mcp.py", "--project", "garden"],
            env=dict(os.environ, MW_HOME=str(f.home)),
            text=True,
            capture_output=True,
            input="".join(json.dumps(m) + "\n" for m in requests),
            timeout=20,
            check=True,
        )
        replies = {m["id"]: m for m in map(json.loads, run.stdout.splitlines())}
        return replies

    def test_controller_selection(self):
        with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
            import millwright_mcp as mcp

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ):
            root = Path(tmp)
            candidate = str(root / "installed candidate" / "millwright")
            installed = root / "bin/millwright"
            with patch.object(mcp, "ROOT", root), patch.object(subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, '{"ok":true,"result":{}}')
                os.environ["MW_BIN"] = candidate
                mcp.Quality("garden").invoke("quality_catalog", {})
                self.assertEqual(run.call_args.args[0], [candidate, "rpc"])

                del os.environ["MW_BIN"]
                self.assertEqual(mcp.Quality("garden").exe, root / "target/release/millwright")
                installed.parent.mkdir()
                installed.touch()
                os.environ["MW_BIN"] = ""
                self.assertEqual(mcp.Quality("garden").exe, installed)
                os.environ["MW_BIN"] = candidate
                self.assertEqual(mcp.Quality("garden").exe, candidate)

    def test_project_boundary_and_parity(self):
        f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="garden", policy=dict(quality=dict(packs=["python"])))
        f("ontology.put", project="garden", id="slot", meaning="An appointment that is still free", source="glossary", scope="office")
        before = f("record", kind="project", id="garden")
        expected = f("quality.evaluate", project="garden", rule="py.mutable-default")
        messages = [
            ("tools/call", dict(name="quality_intake")),
            ("tools/call", dict(name="evaluate_rule", arguments=dict(rule="py.mutable-default"))),
            ("tools/call", dict(name="quality_intake", arguments=dict(project="other"))),
            ("tools/call", dict(name="quality.retire")),
            ("tools/call", dict(name="guidance_audit")),
            ("tools/call", dict(name="guidance_audit", arguments=dict(project="other"))),
            ("tools/call", dict(name="github_inventory")),
            ("tools/call", dict(name="github_inventory", arguments=dict(project="other"))),
            ("tools/call", dict(name="project_knowledge", arguments=dict(query="appointment"))),
            ("tools/call", dict(name="project_knowledge", arguments=dict(query="appointment", project="other"))),
            ("tools/call", dict(name="project_knowledge", arguments=dict(query="appointment", limit=True))),
        ]
        replies = self.exchange(f, messages)
        self.assertCountEqual([item["name"] for item in replies[2]["result"]["tools"]], [
            "ticket_refinement", "metrics_timeline", "metrics_score", "metrics_reconcile",
            "metrics_catalog", "metrics_query", "metrics_compare", "metrics_explain", "improvement_next",
            "intent_inspect", "guidance_selection", "guidance_audit", "quality_intake",
            "quality_catalog", "evaluate_rule", "mission_status", "github_inventory", "quality_guardrails", "lanes_readiness",
            "project_knowledge",
        ])
        self.assertEqual(replies[3]["result"]["structuredContent"]["project"], "garden")
        self.assertEqual(replies[4]["result"]["structuredContent"]["metrics"], expected["metrics"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(replies[6]["error"]["code"], -32602)
        self.assertEqual(replies[7]["result"]["structuredContent"], f("guidance.audit", project="garden"))
        self.assertTrue(replies[8]["result"]["isError"])
        self.assertEqual(replies[9]["result"]["structuredContent"], dict(project="garden", bindings=[]))
        self.assertTrue(replies[10]["result"]["isError"])
        answer = replies[11]["result"]["structuredContent"]
        whole = f("ontology.ask", project="garden", query="appointment")
        self.assertTrue(whole["sources"] and whole["facts"])  # The owner sees both, and this adapter only what the factory knows.
        self.assertEqual(answer, {key: whole[key] for key in ("project", "facts", "authority", "authorized")})
        self.assertTrue(replies[12]["result"]["isError"])
        self.assertTrue(replies[13]["result"]["isError"])
        self.assertEqual(f("record", kind="project", id="garden"), before)
        self.assertTrue((ROOT / "skills/millwright-quality/SKILL.md").is_file())

    def test_lane_readiness_is_project_only_and_never_a_grant(self):
        from helper import BIN

        f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="garden")
        before = f("record", kind="project", id="garden")
        expected = f("lanes.readiness", project="garden")
        self.assertEqual(expected, dict(project="garden", mode="default", drift=[], incoming=0,
                                        awaiting_ports=0, ticket_grant_required=False, authorized=False))
        cli = subprocess.run([BIN, "lanes", "readiness", "--project", "garden", "--json"],
                             env=dict(os.environ, MW_HOME=str(f.home)), check=True, timeout=20,
                             text=True, capture_output=True)
        self.assertEqual(expected, json.loads(cli.stdout)["result"])
        self.assertEqual(f.fail("lanes.readiness", project="garden", approve=True), "invalid_lane_scope")
        messages = [
            ("tools/call", dict(name="lanes_readiness")),
            ("tools/call", dict(name="lanes_readiness", arguments=dict(project="elsewhere"))),
            ("tools/call", dict(name="lanes_readiness", arguments=dict(approve=True))),
            ("tools/call", dict(name="lanes.grant")),
            ("tools/call", dict(name="lanes_configure")),
        ]
        replies = self.exchange(f, messages)
        self.assertEqual(replies[3]["result"]["structuredContent"], expected)
        for key in (4, 5):
            self.assertTrue(replies[key]["result"]["isError"])
        for key in (6, 7):
            self.assertEqual(replies[key]["error"]["code"], -32602)
        self.assertEqual(before, f("record", kind="project", id="garden"))

    @staticmethod
    def inspect(arguments):
        return "tools/call", dict(name="intent_inspect", arguments=arguments)

    def test_intent_scope(self):
        f = Factory()
        self.addCleanup(f.close)
        scope = dict(project="garden", rule="notice")
        invalid = [
            {}, {"project": "garden"}, {"rule": "notice"}, dict(scope, project="other"),
            dict(scope, project="../garden"), dict(scope, rule="a..b"), dict(scope, rule="x/y"),
            dict(scope, rule=""), dict(scope, rule="x" * 101), dict(scope, rule=True),
            dict(scope, rule=["notice"]), dict(scope, answer={"hours": 99}),
        ]
        before = f("audit.verify")
        replies = self.exchange(f, [
            ("tools/call", dict(name="decision.answer", arguments={"question": "denied"})),
            *map(self.inspect, invalid),
        ])
        tools = {t["name"]: t for t in replies[2]["result"]["tools"]}
        inspector = tools["intent_inspect"]
        self.assertTrue(all(item["annotations"]["readOnlyHint"] for item in tools.values()))
        self.assertFalse(inspector["annotations"]["destructiveHint"])
        schema = inspector["inputSchema"]
        self.assertCountEqual(schema["required"], ["project", "rule"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(replies[3]["error"]["code"], -32602)
        for index, args in enumerate(invalid, 4):
            with self.subTest(arguments=args):
                rejected = replies[index]["result"]
                self.assertTrue(rejected["isError"])
                expected = "project_out_of_scope" if args.get("project") == "other" else "invalid_intent_scope"
                self.assertEqual(rejected["structuredContent"], {"error": expected})
        self.assertEqual(f("audit.verify"), before)

    def test_intent_readback(self):
        f = Factory()
        self.addCleanup(f.close)
        fields = {"hours": {"type": "integer", "label": "How many hours?"}}
        policy = {"intent": {"notice": {"scope": "residential", "audience": ["owner"], "fields": fields}}}
        f("project.create", id="garden", policy=policy)
        ticket = f("ticket.submit", project="garden", title="Explain notice", scope=["app/**"],
                   acceptance=["State the notice period"], authorized=True, rules=["notice"],
                   verification={"State the notice period": {"path": "app/index.html", "contains": "24 hours"}})
        scope = dict(project="garden", rule="notice")
        pending = f("intent.inspect", **scope)
        question = pending["question"]
        self.assertTrue(pending["configured"])
        self.assertEqual(pending["missing"], ["hours"])
        self.assertEqual(question["state"], "pending")
        self.assertIn(ticket["id"], question["tickets"])
        self.assertIsNone(pending["decision"])

        before = f("audit.verify")
        replies = self.exchange(f, [self.inspect(scope), self.inspect(dict(scope, rule="other.rule"))])
        self.assertEqual(replies[3]["result"]["structuredContent"], pending)
        self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"]), pending)
        self.assertEqual(replies[4]["result"]["structuredContent"],
                         dict(project="garden", rule="other.rule", configured=False))
        self.assertEqual(f("audit.verify"), before)
        self.assertEqual(f("record", kind="question", id=question["id"]), question)
        f("decision.answer", question=question["id"], expected=question["rev"], answer={"hours": 24})
        effective = f("intent.inspect", **scope)
        self.assertIsNone(effective["question"])
        self.assertEqual(effective["missing"], [])
        self.assertEqual(effective["decision"]["answer"], {"hours": 24})
        self.assertEqual(self.exchange(f, [self.inspect(scope)])[3]["result"]["structuredContent"], effective)
