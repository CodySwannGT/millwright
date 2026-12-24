"""Installed verification including real, network-isolated case observations."""
import json
import os
from pathlib import Path
import subprocess
import time
import unittest

from helper import BIN, Factory
from test_control import patch, repo
import test_quality_mcp


class CaseEvidence(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.directory = self.f.home / "demo"
        self.rule = "numbers"
        self.names = ["boundary", "rounding"] + ["positive" + str(i) for i in range(11)]
        self.old = "0\n"
        self.new = "1\n"

    def adopt(self, command=None, cases=None, **opts):
        program = ("from pathlib import Path\nnumber = int(Path('value').read_text())\n"
                   "report_case('boundary', number > 0)\nreport_case('rounding', round(number) == 1)\n"
                   "for i in range(11): report_case('positive'+str(i), i+number >= 0)\n")
        repo(self.directory, {"value": self.old, "helper": "same\n"})
        check = dict(id=self.rule, cwd="site", cases=cases or self.names,
                     argv=["python3", "-ISc", program if command is None else command], **opts)
        return self.f("project.adopt", id="garden", repos={"site": str(self.directory)}, policy=dict(checks=[check]))

    def ticket(self, names=None, edits=None):
        claim = "Result is positive and rounds to one"
        return self.f("ticket.submit", project="garden", title="Handle boundary", authorized=True,
                      scope=["site/**"], acceptance=[claim],
                      verification={claim: {"check": self.rule, "cases": names or self.names}},
                      edits=edits or [patch("value", self.old, self.new)])["id"]

    def test_preserved_file_requires_a_linked_change_on_the_real_base(self):
        f = self.f
        self.adopt(compare_paths=["site/value"])
        claim, guard = "Make the value positive", "Keep the helper"
        notice = dict(path="site/helper", equals="same\n")

        def attempt(link):
            tid = f("ticket.submit", project="garden", title=claim, authorized=True,
                    acceptance=[claim, guard], scope=["site/**"], verification={claim: link, guard: notice},
                    edits=[patch("value", self.old, self.new)])["id"]
            return f("run", ticket=tid)

        positive = dict(check=self.rule, cases=["boundary", "positive0"])
        missing = attempt(positive)
        self.assertEqual((missing["state"], missing["cause"]), ("repair", "acceptance_unchanged"))
        baseline = f("check.baseline", project="garden")
        self.assertFalse(baseline["passed"])
        # Other cases in this check changed from failing to passing. They are not the named outcome.
        for link in ([self.rule], dict(check=self.rule, cases=["positive0"])):
            failed = attempt(link)
            self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_unchanged"))
            prior = f("ticket.refine", ticket=failed["id"])["prior_failure"]
            self.assertTrue(prior["failures"][0]["matched_before"])
        self.assertEqual(f("list", kind="release"), [])
        fixed = f("run", ticket=missing["id"])
        self.assertEqual(fixed["state"], "completed", fixed.get("cause"))
        view = f("ticket.refine", ticket=fixed["id"], baseline=baseline["id"])["evidence"]
        self.assertEqual([c["regression"] for c in view["criteria"][0]["cases"]], ["fail_to_pass", "pass_to_pass"])
        self.assertEqual(view["criteria"][0]["change"],
                         dict(baseline=baseline["id"], check=self.rule, case="boundary"))
        self.assertTrue(view["criteria"][1]["matched_before"])
        self.assertEqual(len(f("list", kind="release")), 1)

    def test_unrelated_passing_case_cannot_turn_an_old_fact_into_a_fix(self):
        f = self.f
        command = "from pathlib import Path\nreport_case('notice',Path('helper').read_text().strip()=='same')"
        self.adopt(command=command, cases=["notice"], compare_paths=["site/value"])
        base = f("check.baseline", project="garden")
        self.assertTrue(base["passed"])
        claim, keep = "Replace the value", "Preserve the notice"
        link = dict(check=self.rule, cases=["notice"])
        t = f("ticket.submit", project="garden", title=claim, authorized=True, scope=["site/**"],
              acceptance=[claim, keep], verification={claim: dict(path="site/value", contains="0"), keep: link},
              edits=[patch("value", self.old, "0.0\n")])
        failed = f("run", ticket=t["id"])
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_unchanged"))
        self.assertEqual(f("list", kind="release"), [])
        f("ticket.revise", ticket=t["id"], expected=failed["rev"], changes=dict(
            verification={claim: dict(path="site/value", equals=self.new), keep: link},
            edits=[patch("value", self.old, self.new)]))
        good = f("run", ticket=t["id"])
        self.assertEqual(good["state"], "completed", good.get("cause"))
        row, preserved = f("ticket.refine", ticket=t["id"], baseline=base["id"])["evidence"]["criteria"]
        self.assertFalse(row["matched_before"])
        self.assertEqual(preserved["cases"][0]["regression"], "pass_to_pass")

    def test_stale_or_different_inputs_cannot_prove_a_mixed_change(self):
        f = self.f
        p = self.adopt(compare_paths=["site/value"])
        f("check.baseline", project="garden")
        f("project.policy", project="garden", expected=p["rev"], policy=dict(p["policy"], timeout=71))
        changes = [patch("value", self.old, self.new)]
        t = f("ticket.submit", project="garden", title="Make the value positive", authorized=True,
              acceptance=["positive", "notice"], scope=["site/**"], verification={
                  "positive": dict(check=self.rule, cases=["boundary"]),
                  "notice": dict(path="site/helper", contains="same")}, edits=changes)
        first = f("run", ticket=t["id"])
        self.assertEqual((first["state"], first["cause"]), ("repair", "acceptance_unchanged"))
        baseline = f("check.baseline", project="garden")
        self.assertFalse(baseline["passed"])
        f("ticket.revise", ticket=t["id"], expected=first["rev"],
          changes=dict(edits=[changes[0] + patch("helper", "same\n", "same plus another input\n")]))
        second = f("run", ticket=t["id"])
        self.assertEqual((second["state"], second["cause"]), ("repair", "acceptance_unchanged"))
        receipt = f("ticket.refine", ticket=t["id"], baseline=baseline["id"])["evidence"]
        self.assertEqual(receipt["criteria"][0]["cases"][0]["reason"], "inputs_changed")
        self.assertEqual(f("list", kind="release"), [])

    def test_change_is_measured_even_without_a_file_guard(self):
        f = self.f
        p = self.adopt(compare_paths=["site/value"])
        claim, keep = "Handle both boundaries", "Keep positive inputs"
        link = dict(check=self.rule, cases=["boundary", "rounding"], must_change=True)
        verify = {claim: link, keep: dict(check=self.rule, cases=["positive0"])}
        t = f("ticket.submit", project="garden", title=claim, authorized=True, scope=["site/**"],
              acceptance=[claim, keep], verification=verify, edits=[patch("value", self.old, self.new)])
        req = dict(ticket=t["id"])
        self.assertIn("change_baseline_required", f("ticket.refine", **req)["blockers"])
        self.assertFalse(f("check.baseline", project="garden")["passed"])
        ready = f("ticket.refine", **req)
        self.assertTrue(ready["implementation"]["ready"], ready["blockers"])
        self.assertTrue(ready["criteria"][0]["must_change"])
        self.assertEqual(ready["criteria"][0]["link"], link)
        self.assertNotIn("must_change", ready["criteria"][1])
        wider = dict(link, cases=["boundary", "positive0"])
        proposal = f("ticket.refine", **req, changes=dict(verification={claim: wider, keep: verify[keep]}))
        self.assertIn("change_not_reproduced", proposal["blockers"])
        self.assertEqual(f("list", kind="reservation"), [])
        f("project.policy", project="garden", expected=p["rev"], policy=dict(p["policy"], timeout=71))
        self.assertIn("change_baseline_required", f("ticket.refine", **req)["blockers"])
        base = f("check.baseline", project="garden")
        done = f("run", **req)
        self.assertEqual(done["state"], "completed", done.get("cause"))
        fixed, guard = f("ticket.refine", **req, baseline=base["id"])["evidence"]["criteria"]
        self.assertEqual(fixed["change"], dict(baseline=base["id"], check=self.rule, cases=link["cases"]))
        self.assertEqual([c["regression"] for c in fixed["cases"]], ["fail_to_pass"] * 2)
        self.assertNotIn("change", guard)
        self.assertEqual(guard["cases"][0]["regression"], "pass_to_pass")

    def test_a_changed_file_cannot_mask_incomparable_behavior(self):
        f = self.f
        self.adopt(compare_paths=["site/value"])
        before = f("check.baseline", project="garden")
        claim, phone = "Correct the boundary", "Add the phone number"
        t = f("ticket.submit", project="garden", title=claim, authorized=True, scope=["site/**"],
              acceptance=[claim, phone], verification={
                  claim: dict(check=self.rule, cases=["boundary"], must_change=True),
                  phone: dict(path="site/helper", contains="555-0110", must_change=True)},
              edits=[patch("value", self.old, self.new) + patch("helper", "same\n", "555-0110\n")])
        failed = f("run", ticket=t["id"])
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_unchanged"))
        view = f("ticket.refine", ticket=t["id"], baseline=before["id"])
        self.assertEqual(view["prior_failure"]["failures"],
                         [dict(index=0, ticket=t["id"], change_problem="inputs_changed")])
        repaired, new = view["evidence"]["criteria"]
        self.assertFalse(new["matched_before"])
        self.assertEqual(repaired["cases"][0]["reason"], "inputs_changed")
        self.assertEqual(f("list", kind="release"), [])

    def test_an_explicit_change_observes_the_candidate_even_after_cache_priming(self):
        f = self.f
        self.adopt(components=["site"], compare_paths=["site/value"])
        base = f("check.baseline", project="garden")
        t = f("ticket.submit", project="garden", title="Fix the boundary", authorized=True, scope=["site/**"],
              acceptance=["positive"], verification={
                  "positive": dict(check=self.rule, cases=["boundary"], must_change=True)},
              edits=[patch("value", self.old, self.new)])
        verified = f("run", ticket=t["id"], until="verify")
        self.assertEqual(verified["state"], "integrating", verified.get("cause"))
        scope = dict(ticket=t["id"], attempt=verified["attempt"])
        value = Path(f("record", kind="workspace", id=verified["attempt"])["paths"]["site"]) / "value"
        for body in (self.old + "\n", self.new):
            value.write_text(body)
            cid = f("git.commit", **scope)["id"]
            report = f("check.run", candidate=cid)
        self.assertTrue(report["passed"])
        self.assertFalse(report["tests"][0]["cached"])
        change = report["review"]["criteria"][0]["change"]
        self.assertEqual(change, dict(baseline=base["id"], check=self.rule, cases=["boundary"]))

    def test_matching_baseline_preserves_all_thirteen_observations(self):
        f = self.f
        self.adopt(compare_paths=["site/value"])
        before = f("check.baseline", project="garden")
        self.assertFalse(before["passed"])
        tid = self.ticket()
        done = f("run", ticket=tid)
        self.assertEqual(done["state"], "completed", done.get("cause"))
        req = dict(ticket=tid, baseline=before["id"])
        audit = f("audit.verify")
        view = f("ticket.refine", **req)
        self.assertFalse(view["grants_execution"])
        receipt = view["evidence"]
        self.assertEqual(receipt["candidate"], done["candidate"])
        self.assertEqual(receipt["baseline"], before["id"])
        cases = receipt["criteria"][0]["cases"]
        self.assertEqual([item["regression"] for item in cases], ["fail_to_pass"]*2 + ["pass_to_pass"]*11)
        self.assertTrue(all(item["state"]=="passed" and item["mutation"]=="unknown" for item in cases))
        self.assertNotIn("report_case(", json.dumps(view))
        cli = subprocess.check_output(
            [BIN, "ticket", "refine", "--ticket", tid, "--baseline", before["id"]],
            env=dict(os.environ, MW_HOME=str(f.home)), timeout=30)
        self.assertEqual(json.loads(cli)["result"], view)
        answers = test_quality_mcp.QualityTools().exchange(f, [("tools/call", dict(name="ticket_refinement", arguments=req))])
        self.assertEqual(answers[3]["result"]["structuredContent"], view)
        self.assertEqual(f("audit.verify"), audit)
        self.assertEqual(f("release.readback", release=done["release"])["artifact"],
                         f("check.show", candidate=done["candidate"])[0]["manifest"]["artifact"])

    def test_earlier_repair_and_wrong_inputs(self):
        f = self.f
        self.adopt(compare_paths=["site/value"])
        before = f("check.baseline", project="garden")
        bad = self.ticket(edits=[patch("value", self.old, "-1\n")])
        broken = f("run", ticket=bad)
        earlier = f("ticket.refine", ticket=bad, baseline=before["id"])["evidence"]
        first = earlier["criteria"][0]["cases"][0]
        self.assertEqual(first["state"], "failed")
        self.assertEqual(first["regression"], "unknown")
        edits = [patch("value", self.old, self.new)]
        self.assertIsNone(f("ticket.refine", ticket=bad, changes=dict(value="new request"))["evidence"])
        f("ticket.revise", ticket=bad, expected=broken["rev"], changes=dict(edits=edits))
        self.assertIsNone(f("ticket.refine", ticket=bad)["evidence"])
        done = f("run", ticket=bad)
        self.assertEqual(done["state"], "completed", done.get("cause"))
        fixed = f("ticket.refine", ticket=bad, baseline=earlier["run"])["evidence"]
        self.assertEqual(fixed["criteria"][0]["cases"][0]["regression"], "fail_to_pass")
        self.assertNotEqual(fixed["candidate"], earlier["candidate"])
        other = f("check.baseline", project="garden")
        view = f("ticket.refine", ticket=bad, baseline=other["id"])
        self.assertEqual(view["evidence"]["criteria"][0]["cases"][0]["reason"], "wrong_revision")

    def test_a_fix_for_only_the_named_boundary_fails_its_neighbor(self):
        f = self.f
        old = "def eligible(n): return n > 10\n"
        narrow = "def eligible(n): return n == 10\n"
        fixed = "def eligible(n): return n >= 10\n"
        repo(self.directory, {"offers.py": old})
        cases = ["at-threshold", "above-threshold"]
        program = ("from offers import eligible\nreport_case('at-threshold', eligible(10))\n"
                   "report_case('above-threshold', eligible(11))")
        check = dict(id="offer", cwd="site", argv=["python3", "-c", program], cases=cases,
                     compare_paths=["site/offers.py"])
        f("project.adopt", id="garden", repos={"site": str(self.directory)}, policy={"checks": [check]})
        baseline = f("check.baseline", project="garden")
        claim = "An order qualifies from ten items onward"
        tid = f("ticket.submit", project="garden", title=claim, scope=["site/offers.py"],
                authorized=True, acceptance=[claim], verification={claim: dict(check="offer", cases=cases)},
                edits=[patch("offers.py", old, narrow)])["id"]
        req = dict(ticket=tid, baseline=baseline["id"])
        broken = f("run", ticket=tid)
        rows = f("ticket.refine", **req)["evidence"]["criteria"][0]["cases"]
        self.assertEqual([c["state"] for c in rows], ["passed", "failed"])
        self.assertEqual([c["regression"] for c in rows], ["unknown", "unknown"])
        self.assertEqual(f("list", kind="release"), [])
        f("ticket.revise", ticket=tid, expected=broken["rev"], changes=dict(edits=[patch("offers.py", old, fixed)]))
        self.assertEqual(f("run", ticket=tid)["state"], "completed")
        rows = f("ticket.refine", **req)["evidence"]["criteria"][0]["cases"]
        self.assertEqual([c["regression"] for c in rows], ["fail_to_pass", "pass_to_pass"])

    def test_comparison_keeps_unrelated_changes_and_cross_project_receipts_out(self):
        f = self.f
        p = self.adopt(compare_paths=["site/value"])
        before = f("check.baseline", project="garden")
        f("project.adopt", id="other", repos={"site": str(self.directory)}, policy=p["policy"])
        foreign = f("check.baseline", project="other")
        tid = self.ticket(edits=[patch("value", self.old, self.new) + patch("helper", "same\n", "changed\n")])
        done = f("run", ticket=tid)
        self.assertEqual(done["state"], "completed", done.get("cause"))
        case = f("ticket.refine", ticket=tid, baseline=before["id"])["evidence"]["criteria"][0]["cases"][0]
        self.assertEqual((case["regression"], case["reason"]), ("unknown", "inputs_changed"))
        self.assertEqual(f.fail("ticket.refine", ticket=tid, baseline=foreign["id"]), "unknown_reference")
        answers = test_quality_mcp.QualityTools().exchange(f, [("tools/call", dict(
            name="ticket_refinement", arguments=dict(ticket=tid, baseline=foreign["id"])))])
        self.assertTrue(answers[3]["result"]["isError"])
        self.assertNotIn(foreign["id"], json.dumps(answers[3]))
        f("project.policy", project="garden", expected=p["rev"], policy=dict(p["policy"], timeout=71))
        self.assertIsNone(f("ticket.refine", ticket=tid)["evidence"])

    def test_legacy_check_still_runs_but_printed_label_is_not_a_case_result(self):
        f = self.f
        self.adopt("from pathlib import Path\nassert Path('value').exists()\nprint('boundary')", cases=["boundary"])
        tid = self.ticket(["boundary"])
        blocked = f("run", ticket=tid)
        self.assertEqual(blocked["cause"], "incomplete_coverage")
        view = f("ticket.refine", ticket=tid)
        item = view["evidence"]["criteria"][0]
        self.assertEqual(item["cases"][0]["state"], "unknown")
        self.assertEqual(item["missing"], [self.rule])
        self.assertEqual(f("list", kind="release"), [])
        receipt, = f("check.show", candidate=blocked["candidate"])
        self.assertEqual(receipt["tests"][0]["state"], "passed")

    def test_a_source_check_cannot_earn_credit_from_generated_metadata(self):
        f = self.f
        self.adopt("from pathlib import Path\n"
                   "report_case('boundary', Path('../MILLWRIGHT-RELEASE.json').exists())",
                   cases=["boundary"], compare_paths=["site/value"])
        baseline = f("check.baseline", project="garden")
        tid = self.ticket(["boundary"])
        result = f("run", ticket=tid)
        self.assertNotEqual(result["state"], "completed")
        row = f("ticket.refine", ticket=tid, baseline=baseline["id"])["evidence"]["criteria"][0]
        self.assertEqual(row["cases"][0]["state"], "failed")
        self.assertEqual(row["cases"][0]["regression"], "unknown")
        self.assertEqual(f("list", kind="release"), [])

    def test_unittest_must_detect_a_fault_and_keep_the_same_test(self):
        f = self.f
        test = """import unittest, billing
class Rate(unittest.TestCase):
    def test_price(self):
        self.assertEqual(billing.cost(2), 12)
"""
        old = "def cost(n): return n*5\n"
        new = "def cost(n): return n*6\n"
        repo(self.directory, {"billing.py": old, "test_rate.py": test})
        check = dict(id="numbers", cwd="site", argv=["python3", "-m", "unittest"], cases=["test_price"],
                     components=["site"], compare_paths=["site/billing.py"])
        f("project.adopt", id="garden", repos={"site": str(self.directory)}, policy={"checks": [check]})
        before = f("check.baseline", project="garden")
        tid = self.ticket(["test_price"], [patch("billing.py", old, new)])
        verified = f("run", ticket=tid, until="verify")
        self.assertEqual(verified["state"], "integrating")
        req = dict(ticket=tid, baseline=before["id"])
        view = f("ticket.refine", **req)["evidence"]
        row, = view["criteria"][0]["cases"]
        self.assertEqual((row["state"], row["mutation"], row["regression"]), ("passed","detected","fail_to_pass"))
        self.assertEqual(view["scope"], "named_cases_only")
        proof, = f("check.show", candidate=verified["candidate"])
        self.assertEqual(proof["review"]["criteria"][0]["cases"][0]["mutation"], "detected")
        self.assertNotIn("billing.cost", json.dumps(view))
        token = self.f.home / "inspector"
        scope = dict(ticket=tid, attempt=verified["attempt"])
        f("access.grant", actor="inspector", output=str(token), actions=["evidence","logs"],
          expires=int(time.time())+90, **scope)

        def request(op, **args):
            return f.rpc(dict(token=token.read_text().strip(), op=op, args=dict(scope, **args)))

        diagnostic = request("logs")["result"]["verification"]
        self.assertNotIn("argv", diagnostic["tests"][0])
        self.assertIn(proof["tests"][0]["artifact"], proof["private_evidence"])
        for archive in [*proof["private_evidence"], proof["manifest"]["artifact"]]:
            self.assertNotIn(archive, diagnostic["evidence"])
            self.assertEqual(request("evidence", hash=archive)["reason"], "denied")
        self.assertTrue(request("evidence", hash=proof["tests"][0]["log_ref"])["ok"])

        path = f("record", kind="workspace", id=verified["attempt"])["paths"]["site"]
        (Path(path)/"test_rate.py").write_text(test.replace("12)", "13)"))
        # A different manual candidate in this same attempt cannot inherit A's proof.
        updated = f("git.commit", **scope)
        self.assertIsNone(f("ticket.refine", **req)["evidence"])
        second = f("check.run", candidate=updated["id"])
        self.assertFalse(second["passed"])
        new_view = f("ticket.refine", **req)["evidence"]
        self.assertEqual(new_view["candidate"], updated["id"])
        changed, = new_view["criteria"][0]["cases"]
        self.assertEqual(changed["state"], "failed")
        self.assertEqual(changed["regression"], "unknown")

    def test_changing_the_oracle_cannot_turn_a_red_base_into_a_repair(self):
        f = self.f
        suite = ("import unittest, billing\nclass Rate(unittest.TestCase):\n"
                 "    def test_price(self):\n        self.assertEqual(billing.cost(2), 12)\n")
        repo(self.directory, {"billing.py": "def cost(n): return n*5\n", "test_rate.py": suite})
        # Even an overbroad implementation boundary must preserve unittest's oracle.
        check = dict(id=self.rule, cwd="site", argv=["python3", "-m", "unittest"], cases=["test_price"],
                     compare_paths=["site/billing.py", "site/test_rate.py"])
        f("project.adopt", id="garden", repos={"site": str(self.directory)}, policy={"checks": [check]})
        before = f("check.baseline", project="garden")
        tid = self.ticket(["test_price"], [patch("test_rate.py", suite, suite.replace("12)", "10)"))])
        verified = f("run", ticket=tid, until="verify")
        self.assertEqual(verified["state"], "integrating")
        evidence = f("ticket.refine", ticket=tid, baseline=before["id"])["evidence"]
        case, = evidence["criteria"][0]["cases"]
        self.assertEqual((case["regression"], case["reason"]), ("unknown", "tests_changed"))
        self.assertEqual(case["mutation"], "detected")
        same = f("ticket.refine", ticket=tid, baseline=evidence["run"])["evidence"]
        self.assertEqual(same["criteria"][0]["cases"][0]["reason"], "wrong_revision")

    def test_one_case_cannot_count_twice_or_be_ambiguous_across_classes(self):
        f = self.f
        suite = """import unittest, billing
class Rate(unittest.TestCase):
    def test_price(self):
        self.assertEqual(billing.cost(2), 12)
"""
        old = "def cost(n): return n*5\n"
        new = "def cost(n): return n*6\n"
        repo(self.directory, {"billing.py": old, "test_rate.py": suite})
        cases = ["test_price", "test_rate.Rate.test_price"]
        check = dict(id=self.rule, cwd="site", argv=["python3", "-m", "unittest"], cases=cases)
        f("project.adopt", id="garden", repos={"site": str(self.directory)}, policy={"checks": [check]})
        tid = self.ticket(cases, [patch("billing.py", old, new)])
        blocked = f("run", ticket=tid)
        self.assertEqual(blocked["cause"], "incomplete_coverage")
        first = f("ticket.refine", ticket=tid)["evidence"]["criteria"][0]
        self.assertEqual([c["state"] for c in first["cases"]], ["unknown", "unknown"])
        extra = suite + "\nclass Alternate(Rate): pass\n"
        changes = dict(edits=[patch("billing.py", old, new) + patch("test_rate.py", suite, extra)])
        f("ticket.revise", ticket=tid, expected=blocked["rev"], changes=changes)
        second = f("run", ticket=tid)
        self.assertEqual(second["cause"], "incomplete_coverage")
        row = f("ticket.refine", ticket=tid)["evidence"]["criteria"][0]
        self.assertEqual([c["state"] for c in row["cases"]], ["unknown", "passed"])
        self.assertEqual(f("list", kind="release"), [])

    def test_reuse_keeps_original_provenance_without_claiming_another_repair(self):
        f = self.f
        self.adopt(components=["site"], compare_paths=["site/value"])
        base = f("check.baseline", project="garden")
        tid = self.ticket()
        verified = f("run", ticket=tid, until="verify")
        original = f("ticket.refine", ticket=tid)["evidence"]
        repeated = f("check.run", candidate=verified["candidate"], fresh=True)
        self.assertTrue(repeated["passed"])
        self.assertFalse(repeated["tests"][0]["cached"])
        # Return to the same component after an intervening change. The proof
        # must say where the original pass was actually observed.
        scope = dict(ticket=tid, attempt=verified["attempt"])
        value = Path(f("record", kind="workspace", id=verified["attempt"])["paths"]["site"]) / "value"
        for body in (self.old + "\n", self.new):
            value.write_text(body)
            cid = f("git.commit", **scope)["id"]
            report = f("check.run", candidate=cid)
        self.assertTrue(report["passed"])
        self.assertNotEqual(original["run"], repeated["run"])
        item = f("ticket.refine", ticket=tid, baseline=base["id"])["evidence"]["criteria"][0]["cases"][0]
        self.assertEqual((item["state"], item["regression"], item["reason"]), ("passed", "unknown", "cached_observation"))
        self.assertTrue(item["cached"])
        self.assertEqual(item["reused_from"], repeated["run"])
