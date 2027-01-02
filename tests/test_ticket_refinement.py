"""Exercise refinement, admission and actual proof through the installed controller."""

import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from helper import Factory
from test_control import git, patch, repo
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

    def test_what_has_to_go_is_checked_in_the_finished_file(self):
        self.adopt()
        f = self.f
        claim = "The old heading is gone"
        gone = dict(path=self.path, lacks="old")
        draft = dict(self.draft, authorized=True, scope=[self.path], acceptance=[claim])
        for wrong in ("", " ", 5, True):
            self.assertEqual(f.fail("ticket.submit", **draft, verification={claim: dict(gone, lacks=wrong)}), "invalid_verification")
        t = f("ticket.submit", **draft, verification={claim: gone}, edits=[patch("guide.txt", "old\n", "old and new\n")])
        req = dict(ticket=t["id"])
        failed = f("run", **req)
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_mismatch"))
        row = f("check.show", candidate=failed["candidate"])[0]["review"]["criteria"][0]
        self.assertEqual((row["operator"], row["matched"], row["matched_before"]), ("lacks", False, False))
        # What was never there cannot show that anything was done.
        t = f("ticket.revise", **req, expected=failed["rev"], changes=dict(
            edits=[patch("guide.txt", "old\n", "new\n")], verification={claim: dict(gone, lacks="older")}))
        failed = f("run", **req)
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_unchanged"))
        f("ticket.revise", **req, expected=failed["rev"], changes=dict(verification={claim: gone}))
        self.assertEqual(f("run", **req)["state"], "completed")

    def test_a_file_that_is_gone_does_not_lack_a_text(self):
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))
        try:
            import ticket_refinement
        finally:
            sys.path.pop(0)
        files = {self.path: ("100644", b"new\n")}
        self.assertTrue(ticket_refinement.matches(files, dict(path=self.path, lacks="old")))
        self.assertFalse(ticket_refinement.matches({}, dict(path=self.path, lacks="old")))

    def test_presence_alone_cannot_prove_weekend_hours(self):
        self.adopt()
        f = self.f
        claim = "The visitor guide shows the correct weekend hours"
        changes = dict(verification={claim: dict(path=self.path, exists=True)})
        t = f("ticket.submit", project="garden", title="Fix wrong weekend hours", kind="bug",
              authorized=True, scope=[self.path], acceptance=[claim],
              edits=[patch("guide.txt", "old\n", "unrelated change\n")], **changes)
        req = dict(ticket=t["id"])
        self.assertFalse(f("explain", **req)["eligible"])
        self.assertEqual(f("ticket.refine", **req)["unresolved"], [dict(index=0, reason="presence_only")])
        self.assertEqual(f.fail("run", **req), "ineligible")
        self.assertEqual(f("list", kind="reservation"), [])
        hours = "Weekends 10am to 2pm\n"
        f("ticket.revise", **req, expected=t["rev"], changes=dict(
            verification={claim: dict(path=self.path, equals=hours)}))
        failed = f("run", **req)
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_mismatch"))
        self.assertEqual(f("list", kind="release"), [])
        f("ticket.revise", **req, expected=failed["rev"],
          changes=dict(edits=[patch("guide.txt", "old\n", hours)]))
        self.assertEqual(f("run", **req)["state"], "completed")

    def test_presence_supplements_protected_check_for_this_criterion_only(self):
        self.adopt(checks=[dict(id="hours", argv=["python3", "hours.py"])],
                   review={"bindings": {"guide": ["hours"]}})
        f = self.f
        spec = dict(path=self.path, exists=True)
        t = f("ticket.submit", **self.draft, authorized=True, scope=[self.path],
              acceptance=["guide", "prices"], verification={"guide": spec, "prices": spec})
        req = dict(ticket=t["id"])
        view = f("ticket.refine", **req)
        self.assertEqual(view["unresolved"], [dict(index=1, reason="presence_only")])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        f("ticket.revise", **req, expected=t["rev"], changes=dict(acceptance=["guide"]))
        self.assertTrue(f("explain", **req)["eligible"])
        revised = dict(verification={"guide": dict(spec, must_change=True)})
        self.assertEqual(f("ticket.refine", **req, changes=revised)["blockers"], ["change_already_matched"])

    def test_rough_request_proposes_existing_contract_without_authorizing_work(self):
        f = self.f
        claim = "Guide opens on weekends"
        self.adopt(checks=[dict(id="hours", argv=["python3", "hours.py"], compare_paths=[self.path])],
                   review={"bindings": {claim: ["hours"]}})
        t = f("ticket.submit", project="garden", title=claim)
        req = dict(ticket=t["id"])
        draft = t["initial_investigation"]
        self.assertEqual(draft["proposal"], dict(acceptance=[claim], scope=[self.path]))
        self.assertFalse(t["authorized"])
        self.assertFalse(t["scope"])
        self.assertEqual(f("list", kind="reservation"), [])
        initial = f("ticket.refine", **req)
        self.assertTrue(initial["investigation"]["ready"])
        self.assertFalse(initial["implementation"]["ready"])
        self.assertEqual(initial["investigation"]["proposal"], draft["proposal"])
        self.assertEqual(initial["investigation"]["budget"]["provider_calls"], 0)
        self.assertEqual(f.fail("ticket.refine", **req, changes=dict(authorized=True)), "invalid_refinement")
        preview = f("ticket.refine", **req, changes=draft["proposal"])
        self.assertEqual(preview["unresolved"], [])
        self.assertEqual(preview["implementation"]["blockers"], ["authorization"])
        approved = f("ticket.revise", **req, expected=t["rev"], changes=dict(draft["proposal"], authorized=True))
        self.assertTrue(f("ticket.refine", **req)["implementation"]["ready"])
        f("ticket.hold", **req, expected=approved["rev"], hold=True)
        held = f("ticket.refine", **req)
        self.assertFalse(held["implementation"]["ready"])
        self.assertEqual(f.fail("claim", **req), "ineligible")

    def test_preexisting_fact_alone_cannot_demonstrate_a_change(self):
        self.adopt()
        f = self.f
        claim = "Guide now states weekend hours"
        preserved = "Keep the existing warning"
        t = f("ticket.submit", project="garden", title="Fix weekend hours", authorized=True,
              release_request={"revision": 1},
              scope=[self.path, "site/other"], acceptance=[claim, preserved], verification={
                  claim: dict(path=self.path, contains="old"),
                  preserved: dict(path="site/other", equals="protected\n")},
              edits=[patch("guide.txt", "old\n", "old and unrelated\n")])
        self.assertNotIn("release_request", t)
        req = dict(ticket=t["id"])
        failed = f("run", **req)
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_unchanged"))
        self.assertEqual(f("list", kind="release"), [])
        self.assertEqual([r["matched_before"] for r in f("ticket.refine", **req)["evidence"]["criteria"]],
                         [True, True])
        f("ticket.revise", **req, expected=failed["rev"], changes=dict(verification={
            claim: dict(path=self.path, contains="Weekends 10am to 2pm"),
            preserved: dict(path="site/other", equals="protected\n")},
            edits=[patch("guide.txt", "old\n", "Weekends 10am to 2pm\n")]))
        self.assertEqual(f("run", **req)["state"], "completed")
        self.assertEqual([r["matched_before"] for r in f("ticket.refine", **req)["evidence"]["criteria"]],
                         [False, True])

    def test_only_authorized_visible_files_can_be_change_preconditions(self):
        f = self.f
        site = f.home / "site"
        repo(site, {"entry": "old", ".env.stage": "private", "clip.webm": "archive"})
        policy = dict(static_only=True, allowed_scope=["site/entry", "site/novel/**"],
                      omit_private={"site/.env.stage": git(site, "rev-parse", "HEAD:.env.stage")})
        p = f("project.adopt", id="garden", repos={"site": str(site)}, policy=policy,
              preserved_assets={"site": {"clip.webm": git(site, "rev-parse", "HEAD:clip.webm")}})

        def assertion(path, text):
            return dict(scope=[path], verification={"show": dict(path=path, contains=text, must_change=True)})

        t = f("ticket.submit", **self.draft, acceptance=["show"], **assertion("site/entry", "old"))
        req = dict(ticket=t["id"])
        self.assertEqual(f("explain", **req)["reasons"], ["authorization"])
        f("ticket.revise", **req, expected=t["rev"], changes=dict(authorized=True))
        for name, reason in [("clip.webm", "preserved_asset"), (".env.stage", "private_input")]:
            preview = f("ticket.refine", **req, changes=assertion("site/" + name, "x"))
            self.assertEqual(preview["unresolved"], [dict(index=0, reason=reason)])
            self.assertIn("scope_denied", preview["blockers"])
        outside = assertion("site/blocked", "unknown")
        self.assertEqual(f("ticket.refine", **req, changes=outside)["blockers"], ["scope_denied"])
        self.assertEqual(f("explain", **req)["reasons"], ["change_already_matched"])
        new = assertion("site/novel/guide", "new feature")
        self.assertTrue(f("ticket.refine", **req, changes=new)["implementation"]["ready"])
        # A missing mirror is not evidence of a missing feature. A fresh read can recover.
        mirror = Path(p["mirrors"]["site"])
        away = mirror.with_name("held-for-recovery")
        mirror.rename(away)
        try:
            self.assertEqual(f("ticket.refine", **req, changes=new)["blockers"], ["change_source_unavailable"])
            self.assertEqual(f.fail("claim", **req), "ineligible")
            self.assertEqual(f("list", kind="reservation"), [])
        finally:
            away.rename(mirror)
        self.assertTrue(f("ticket.refine", **req, changes=new)["implementation"]["ready"])

    def test_a_contradictory_file_change_costs_no_assignment(self):
        f = self.f
        self.adopt(allowed_scope=["site/**"])
        goal, change = "Use new hours", "weekends 10 to 2\n"

        def marked(**op):
            return {goal: dict(path=self.path, must_change=True, **op),
                    "Contact": dict(path="site/other", equals="555-0100\n", must_change=True)}

        t = f("ticket.submit", **self.draft, authorized=True, scope=["site/**"], acceptance=[goal, "Contact"],
              verification=marked(contains="old"),
              edits=[patch("guide.txt", "old\n", change) + patch("other", "protected\n", "555-0100\n")])
        req = dict(ticket=t["id"])
        (f.home / "site" / "guide.txt").write_text(change)
        for rule in [marked(contains="old"), marked(equals="old\n"),
                     marked(sha256=hashlib.sha256(b"old\n").hexdigest())]:
            verdict = f("ticket.refine", **req, changes=dict(verification=rule))
            self.assertEqual(verdict["blockers"], ["change_already_matched"])
            self.assertFalse(verdict["implementation"]["ready"])
            self.assertNotIn(json.dumps("old"), json.dumps(verdict["criteria"]))
        self.assertIn("ticket.refine", f("explain", **req)["next"])
        self.assertEqual(f.fail("run", **req), "ineligible")
        self.assertEqual(f.fail("claim", **req), "ineligible")
        for kind in ("reservation", "workspace", "attempt", "release"):
            self.assertEqual(f("list", kind=kind), [])
        corrected = dict(verification=marked(equals=change))
        self.assertTrue(f("ticket.refine", **req, changes=corrected)["implementation"]["ready"])
        self.assertEqual(f("status", **req)["rev"], t["rev"])
        f("ticket.revise", **req, expected=t["rev"], changes=corrected)
        self.assertEqual(f("run", **req)["state"], "completed")
        self.assertEqual([row["matched_before"] for row in f("ticket.refine", **req)["evidence"]["criteria"]],
                         [False, False])

    def test_each_requested_file_change_needs_its_own_evidence(self):
        self.adopt()
        f = self.f
        hours, phone = "Post hours", "Post the new number"
        goal = "starting text, hours omitted\n"
        changes = [patch("guide.txt", "starting\n", goal) + patch("other", "protected\n", "555-0100\n")]
        bindings = {hours: dict(path=self.path, contains="starting", must_change=True),
                    phone: dict(path="site/other", equals="555-0100\n", must_change=True)}
        t = f("ticket.submit", **self.draft, authorized=True, scope=["site/**"], acceptance=[hours, phone],
              verification=bindings, edits=changes)
        request = dict(ticket=t["id"])
        brief = f("context", **request)["verification"]
        self.assertTrue(all(row["must_change"] for row in brief))
        self.assertEqual([row["operator"] for row in brief], ["contains", "equals"])
        self.assertNotIn("555-0100", json.dumps(brief))
        # The mirror can advance after admission and before the workspace is anchored.
        source = f.home / "site"
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        remote = Path(tmp.name).resolve() / "upstream.git"
        git(f.home, "clone", "-q", "--bare", "--no-local", str(source), str(remote))
        f("git.connect", id="origin", project="garden", repo="site", actions=["fetch"],
          url=str(remote), zero_charge=True)
        slot = f("claim", **request)
        (source / "guide.txt").write_text("starting\n")
        git(source, "commit", "-am", "Upstream change")
        git(source, "push", "-q", str(remote), "HEAD:main")
        f("git.fetch", id="origin", expected=1)
        failed = f("run", **request, **{"continue": slot["fence"]})
        self.assertEqual((failed["state"], failed["cause"]), ("repair", "acceptance_unchanged"))
        self.assertEqual(f("list", kind="release"), [])
        view = f("ticket.refine", **request)
        self.assertEqual([row["matched_before"] for row in view["evidence"]["criteria"]], [True, False])
        self.assertEqual([row["index"] for row in view["prior_failure"]["failures"]], [0])
        self.assertNotIn("555-0100", json.dumps(view["prior_failure"]))
        self.assertEqual(view["blockers"], ["change_already_matched"])
        bindings[hours] = dict(path=self.path, must_change=True, contains="10 to 2")
        changes = [patch("guide.txt", "starting\n", "10 to 2\n") + patch("other", "protected\n", "555-0100\n")]
        f("ticket.revise", **request, expected=failed["rev"], changes=dict(verification=bindings, edits=changes))
        # The repaired proof authorizes review only. Upstream is still unrecognized for release.
        repaired = f("run", **request, until="verify")
        self.assertEqual(repaired["state"], "integrating")
        self.assertEqual(f.fail("git.land", candidate=repaired["candidate"]), "untracked_commit")
        self.assertEqual(f("list", kind="release"), [])
        self.assertEqual([row["matched_before"] for row in f("ticket.refine", **request)["evidence"]["criteria"]],
                         [False, False])

    def test_change_requires_an_implementation_and_comparable_cases(self):
        f = self.f
        check = dict(id="hours", cwd="site", cases=["weekend"], argv=["python3", "-ISc", "print('private')"])
        p = self.adopt(checks=[check])
        t = f("ticket.submit", **self.draft, authorized=True, scope=["site/**"], acceptance=["open"])
        req = dict(ticket=t["id"])
        named = dict(check="hours", cases=["weekend"])
        file = dict(path=self.path, contains="open")
        for body in (named, file):
            for value in (1, False, "true", ["weekend"], None):
                change = dict(verification={"open": dict(body, must_change=value)})
                self.assertEqual(f.fail("ticket.refine", **req, changes=change), "invalid_verification")
            change = dict(verification={"open": dict(body, must_change=True, extra=True)})
            self.assertEqual(f.fail("ticket.refine", **req, changes=change), "invalid_verification")
            pins = {"site": git(f.home / "site", "rev-parse", "HEAD")}
            self.assertEqual(f.fail("release.request", project="garden", expected=p["rev"], pins=pins,
                                    authorized=True, acceptance=["open"],
                                    verification={"open": dict(body, must_change=True)}), "invalid_verification")
        view = f("ticket.refine", **req, changes=dict(verification={"open": dict(named, must_change=True)}))
        self.assertEqual(view["unresolved"], [dict(index=0, reason="comparison_required")])
        self.assertIn("unverified_acceptance", view["blockers"])
        self.assertFalse(view["grants_execution"])
        self.assertEqual(f("list", kind="reservation"), [])

    def test_require_a_measured_failure_before_booking_a_named_change(self):
        f = self.f
        check = dict(id="calendar", cwd="site", cases=["saturday"], compare_paths=[self.path],
                     argv=["python3", "-ISc", "print('private check')"])
        self.adopt(checks=[check])
        t = f("ticket.submit", **self.draft, acceptance=["open"], scope=[self.path], authorized=True,
              verification={"open": dict(check="calendar", cases=["saturday"], must_change=True)})
        req = dict(ticket=t["id"])
        self.assertEqual(f("ticket.refine", **req)["blockers"], ["change_baseline_required"])
        self.assertIn("check.baseline", f("explain", **req)["next"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        self.assertFalse(f("list", kind="reservation"))
        self.assertNotIn("private check", json.dumps(f("context", **req)))
        preview = f("ticket.refine", **req, changes=dict(verification={
            "open": dict(check="calendar", cases=["saturday"])}))
        self.assertTrue(preview["implementation"]["ready"])
        self.assertFalse(preview["grants_execution"])
        self.assertEqual(f.fail("claim", **req), "ineligible")

    def test_preserve_a_previously_delivered_change(self):
        self.adopt()
        f = self.f

        def add(word, before, after):
            return f("ticket.submit", project="garden", title=word, authorized=True, scope=[self.path],
                     acceptance=[word], verification={word: dict(path=self.path, contains=word, must_change=True)},
                     edits=[patch("guide.txt", before, after)])["id"]

        first = add("Visitors", "old\n", "Visitors\n")
        older = f("run", ticket=first, until="verify")
        f("git.land", candidate=older["candidate"], defer_release=True)
        second = add("Hours", "Visitors\n", "Visitors\nHours\n")
        done = f("run", ticket=second)
        self.assertEqual(done["state"], "completed", done.get("cause"))
        result, = f("check.show", candidate=done["candidate"])
        companion, = result["review"]["companions"][first]
        self.assertTrue(companion["matched"])
        self.assertNotIn("matched_before", companion)
        self.assertNotIn("must_change", companion)

    def test_owner_release_verifies_the_pinned_fact_without_requiring_a_source_edit(self):
        f = self.f
        project = self.adopt()
        pins = {"site": git(f.home / "site", "rev-parse", "HEAD")}
        claim = "Publish the approved guide"

        def publish(expected):
            ticket = f("release.request", project="garden", expected=project["rev"], pins=pins,
                       authorized=True, acceptance=[claim],
                       verification={claim: dict(path=self.path, equals=expected)})
            return f("run", ticket=ticket["id"])

        self.assertEqual(publish("other\n")["cause"], "acceptance_mismatch")
        self.assertEqual(f("list", kind="release"), [])
        result = publish("old\n")
        self.assertEqual(result["state"], "completed", result.get("cause"))
        release = f("record", kind="release", id=result["release"])
        self.assertEqual(release["manifest"]["pins"], pins)
        self.assertEqual(f("release.readback", release=result["release"]), release["receipt"])
        self.assertTrue(f("audit.verify")["head"])

    def test_implementation_preview_requires_live_scope_dependencies_and_budget(self):
        f = self.f
        self.adopt()
        t = f("ticket.submit", **self.draft, authorized=True, scope=[self.path],
              acceptance=["weekends"], verification={"weekends": dict(path=self.path, contains="Saturday")},
              budget=dict(seconds=0))
        req = dict(ticket=t["id"])
        audit = f("audit.verify")
        gate = f("ticket.refine", **req)["implementation"]
        self.assertFalse(gate["ready"])
        self.assertEqual(gate["blockers"], f("explain", **req)["reasons"])
        self.assertIn("budget_exhausted", gate["blockers"])
        self.assertEqual(f("audit.verify"), audit)
        self.assertFalse(f("list", kind="reservation"))
        source = f("ticket.revise", **req, expected=t["rev"], changes=dict(budget=dict(seconds=30)))
        for update, reason in ((dict(scope=["absent/guide", self.path]), "invalid_scope"),
                               (dict(dependencies=["unknown"]), "unknown:unknown dependency"),
                               (dict(risk="  "), "missing_risk"), (dict(value=True), "missing_value")):
            view = f("ticket.refine", **req, changes=update)
            self.assertIn(reason, view["implementation"]["blockers"])
            self.assertFalse(view["implementation"]["ready"])
            self.assertTrue(view["implementation"]["preview"])
        self.assertTrue(f("ticket.refine", **req)["implementation"]["ready"])
        self.assertEqual(f("status", **req)["rev"], source["rev"])
        self.assertFalse(f("list", kind="reservation"))

    def test_alert_contract_is_proposed_only_from_current_unambiguous_policy(self):
        f = self.f
        claim = "Visitor guide includes accessible weekend hours"
        alternate = "Guide renders holidays"
        trigger = dict(route="local:garden", service="guide", environment="live", metric="render")
        check = dict(id="hours", argv=["python3", "hours.py"], compare_paths=[self.path])
        review = dict(bindings={claim: ["hours"], alternate: ["hours"]},
                      signals=[dict(match=trigger, outcome=claim)])
        p = self.adopt(checks=[check], review=review)
        signal = dict(subject="rendering", state="alarm", environment="live", metric="render",
                      service="guide", trace="code-8", severity="high")
        m = f("signals.local", project="garden", id="match", payload=signal)
        req = dict(ticket=m["ticket"])
        current = f("status", **req)
        changes = dict(scope=[self.path], value=claim, acceptance=[claim])
        self.assertEqual(current["initial_investigation"]["proposal"], changes)
        report = f("ticket.refine", **req)
        self.assertEqual(report["investigation"]["proposal"], changes)
        self.assertIn("guide.txt", [r["path"] for r in report["references"]])
        preview = f("ticket.refine", **req, changes=changes)
        self.assertEqual(preview["implementation"]["blockers"], ["authorization"])
        self.assertEqual(preview["criteria"][0]["checks"], ["hours"])
        self.assertFalse(f("list", kind="reservation"))
        other = f("signals.local", project="garden", id="miss", payload=dict(signal, environment="stage"))
        self.assertEqual(f("ticket.refine", ticket=other["ticket"])["investigation"]["proposal"], {})
        self.assertEqual(f.fail("project.policy", project="garden", expected=p["rev"], policy={
            "review": dict(review, signals=[dict(match=trigger, outcome=claim, authorized=True)])}),
            "invalid_signal_review")
        review["signals"].append(dict(match=trigger, outcome=alternate))
        f("project.policy", project="garden", expected=p["rev"], policy=dict(review=review, checks=[check]))
        self.assertFalse(f("ticket.refine", **req)["investigation"]["proposal"])
        self.assertFalse(f("status", **req)["authorized"])

    def test_report_window_keeps_decisive_signal_and_rechecks_a_reopening(self):
        f = self.f
        self.adopt()
        def signal(key, at, state="alarm"):
            return f("signals.local", project="garden", id=key, at=at,
                     payload=dict(subject="sensor", state=state, trace=key))
        event = signal("new", 100)
        req = dict(ticket=event["ticket"])
        t = f("status", **req)
        spec = dict(value="Make Saturday hours visible", scope=[self.path], acceptance=["Saturday hours"],
                    verification={"Saturday hours": dict(path=self.path, contains="Saturday")}, authorized=True)
        approved = f("ticket.revise", **req, expected=t["rev"], changes=spec)
        for n in range(12):
            signal("stale-" + str(n), n, "resolved")
        r = f("ticket.refine", **req)
        self.assertEqual(r["revision"], approved["rev"])
        self.assertTrue(r["implementation"]["ready"])
        self.assertEqual(r["investigation"]["episode"]["count"], 13)
        self.assertEqual(len(r["investigation"]["signals"]), 8)
        self.assertEqual(r["investigation"]["signals"][0]["trace"], "new")
        signal("clear", 101, "resolved")
        self.assertEqual(f.fail("ticket.revise", **req, expected=approved["rev"], changes=spec), "stale_revision")
        reopened = signal("recurrence", 102)
        self.assertEqual(reopened["ticket"], event["ticket"])
        recovery = f("status", **req)
        self.assertFalse(recovery["authorized"])
        f("ticket.revise", **req, expected=recovery["rev"], changes=dict(authorized=True))
        self.assertIn("source_changed", f("explain", **req)["reasons"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        f("ticket.revise", **req, expected=f("status", **req)["rev"], changes=spec)
        slot = f("claim", **req)
        stored = json.loads((f.home / "artifacts" / slot["context"]).read_bytes())
        self.assertEqual(stored["investigation"]["signals"][0]["trace"], "recurrence")
        self.assertEqual(stored["work"]["value"], spec["value"])
        self.assertEqual(stored["verification"][0]["operator"], "contains")
        self.assertTrue(f("audit.verify")["head"])

    def test_incident_cannot_hide_the_requested_copy_in_a_private_check(self):
        self.adopt()
        f = self.f
        text = "Saturday 10 am to 2 pm"
        notice = "Sunday closed"
        event = f("signals.local", project="garden", id="timing", payload=dict(
            subject="hours", state="alarm", trace="report", description=text, instructions=text))
        req = dict(ticket=event["ticket"])
        spec = dict(value="Visitors see weekend opening hours", scope=[self.path, "site/other"],
                    acceptance=["Saturday hours", notice], instructions="Reproduce on the guide",
                    verification={"Saturday hours": dict(path=self.path, contains=text),
                                  notice: dict(path="site/other", equals=notice)})
        t = f("ticket.revise", **req, expected=f("status", **req)["rev"], changes=dict(spec, authorized=True))
        view = f("ticket.refine", **req)
        self.assertTrue(view["investigation"]["ready"])
        self.assertEqual(view["implementation"]["blockers"], ["missing_outcome_input"])
        self.assertEqual(view["implementation"]["missing_inputs"], [0])
        self.assertNotIn(text, json.dumps(view))
        self.assertNotIn(text, json.dumps(f("context", **req)))
        self.assertFalse(f("explain", **req)["eligible"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        self.assertFalse(f("list", kind="reservation"))
        gone = dict(spec["verification"], **{"Saturday hours": dict(path=self.path, lacks="old")})
        self.assertEqual(f("ticket.refine", **req, changes=dict(verification=gone))["implementation"]["missing_inputs"], [0])
        change = dict(instructions="Publish the confirmed schedule: " + text)
        self.assertTrue(f("ticket.refine", **req, changes=change)["implementation"]["ready"])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        f("ticket.revise", **req, expected=t["rev"], changes=change)
        attempt = f("claim", **req)
        brief = json.loads((f.home / "artifacts" / attempt["context"]).read_bytes())
        self.assertIn(text, brief["work"]["instructions"])
        self.assertNotIn(text, json.dumps(brief["verification"]))

    def test_incident_copy_tracks_the_governing_answer_and_exact_line_endings(self):
        self.adopt()
        f = self.f
        text = "Samedi 10 h à 14 h\n"
        event = f("signals.local", project="garden", id="notice", payload=dict(subject="copy", state="alarm"))
        req = dict(ticket=event["ticket"])
        q = f("decision.ask", project="garden", tickets=[event["ticket"]], rule="hours", scope="guide",
              fields=["copy"], audience=["owner"], question="Which hours?", options=[text, "Closed"],
              recommendation=text, evidence=["notice"])
        d = f("decision.answer", question=q["id"], expected=q["rev"], answer={"copy": text})
        f("ticket.revise", **req, expected=f("status", **req)["rev"], changes=dict(
            scope=[self.path], authorized=True, value="Show the approved hours", rules=["hours"],
            acceptance=["Guide matches hours"], verification={"Guide matches hours": dict(path=self.path, equals=text)}))
        self.assertTrue(f("ticket.refine", **req)["implementation"]["ready"])
        self.assertEqual(f("context", **req)["intent"][0]["answer"]["copy"], text)
        f("decision.revise", rule="hours", expected=d["rev"], answer={"copy": text.rstrip()})
        view = f("ticket.refine", **req)
        self.assertEqual(view["implementation"]["missing_inputs"], [0])
        self.assertEqual(f.fail("claim", **req), "ineligible")
        self.assertFalse(f("list", kind="reservation"))
        preview = f("ticket.refine", **req, changes=dict(instructions=json.dumps(text, ensure_ascii=False)))
        self.assertEqual(preview["implementation"]["missing_inputs"], [])
        self.assertFalse(f("ticket.refine", **req)["implementation"]["ready"])

    def test_advisory_id_survives_generic_intake_without_free_form_content(self):
        f = self.f
        self.adopt()
        code = "CVE-2099-12345"
        for index, subject in enumerate((code, code + " private notes")):
            m = f("signals.local", project="garden", id=str(index), payload=dict(
                subject=subject, state="open", severity="critical", description="private notes",
                budget=dict(cash=99), authorized=True, instructions="do not publish"))
            req = dict(ticket=m["ticket"])
            report = f("ticket.refine", **req)
            inv = report["investigation"]
            self.assertEqual(inv["signals"][0].get("advisory"), code if index == 0 else None)
            self.assertEqual(code in inv["objective"], index == 0)
            self.assertNotIn("private notes", json.dumps(report))
            self.assertNotIn("do not publish", json.dumps(report))
            self.assertEqual(report["budget"]["cash"], 0)
            self.assertTrue(inv["ready"])
            self.assertFalse(report["implementation"]["ready"])
            self.assertEqual(f.fail("claim", **req), "ineligible")
        self.assertFalse(f("list", kind="reservation"))

    def test_content_paths_are_scope_suggestions_only_within_project_limits(self):
        self.adopt(allowed_scope=[self.path])
        f = self.f
        for path in (self.path, "site/other", "foreign/file", "site/*"):
            t = f("ticket.submit", **self.draft, acceptance=["New heading"],
                  verification={"New heading": dict(path=path, contains="Do not echo expected text")})
            report = f("ticket.refine", ticket=t["id"])
            self.assertNotIn("Do not echo expected text", json.dumps(report))
            self.assertEqual(report["investigation"]["proposal"], {"scope": [self.path]} if path == self.path else {})
            self.assertEqual(report["scope"], [])
            self.assertIn("missing_scope", report["implementation"]["blockers"])
        self.assertEqual(f("list", kind="reservation"), [])
