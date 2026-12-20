"""Exercise refinement, admission and actual proof through the installed controller."""

import hashlib
import json
import unittest

from helper import Factory
from test_control import patch, repo
import test_quality_mcp


class TicketRefinement(unittest.TestCase):
    def setUp(self):
        self.f = f = Factory()
        self.addCleanup(f.close)
        self.draft = dict(project="garden", title="Clean up the guide")
        self.path = "site/guide.txt"

    def adopt(self, **policy):
        root = self.f.home / "site"
        repo(root, {"guide.txt": "old\n", "other": "protected\n"})
        return self.f("project.adopt", id="garden", repos={"site": str(root)},
                      policy={"static_only": True, **policy})

    def test_rough_intake_and_mixed_claims(self):
        f = self.f
        f("project.create", id="garden", policy={"static_only": True})
        t = f("ticket.submit", **self.draft)
        req = {"ticket": t["id"]}
        self.assertTrue({"authorization", "missing_scope", "missing_acceptance"}
                        <= set(f("explain", **req)["reasons"]))
        vague = f("ticket.revise", **req, expected=t["rev"],
                  changes=dict(scope=["app/note"], acceptance=["looks good"], authorized=True))
        why = f("explain", **req)
        self.assertFalse(why["eligible"])
        self.assertIn("unverified_acceptance", why["reasons"])
        self.assertIn("ticket.refine", why["next"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        self.assertEqual(f.fail("run", **req), "ineligible")
        self.assertEqual(f("list", kind="reservation"), [])
        self.assertEqual(f("list", kind="question"), [])
        plan = dict(acceptance=["product", "looks good"])
        result = f("ticket.refine", **req, changes=plan)
        self.assertEqual(result["unresolved"], [dict(index=1, reason="no_verifier")])
        self.assertEqual(result["criteria"][0]["checks"], ["product"])
        self.assertFalse(result["grants_execution"])
        self.assertEqual(f("status", **req)["rev"], vague["rev"])
        self.assertEqual(f.fail("ticket.refine", **req, changes={"authorized": True}), "invalid_refinement")

    def test_repair_then_verify_actual_artifact(self):
        self.adopt()
        f = self.f
        t = f("ticket.submit", **self.draft)
        req = dict(ticket=t["id"])
        claim = "Guide has exactly one line with the new heading"
        goal = "Visitor hours\n"
        bindings = {claim: dict(path=self.path, equals=goal)}
        proposed = dict(scope=[self.path], acceptance=[claim], verification=bindings)
        inspection = f("ticket.refine", **req, changes=proposed)
        self.assertEqual(inspection["unresolved"], [])
        self.assertIn("authorization", inspection["blockers"])
        self.assertNotIn(goal, str(inspection))
        partial = f("ticket.revise", **req, expected=t["rev"], changes=proposed)
        self.assertFalse(partial["authorized"])
        self.assertEqual(f.fail("ticket.revise", **req, expected=t["rev"], changes=dict(authorized=True)),
                         "stale_revision")
        f("ticket.revise", **req, expected=partial["rev"],
          changes=dict(authorized=True, edits=[patch("guide.txt", "old\n", "almost\n")]))
        failed = f("run", **req)
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_mismatch"))
        proof, = f("check.show", candidate=failed["candidate"])
        self.assertFalse(proof["review"]["criteria"][0]["matched"])
        feedback = f("ticket.refine", **req)["prior_failure"]
        self.assertEqual(feedback["failures"][0]["operator"], "equals")
        self.assertEqual(feedback["run"], proof["run"])
        self.assertNotIn(goal, str(feedback))
        self.assertEqual(f("list", kind="release"), [])
        f("ticket.revise", **req, expected=failed["rev"], changes=dict(edits=[patch("guide.txt", "old\n", goal)]))
        done = f("run", **req)
        self.assertEqual(done["state"], "completed")
        receipt, = f("check.show", candidate=done["candidate"])
        self.assertTrue(receipt["review"]["criteria"][0]["matched"])
        self.assertIn("acceptance", receipt["manifest"])
        self.assertEqual(f("release.readback", release=done["release"])["artifact"], receipt["manifest"]["artifact"])
        self.assertEqual(done["tries"], 2)

    def test_scoped_assertions_and_revisions(self):
        self.adopt()
        f = self.f
        base = dict(**self.draft, acceptance=["result"], authorized=True, scope=[self.path])
        for bad in ([], ["ok", "ok"], {"path": self.path, "contains": "  "}, {"path": self.path, "exec": "x"},
                    {"path": self.path, "exists": 1}, {"path": self.path, "sha256": "bad"}):
            self.assertEqual(f.fail("ticket.submit", **base, verification={"result": bad}), "invalid_verification")
        for path in ("/outside", "site/../other", "site//other", "site/./other"):
            self.assertEqual(f.fail("ticket.submit", **base, verification={"result": {"path": path, "exists": True}}),
                             "invalid_verification_path")
        t = f("ticket.submit", **base, verification={"result": {"path": "site/other", "exists": True}})
        req = {"ticket": t["id"]}
        self.assertEqual(f("ticket.refine", **req)["unresolved"][0]["reason"], "assertion_outside_scope")
        t = f("ticket.revise", **req, expected=t["rev"], changes=dict(
            verification={"result": dict(path=self.path, sha256=hashlib.sha256(b"new\n").hexdigest())}))
        self.assertTrue(f("explain", **req)["eligible"])
        f("ticket.revise", **req, expected=t["rev"], changes=dict(acceptance=["other outcome"]))
        self.assertIn("unverified_acceptance", f("explain", **req)["reasons"])

    def test_authority_is_separate_and_policy_is_additive(self):
        self.adopt(checks=[dict(id="notice", argv=["python3", "-V"])],
                   review={"require_bindings": True, "bindings": {"guide": ["notice"]}})
        f = self.f
        t = f("ticket.submit", **self.draft, scope=[self.path], acceptance=["guide"],
              verification={"guide": dict(path=self.path, contains="Guide")})
        req = dict(ticket=t["id"])
        view = f("ticket.refine", **req)
        self.assertIn("authorization", view["blockers"])
        self.assertEqual(view["criteria"][0]["checks"], ["notice"])
        self.assertEqual(view["criteria"][0]["path"], self.path)
        self.assertEqual(f("ticket.refine", **req, changes=dict(verification={"guide": ["invented"]}))
                         ["unresolved"][0]["reason"], "check_unavailable")
        weaker = f("ticket.refine", **req, changes=dict(acceptance=["notice"]))
        self.assertEqual(weaker["unresolved"][0]["reason"], "policy_binding_required")
        self.assertEqual(f.fail("claim", **req), "ineligible")

    def test_mcp_cannot_change_scope_or_supply_its_own_certifier(self):
        self.adopt()
        f = self.f
        t = f("ticket.submit", **self.draft, scope=[self.path], authorized=True, acceptance=["self reported"],
              role="evaluation", instrument="protected_comparison", release_request={"revision": 1})
        self.assertIn("unverified_acceptance", f("explain", ticket=t["id"])["reasons"])
        f("ticket.revise", ticket=t["id"], expected=t["rev"],
          changes=dict(verification={"self reported": {"path": self.path, "exists": True}}))
        self.assertIn("protected_evaluation", f("explain", ticket=t["id"])["reasons"])
        self.assertEqual(f.fail("run", ticket=t["id"]), "ineligible")
        f("project.create", id="other")
        private = f("ticket.submit", project="other", title="private source", acceptance=["other claim"])
        audit = f("audit.verify")
        requests = [("tools/call", dict(name="ticket_refinement", arguments=value)) for value in
                    (dict(ticket=t["id"]), dict(ticket=private["id"]), dict(ticket=t["id"], changes={}))]
        answers = test_quality_mcp.QualityTools().exchange(f, requests)
        self.assertEqual(answers[3]["result"]["structuredContent"], f("ticket.refine", ticket=t["id"]))
        self.assertTrue(answers[4]["result"]["isError"])
        self.assertNotIn("other claim", json.dumps(answers[4]))
        self.assertTrue(answers[5]["result"]["isError"])
        self.assertEqual(f("audit.verify"), audit)

    def test_combined_delivery_rechecks_surviving_contract(self):
        self.adopt()
        f = self.f
        def submit(text, before, after):
            return f("ticket.submit", project="garden", title=text, authorized=True, scope=[self.path],
                     acceptance=[text], verification={text: dict(path=self.path, contains=text)},
                     edits=[patch("guide.txt", before, after)])["id"]
        first = submit("Visitors", "old\n", "Visitors\n")
        a = f("run", ticket=first, until="verify")
        self.assertEqual(a["state"], "integrating")
        self.assertEqual(f.fail("ticket.refine", ticket=first, changes={"scope": ["site/*"]}), "active_or_complete")
        f("git.land", candidate=a["candidate"], defer_release=True)
        second = submit("Hours", "Visitors\n", "Hours\n")
        failed = f("run", ticket=second)
        self.assertEqual(failed["cause"], "acceptance_mismatch")
        self.assertEqual(f("ticket.refine", ticket=second)["prior_failure"]["failures"][0]["ticket"], first)
        self.assertEqual(f("status", ticket=first)["state"], "integrated")
        self.assertEqual(f("list", kind="release"), [])
        f("ticket.revise", ticket=second, expected=failed["rev"],
          changes={"edits": [patch("guide.txt", "Visitors\n", "Visitors\nHours\n")]})
        done = f("run", ticket=second)
        self.assertEqual(done["state"], "completed")
        self.assertEqual(f("status", ticket=first)["release"], done["release"])
        receipt, = f("check.show", candidate=done["candidate"])
        self.assertTrue(receipt["review"]["companions"][first][0]["matched"])

    def test_bad_scenario_and_required_policy_bindings(self):
        f = self.f
        f("project.create", id="garden", policy=dict(product=True, review=dict(
            require_bindings=True, bindings={"design": ["browser"]})))
        t = f("ticket.submit", **self.draft, scope=["app/**"], authorized=True, acceptance=["design"],
              exclusions=["no payment"], scenario=["browser"])
        problems = f("ticket.refine", ticket=t["id"])["unresolved"]
        self.assertIn(dict(field="scenario", reason="unknown_scenario"), problems)
        self.assertIn(dict(field="exclusions", index=0, reason="policy_binding_required"), problems)
        self.assertEqual(f.fail("claim", ticket=t["id"]), "ineligible")

    def test_scoped_case_links_do_not_let_a_broad_pass_claim_behavior(self):
        f = self.f
        def rule(name, cases):
            return dict(id=name, cases=cases, cwd="site", argv=["python3", "-ISc", "print('private sentinel')"])
        policy = dict(checks=[rule("build", ["compiles"]), rule("behavior", ["boundary", "ordinary"])],
                      review=dict(require_bindings=True, bindings={"works": ["build"]}))
        self.adopt(**policy)
        t = f("ticket.submit", **self.draft, acceptance=["works"], scope=[self.path])
        req = dict(ticket=t["id"])
        basic = f("ticket.refine", **req)
        self.assertEqual(basic["criteria"][0]["coverage"], "check")
        self.assertIsNone(basic["evidence"])
        self.assertNotIn("private sentinel", json.dumps(basic))
        self.assertEqual(basic["available_cases"]["behavior"], ["boundary", "ordinary"])

        def proposal(rule, cases):
            return dict(verification={"works": dict(check=rule, cases=cases)})

        for name, cases in [("", ["ordinary"]), ("behavior", []), ("build", ["compiles"]*2),
                            ("build", "compiles"), ("build", [False])]:
            self.assertEqual(f.fail("ticket.refine", **req, changes=proposal(name, cases)), "invalid_verification")
        for name, case, code in [("build", "boundary", "case_unavailable"),
                                 ("behavior", "bound", "case_unavailable"),
                                 ("absent", "ordinary", "check_unavailable")]:
            view = f("ticket.refine", **req, changes=proposal(name, [case]))
            self.assertEqual(view["unresolved"], [dict(index=0, reason=code)])
        valid = proposal("behavior", ["boundary"])
        view = f("ticket.refine", **req, changes=valid)
        self.assertFalse(view["grants_execution"])
        self.assertEqual(view["unresolved"], [])
        self.assertEqual(view["criteria"][0]["coverage"], "case")
        self.assertEqual(view["criteria"][0]["checks"], ["build", "behavior"])
        self.assertEqual(view["criteria"][0]["link"], valid["verification"]["works"])
        self.assertEqual(f("ticket.refine", **req), basic)
        self.assertEqual(f("list", kind="reservation"), [])

    def test_case_policy_rotation_and_broken_inventory(self):
        f = self.f
        rule = dict(id="view", cases=["boundary", "boundary"], argv=["python3", "-m", "unittest"])
        p = self.adopt(checks=[rule])
        t = f("ticket.submit", **self.draft, acceptance=["works"], scope=[self.path], authorized=True,
              verification={"works": dict(check="view", cases=["boundary"])})
        req = dict(ticket=t["id"])
        self.assertEqual(f("ticket.refine", **req)["unresolved"][0]["reason"], "case_unavailable")
        p = f("project.policy", project="garden", expected=p["rev"],
              policy={"checks": [dict(rule, cases=["boundary"])]})
        self.assertTrue(f("explain", **req)["eligible"])
        f("project.policy", project="garden", expected=p["rev"],
          policy={"checks": [dict(rule, cases=["other"])]})
        self.assertIn("unverified_acceptance", f("explain", **req)["reasons"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
