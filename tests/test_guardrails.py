"""Property evidence on disposable Git mirrors, independent of any project's tooling."""
import json
import sys
import unittest
from unittest.mock import patch

from helper import Factory, ROOT
from test_control import git, repo
import test_assurance
import test_quality_mcp

sys.path.insert(0, str(ROOT / "engine"))
try:
    import guardrail_inventory as inventory
    import guardrails
    from quality_inventory import inventory as declarations
    from core import digest
finally:
    sys.path.pop(0)


class Adoption(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.app = self.f.home / "sample"

    def adopt(self, files, **options):
        repo(self.app, files)
        return self.f("project.adopt", id="garden", repos={"app": str(self.app)}, **options)

    def view(self):
        return self.f("quality.guardrails", project="garden")

    def test_advisory_and_project_boundary(self):
        p = self.adopt({"main.py": "answer = 42\n", "pyproject.toml": "[tool.coverage.report]\nfail_under = 0\n"})
        old = self.f("mission.status", project="garden")
        tasks = self.f("list", kind="ticket")
        self.assertNotIn("guardrails", old)
        view = self.view()
        self.assertEqual(view["index"], "current")
        self.assertEqual(view["pins"]["app"], git(self.app, "rev-parse", "HEAD"))
        self.assertIs(view["advisory"], True)
        coverage = view["properties"]["coverage"]
        self.assertEqual((coverage["state"], coverage["zero_floors"]), ("weak", 1))
        self.assertEqual(coverage["sources"][0]["threshold"], 0)
        self.assertTrue(any(i["reason"] == "zero_floor" for i in view["proposals"]))
        for entry in view["proposals"]:
            self.assertIs(entry["ticket"]["authorized"], False)
            self.assertEqual(entry["ticket"]["project"], p["id"])
        self.assertEqual(view["properties"]["external_review"]["state"], "unknown")
        status = self.f("mission.status", project="garden", guardrails=True)
        self.assertEqual(status.pop("guardrails"), view)
        self.assertEqual(status["state"], old["state"])
        self.assertEqual(status["agent"], old["agent"])
        self.assertEqual(self.f.fail("quality.guardrails", project="garden", apply=True), "invalid_scope")
        self.assertEqual(self.f.fail("mission.status", project="garden", guardrails=1), "invalid_mission")
        replies = test_quality_mcp.QualityTools().exchange(self.f, [
            ("tools/call", dict(name="quality_guardrails")),
            ("tools/call", dict(name="quality_guardrails", arguments={"project": "elsewhere"})),
        ])
        self.assertEqual(replies[3]["result"]["structuredContent"], view)
        self.assertTrue(replies[4]["result"]["isError"])
        self.assertEqual(replies[4]["result"]["structuredContent"], {"error": "unexpected_arguments"})
        self.assertEqual(self.f("record", kind="project", id="garden"), p)
        self.assertEqual(self.f("list", kind="ticket"), tasks)
        self.assertEqual(self.f("list", kind="assurance"), [])

    def test_matching_controller_controls_and_missing_evidence(self):
        p = self.adopt({"main.py": "x = 1\n"}, policy=dict(static_only=True, quality=dict(packs=["python"])))
        result = self.view()
        baseline = self.f("record", kind="quality_baseline", id=p["id"])
        scan = self.f("record", kind="quality_scan", id=baseline["scan"])
        for prop in ("syntax", "structure", "static_analysis"):
            proof = result["properties"][prop]
            self.assertEqual(proof["state"], "present")
            self.assertTrue(proof["verified"])
            self.assertTrue(all(row["report"] == scan["report"] for row in proof["controls"]))
            for row in proof["controls"]:
                self.assertEqual(row["history"]["observation"], "never_fired")
                self.assertIsNone(row["history"]["false_positives"])
                self.assertEqual(row["pack_seconds"], scan["seconds"]["python"])
        self.assertEqual(result["properties"]["traceability"]["state"], "weak")
        self.assertEqual(result["properties"]["tests"]["state"], "absent")
        # A declaration and a past verdict cannot fill a missing receipt.
        (self.f.home / "artifacts" / scan["report"]).unlink()
        current = self.view()["properties"]["structure"]
        self.assertEqual((current["state"], current["verified"]), ("weak", 0))
        self.assertEqual(self.f("record", kind="quality_baseline", id=p["id"]), baseline)

    def test_refresh_removal_and_stale_mirror(self):
        p = self.adopt({"main.py": "print('hello')", "pyproject.toml": "[tool.coverage.report]\nfail_under = 85\n"})
        initial = self.view()
        self.assertEqual(initial["properties"]["coverage"]["state"], "weak")
        (self.app / "pyproject.toml").unlink()
        git(self.app, "commit", "-am", "Remove the only threshold")
        self.assertEqual(self.view(), initial)
        self.f("project.refresh", project=p["id"], expected=p["rev"])
        after = self.view()
        self.assertNotEqual(after["pins"], initial["pins"])
        self.assertEqual(after["properties"]["coverage"]["state"], "absent")
        self.assertEqual(after["changes"]["previous"], initial["pins"])
        self.assertEqual(after["changes"]["observations"][0]["change"], "no_longer_observed")
        self.assertIn("no_longer_observed", [i["reason"] for i in after["proposals"]])
        git(p["mirrors"]["app"], "update-ref", "refs/heads/main", initial["pins"]["app"])
        stale = self.view()
        self.assertEqual((stale["index"], stale["pins"], stale["proposals"]), ("stale", {}, []))
        self.assertEqual({entry["state"] for entry in stale["properties"].values()}, {"unknown"})

    def test_comparable_coverage_drop_survives_a_repeat_refresh(self):
        content = "[tool.coverage.report]\nfail_under = {}\n"
        p = self.adopt({"main.py": "pass\n", "pyproject.toml": content.format(85)})
        self.assertIsNone(self.view()["changes"])
        (self.app / "pyproject.toml").write_text(content.format(70))
        git(self.app, "commit", "-am", "Change the minimum")
        after = self.f("project.refresh", project=p["id"], expected=p["rev"])
        report = self.view()
        row, = report["changes"]["observations"]
        self.assertEqual((row["change"], row["before"], row["after"]), ("lower_floor", 85, 70))
        self.assertIn("lower_floor", [i["reason"] for i in report["proposals"]])
        self.f("project.refresh", project=p["id"], expected=after["rev"])
        self.assertEqual(self.view()["changes"], report["changes"])

    def test_priority_uses_mission_without_requiring_a_stack(self):
        self.adopt({"main.zig": "pub fn main() void {}\n"})
        def record(question, **extra):
            self.f("guardrail.assess", project="garden", question=question, state="missing",
                   why="Nothing on this project answers it", **extra)
        def gaps(report):
            return [q for row in report["next"] if row["do"] == "offer" for q in row["questions"]]
        record("access.accessible")
        record("running.recovery")
        first = self.view()
        self.assertEqual({p["state"] for p in first["properties"].values()} & {"present", "weak"}, set())
        self.assertEqual(gaps(first), ["access.accessible", "running.recovery"])
        self.f("mission.set", project="garden", id="checkout", title="Collect payments reliably",
               needs=[dict(kind="delivery")])
        after = self.view()
        self.assertIn("money", after["risks"])
        self.assertEqual(gaps(after), ["running.recovery", "access.accessible"])
        self.assertEqual(first["properties"], after["properties"])
        # The mission breaks ties. It does not overrule what somebody marked as more important.
        record("access.accessible", importance="high", expected=1)
        self.assertEqual(gaps(self.view()), ["access.accessible", "running.recovery"])

    def test_an_unrecognized_stack_is_a_question_and_the_mission_orders_the_first_look(self):
        self.adopt({"main.py": "pass\n"})
        first = self.view()
        self.assertEqual(first["properties"]["tests"]["state"], "absent")
        self.assertEqual(first["proposals"], [])
        self.f("mission.set", project="garden", id="checkout", title="Collect payments reliably",
               needs=[dict(kind="delivery")])
        after = self.view()
        def looks(report):
            return [row["area"] for row in report["next"] if row["do"] == "look"]
        self.assertLess(looks(first).index("code"), looks(first).index("running"))
        self.assertLess(looks(after).index("running"), looks(after).index("code"))
        self.assertIn("money", after["risks"])
        self.assertEqual(first["properties"], after["properties"])


class BaselineControls(unittest.TestCase):
    def test_real_baseline_survivor_then_detection(self):
        f = Factory()
        self.addCleanup(f.close)
        source = f.home / "source"
        prefix = "import unittest, price\nclass Bill(unittest.TestCase):\n    def test_quote(self):\n        "
        repo(source, {"price.py": "def quote(n): return n * 2\n",
                      "test_price.py": prefix + "price.quote(3)\n        self.assertEqual(6, 6)\n"})
        rule = dict(id="pricing", cases=["test_quote"], cwd="app", argv=["python3", "-m", "unittest"])
        p = f("project.adopt", id="garden", repos=dict(app=str(source)), policy=dict(checks=[rule]))
        def evidence():
            return f("quality.guardrails", project="garden")["properties"]["effectiveness"]
        self.assertEqual(evidence()["state"], "weak")
        baseline = f("check.baseline", project="garden")
        self.assertFalse(baseline["passed"])
        self.assertEqual(baseline["tests"][0]["controls"][0]["outcome"], "survived")
        self.assertEqual(evidence()["controls"][0]["control"], "missed")
        (source / "test_price.py").write_text(prefix + "self.assertEqual(price.quote(3), 6)\n")
        git(source, "commit", "-am", "Verify the actual invoice")
        f("project.refresh", project="garden", expected=p["rev"])
        self.assertEqual(evidence()["controls"][0]["control"], "unknown")
        passed = f("check.baseline", project="garden")
        self.assertTrue(passed["passed"], passed["tests"])
        item = evidence()
        self.assertEqual(item["state"], "present")
        self.assertEqual(item["controls"][0]["report"], passed["id"])
        self.assertEqual(item["controls"][0]["observed"], {"detected": 1})
        self.assertFalse(f("list", kind="candidate"))


class Declarations(unittest.TestCase):
    def result(self, files, *, skipped=()):
        report = dict(declarations(files), revision="a" * 40, skipped=list(skipped))
        data = inventory.capture(files, report)
        return guardrails.summarize("garden", "current", {"app": data}, [], [], set())

    def test_tools_can_have_several_properties_and_no_authority(self):
        files = {
            "eslint.config.js": b'export default {rules: {"no-unused-vars":"error",complexity:["error", 20]}}',
            ".githooks/pre-push": b"#!/bin/sh\nnpx eslint --fix .\n",
            ".github/workflows/gates.yml": b"on: push\nsteps:\n- run: npx playwright test || true\n- run: task_local\n",
        }
        view = self.result(files)
        props = view["properties"]
        for prop in ("structure", "unused", "style", "journeys", "custom"):
            self.assertEqual(props[prop]["state"], "weak", prop)
            self.assertFalse(props[prop]["verified"])
        self.assertIn("push", {i["stage"] for i in props["style"]["sources"]})
        self.assertTrue(props["journeys"]["exceptions"])
        self.assertEqual(props["types"]["state"], "unknown")
        self.assertNotIn("task_local", json.dumps(view))

    def test_examples_descriptions_and_installs_cannot_supply_checks(self):
        files = {
            "tests/test_guardrails.py": b'repo({"pyproject.toml":"fail_under = 0"})',
            "lib/quality.py": b'TOOLS = "mypy format eslint mutation coverage"',
            "package.json": b'{"name":"build","description":"format and test code",'
                            b'"scripts":{"test":"echo no test configured"}}',
            "Makefile": b".PHONY: build\nsetup:\n\t./node_modules/.bin/playwright install chromium\n",
        }
        view = self.result(files)["properties"]
        for prop in ("types", "format", "style", "build", "effectiveness", "coverage", "journeys"):
            self.assertEqual(view[prop]["declarations"], 0, prop)
        self.assertEqual([x["tool"] for x in view["tests"]["sources"]], ["test_source"])
        self.assertTrue(view["custom"]["sources"])

    def test_literal_commands_and_different_threshold_semantics(self):
        files = {
            "pytest.ini": b"[pytest]\naddopts = --cov=local --cov-fail-under=0\n",
            "jest.config.js": b"module.exports = {coverageThreshold: {global: {lines: 91, statements: -2}}};",
            ".github/workflows/checks.yml": b"on: pull_request\nsteps:\n  - run: |\n      cargo clippy\n      cargo test\n",
        }
        view = self.result(files)["properties"]
        self.assertEqual(view["coverage"]["zero_floors"], 1)
        self.assertEqual({s["threshold"] for s in view["coverage"]["sources"]}, {-2, 0, 91})
        for prop in ("style", "tests"):
            self.assertEqual(view[prop]["sources"][0]["stage"], "workflow")

    def test_unparsed_manifest_and_local_control_scope(self):
        data = self.result({"package.json": b"{"})
        self.assertTrue(data["incomplete"])
        self.assertEqual(data["properties"]["build"]["state"], "unknown")
        spec = dict(include=["app/*.py"], exclude=["app/old.py"])
        fixtures = {"old.py": b"pass\n", "Gemfile": b""}
        def inputs(repo):
            report = dict(declarations(fixtures), revision="a" * 40, skipped=[])
            return inventory.capture(fixtures, report, repo, {"local": spec})
        self.assertEqual(inputs("app")["native"], [])
        self.assertIn("ruby", inputs("app")["languages"])
        fixtures["new.py"] = b"pass\n"
        self.assertEqual(inputs("app")["native"], [digest(spec)])
        self.assertEqual(inputs("other")["native"], [])

    def test_partial_index_does_not_prove_absence(self):
        view = self.result({"package.json": b" " * (256 * 1024 + 1)}, skipped=["link"])
        self.assertTrue(view["incomplete"])
        self.assertEqual(view["properties"]["journeys"]["state"], "unknown")

    def test_private_text_never_becomes_authority_or_report_content(self):
        files = {".env": b"pytest\n", "src/patient.py": b"password = 'printed_nowhere'",
                 "package.json": b'{"scripts":{"lint":"prettier --check . --seed PRIVATE_TEXT"}}'}
        view = self.result(files)
        self.assertIn("personal_data", view["risks"])
        self.assertEqual(view["properties"]["format"]["state"], "weak")
        self.assertFalse(view["properties"]["tests"]["sources"])
        for term in ("printed_nowhere", "PRIVATE_TEXT", "src/patient.py", "seed"):
            self.assertNotIn(term, json.dumps(view))


class IncidentHistory(test_assurance.Case):
    def setUp(self):
        super().setUp()
        self.adopt()
        self.configure()

    def run_trace(self):
        base = self.release(test_assurance.delivery.heads(self.project()), deferred=())
        bad = self.release(self.commit(load="slow"))
        self.commit(load="fast")
        trace, = self.c.call("check.periodic", dict(project="p"))["results"]
        self.assertEqual(trace["outcome"], "escape")
        return base, bad, trace

    def view(self):
        return self.c.call("quality.guardrails", dict(project="p"))

    def test_release_boundary_is_verified_separately_from_current_source_and_incident(self):
        base, bad, trace = self.run_trace()
        tickets = self.c.all("ticket")
        report = self.view()
        self.assertNotEqual(report["pins"], bad["manifest"]["pins"])
        row, = report["history"]["escapes"]
        self.assertEqual(row["attribution"], "release_pair")
        self.assertEqual(row["boundary"]["previous"], base["id"])
        self.assertEqual(row["boundary"]["pins"], bad["manifest"]["pins"])
        self.assertEqual(row["check"], digest("load"))
        self.assertEqual(report["history"]["incidents"], [row["incident"]])
        first = report["proposals"][0]
        self.assertEqual(first["incidents"], [trace["escape"]["incident"]])
        self.assertEqual((first["property"], first["reason"]), ("tests", "recorded_escape"))
        self.assertEqual(tickets, self.c.all("ticket"))
        self.assertNotIn("src/load", json.dumps(report))
        proposal = self.c.call("ticket.submit", first["ticket"])
        self.assertFalse(proposal["authorized"])
        self.assertEqual(self.c.call("ticket.submit", first["ticket"])["id"], proposal["id"])

    def test_missing_or_inconsistent_evidence_cannot_assign_a_regression(self):
        base, bad, trace = self.run_trace()
        row, = self.view()["history"]["escapes"]
        self.assertEqual(row["attribution"], "release_pair")
        for kind, record, changes in [
            ("release", base, dict(project="other")),
            ("release", bad, dict(manifest=dict(bad["manifest"], previous=None))),
            ("assurance_trace", trace, dict(check="other")),
            ("assurance_trace", trace, dict(runs=trace["runs"][1:])),
            ("assurance_trace", trace, dict(responsible=base["id"])),
        ]:
            with self.subTest(kind=kind, keys=list(changes)):
                self.c.put(kind, record["id"], dict(record, **changes))
                result, = self.view()["history"]["escapes"]
                self.assertEqual((result["attribution"], result["boundary"]), ("unconfirmed", None))
                self.c.put(kind, record["id"], record)
        (self.c.home / "artifacts" / row["boundary"]["passed_log"]).unlink()
        report = self.view()
        self.assertIsNone(report["history"]["escapes"][0]["boundary"])
        self.assertNotIn("recorded_escape", [i["reason"] for i in report["proposals"]])

    def test_disagreement_with_the_original_snapshot_or_event_is_unconfirmed(self):
        base, _, trace = self.run_trace()
        escape = trace["escape"]
        wrong = dict(escape, release=base["id"])
        swapped = [dict(r, log_ref=trace["runs"][-1-i]["log_ref"]) for i, r in enumerate(trace["runs"])]
        self.assertNotEqual(swapped, trace["runs"])
        changed = dict(escape, runs=swapped)
        for entry, observation in (
            (escape, dict(trace, escape=wrong)),
            (escape, dict(trace, escape=dict(escape, runs=[]))),
            (changed, dict(trace, runs=swapped)),
            (changed, dict(trace, runs=swapped, escape=changed)),
        ):
            self.c.put("escape", escape["id"], entry)
            self.c.put("assurance_trace", trace["id"], observation)
            row, = self.view()["history"]["escapes"]
            self.assertEqual(row["attribution"], "unconfirmed")
        self.c.put("escape", escape["id"], escape)
        self.c.put("assurance_trace", trace["id"], trace)
        self.assertEqual(self.view()["history"]["escapes"][0]["attribution"], "release_pair")

    def test_incomplete_escape_does_not_break_report_or_target_a_ticket(self):
        _, _, trace = self.run_trace()
        original = trace["escape"]
        for field in ("check", "trace", "release", "incident", "recorded", "pins", "state", "runs"):
            with self.subTest(field=field):
                self.c.put("escape", original["id"], {k: v for k, v in original.items() if k != field})
                report = self.view()
                row, = report["history"]["escapes"]
                self.assertIsNone(row["boundary"])
                self.assertFalse(any(p.get("incidents") for p in report["proposals"]))

    def test_acknowledging_a_real_escape_keeps_the_original_release_pair(self):
        _, _, trace = self.run_trace()
        self.configure(clear=[trace["escape"]["id"]])
        report = self.view()
        row, = report["history"]["escapes"]
        self.assertEqual((row["state"], row["attribution"]), ("cleared", "release_pair"))
        self.assertNotIn("recorded_escape", [item["reason"] for item in report["proposals"]])

    def test_incidents_and_withdrawals_are_bounded_leads_only(self):
        self.release(self.commit(load="slow"), deferred=(), state="withdrawn")
        for n in range(25):
            self.c.put("ticket", "id-" + str(n), dict(kind="incident", project="p", title="private"))
        self.c.put("ticket", "foreign", dict(kind="incident", project="different"))
        report = self.view()["history"]
        self.assertEqual(report["incidents"], ["id-" + str(n) for n in range(24, 0, -1)])
        self.assertTrue(report["truncated"]["incidents"])
        self.assertEqual(len(report["withdrawn"]), 1)
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(report["escapes"], [])

    def test_a_parser_change_needs_refresh_before_evidence_counts(self):
        self.assertEqual(self.view()["index"], "current")
        with patch.object(inventory, "parser", return_value="altered"):
            view = self.view()
        self.assertEqual((view["index"], view["pins"], view["proposals"]), ("stale", {}, []))

    def test_report_requires_owner(self):
        with patch.object(self.c, "role", "agent"), self.code("denied"):
            guardrails.handle(self.c, "quality.guardrails", {"project": "p"})
