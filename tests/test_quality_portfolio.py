"""Exercise owner opt-in and the audit view on actual committed Python files."""

import json
import unittest

import test_quality


RULE = "py.mutable-default"


class Portfolio(unittest.TestCase):
    def setUp(self):
        self.fixture = test_quality.Quality()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.f = self.fixture.f

    def portfolio(self):
        return self.f("guidance.audit", project="q")["quality"]

    def view(self, rule=RULE):
        return next(x for x in self.portfolio()["rules"] if x["rule"] == rule)

    def history(self):
        first = self.f("quality.scan", project="q")
        hold = self.f("quality.scan", project="q", pins={"app": self.fixture.old}, phase="holdout")
        return first, hold

    def grade(self, scan, expected=1, **labels):
        return self.f("quality.review", project="q", rule=RULE, scan=scan["id"], expected=expected,
                      reference="private fixture inspection", **labels)

    def test_read_only_without_default_authority(self):
        f = self.f
        self.fixture.adopt(protected=["py.sql-value"])
        before = f("audit.verify")
        report = self.portfolio()
        entries = {row["rule"]: row for row in report["rules"]}
        self.assertEqual(len(entries), 6)
        self.assertEqual(report["summary"]["protected"], 2)
        self.assertEqual(entries["py.syntax"]["reason"], "protected_rule")
        self.assertTrue(entries["py.sql-value"]["protected"])
        self.assertEqual(entries["py.dynamic-shell"]["observation"], "never_fired")
        self.assertEqual(entries["py.dynamic-shell"]["verdict"], "inconclusive")
        self.assertIsNone(entries["py.dynamic-shell"]["holdout_loss_upper"])
        self.assertEqual(entries[RULE]["observation"], "ungraded")
        self.assertEqual(entries[RULE]["ungraded"], 1)
        self.assertFalse(entries[RULE]["auto_retire"])
        self.assertEqual(before, f("audit.verify"))
        for scan in self.history():
            self.assertNotIn("retired", self.grade(scan, defects=[]))
        before = f("audit.verify")
        current = self.view()
        self.assertEqual(current["verdict"], "retire")
        self.assertEqual(current["proof"], f("quality.evaluate", project="q", rule=RULE)["proof"])
        self.assertEqual(current["state"], "active")
        self.assertEqual(current["false_positives"], 2)
        self.assertNotIn("private fixture inspection", json.dumps(current))
        self.assertEqual(before, f("audit.verify"))
        self.assertFalse(f("list", kind="quality_change"))

    def test_approved_rule_and_live_loss(self):
        f = self.f
        self.fixture.adopt(auto_retire=[RULE])
        first, hold = self.history()
        self.assertNotIn("retired", self.grade(first, defects=[]))
        self.assertEqual(self.view()["state"], "active")
        approval = self.grade(hold, defects=[])["retired"]
        self.assertTrue(approval["automatic"])
        decision = self.view()
        self.assertEqual(decision["state"], "shadow")
        self.assertEqual(decision["decision_proof"], approval["decision"]["proof"])
        self.assertEqual(decision["monitor"], "continue")
        self.assertEqual(f("quality.scan", project="q")["counts"], {"shadow": 1})

        self.fixture.commit("def add(x, items=[]): items.append(x); return items\n")
        f("project.refresh", project="q", expected=approval["project_revision"])
        live = f("quality.scan", project="q")
        pending = self.view()
        self.assertEqual(pending["monitor_reason"], "pending_labels")
        self.assertEqual(pending["ungraded"], 1)
        restore = self.grade(live, defects=["shared-state"])["restored"]
        self.assertEqual(restore["state"], "active")
        self.assertEqual(restore["reason"], "unique_detection")
        self.assertEqual(f("quality.scan", project="q")["counts"], {"blocking": 1})
        self.assertEqual(self.view()["verdict"], "keep")

    def test_manual_restore_and_policy_revocation(self):
        f = self.f
        self.fixture.adopt(auto_retire=[RULE])
        first, hold = self.history()
        self.grade(first, defects=[])
        change = self.grade(hold, defects=[])["retired"]
        restored = f("quality.restore", project="q", rule=RULE, expected=change["project_revision"])
        self.assertNotIn("retired", self.grade(hold, expected=2, defects=[], review_seconds=3))
        active = self.view()
        self.assertEqual(active["verdict"], "retire")
        self.assertTrue(active["paused"])
        self.assertEqual(active["state"], "active")
        p = f("project.policy", project="q", expected=restored["project_revision"],
              policy=dict(static_only=True, quality=dict(packs=["python"])))
        self.assertFalse(self.view()["auto_retire"])
        self.assertEqual(f.fail("quality.review", project="q", rule=RULE, scan=hold["id"], expected=3,
                                defects=[], reference="prior labels"), "stale_scan")
        self.assertEqual(f.fail("quality.retire", project="q", rule=RULE, expected=p["rev"],
                                proof=active["proof"]), "insufficient_evidence")
        self.assertEqual(self.view()["observation"], "ungraded")
        self.assertEqual(len(f("list", kind="quality_change")), 2)

    def test_policy_change_restores_shadow_and_requires_new_evidence(self):
        f = self.f
        self.fixture.adopt(auto_retire=[RULE])
        first, hold = self.history()
        self.grade(hold, defects=[])
        approval = self.grade(first, defects=[])["retired"]
        f("project.policy", project="q", expected=approval["project_revision"],
          policy=dict(static_only=True, quality=dict(packs=["python"], protected=[RULE])))
        restored = self.view()
        self.assertTrue(restored["protected"])
        self.assertEqual(restored["state"], "active")
        self.assertEqual(restored["reason"], "protected_rule")
        self.assertEqual(restored["cases"], 1)
        self.assertFalse(restored["auto_retire"])
        self.assertEqual(f("quality.scan", project="q")["counts"], {"blocking": 1})

    def test_holdout_threshold_and_retracted_grade(self):
        f = self.f
        self.fixture.adopt(auto_retire=[RULE], trials={"min_holdout": 2})
        first, hold = self.history()
        self.grade(first, defects=[])
        self.assertNotIn("retired", self.grade(hold, defects=[]))
        self.assertEqual(self.view()["reason"], "insufficient_holdout")
        repeat = f("quality.scan", project="q", pins=hold["pins"], phase="holdout")
        self.assertEqual(repeat["cases"][RULE]["rev"], 2)
        self.assertNotIn("retired", self.grade(repeat, expected=2, defects=None))
        self.assertEqual(self.view()["observation"], "ungraded")
        self.assertFalse(f("list", kind="quality_change"))

    def test_stale_review_and_missing_report(self):
        f = self.f
        self.fixture.adopt(auto_retire=[RULE])
        first, hold = self.history()
        self.grade(first, defects=[])
        args = dict(project="q", rule=RULE, scan=hold["id"], defects=[], reference="independent review")
        self.assertEqual(f.fail("quality.review", **args, expected=2), "stale_revision")
        (f.home / "artifacts" / hold["report"]).unlink()
        self.assertEqual(f.fail("quality.review", **args, expected=1), "missing_artifact")
        self.assertEqual(self.view()["state"], "active")
        self.assertFalse(f("list", kind="quality_change"))

    def test_empty_and_invalid_authority(self):
        f = self.f
        f("project.create", id="q")
        self.assertEqual(self.portfolio()["rules"], [])
        for options, reason in [
            (dict(auto_retire=True), "invalid_quality_policy"),
            (dict(auto_retire=[RULE, RULE]), "invalid_quality_policy"),
            (dict(auto_retire=["*"]), "unknown_rule"),
            (dict(auto_retire=["ui.raw-color"]), "unknown_rule"),
            (dict(auto_retire=["py.syntax"]), "protected_rule"),
            (dict(auto_retire=[RULE], protected=[RULE]), "protected_rule"),
        ]:
            with self.subTest(options=options):
                policy = dict(quality=dict(packs=["python"], **options))
                self.assertEqual(f.fail("project.policy", project="q", expected=1, policy=policy), reason)
        self.assertEqual(f("record", kind="project", id="q")["rev"], 1)
