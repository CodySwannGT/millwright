"""Reproduce signals from writers on either side of a controller upgrade."""

import json
import sqlite3
import sys
import unittest
from types import SimpleNamespace

from helper import ROOT

sys.path.insert(0, str(ROOT / "engine"))
try:
    import ticket_investigation as investigation
finally:
    sys.path.pop(0)


class TrackerHistory(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((ROOT / "engine/schema.sql").read_text())
        self.c = SimpleNamespace(db=self.db)
        self.ticket = dict(id="work", project="east", external="github/42", title="Check shop hours",
                           state="ready", value="Check shop hours", scope=[], acceptance=[])
        self.regular, self.special = "Show normal hours", "Show holiday hours"

    def receive(self, key, **fields):
        # The previous writer stored the link only in the original signal.
        signal = dict(id=key, project="east", ticket="work", disposition="linked", route="monitor",
                      service="shop", metric="normal", environment="live", body="private description")
        signal.update(fields)
        self.db.execute("INSERT INTO records VALUES('signal',?,?)", (key, json.dumps(signal)))

    def report(self, *mappings):
        checks = [dict(id="hours", argv=["python3", "probe.py"])]
        bindings = {self.regular: ["hours"], self.special: ["hours"]}
        rules = [dict(match=dict(route="monitor", service="shop", **fields), outcome=claim)
                 for claim, fields in mappings]
        policy = dict(review=dict(signals=rules, bindings=bindings), checks=checks)
        investigation.validate(policy)
        project = dict(id="east", rev=1, policy=policy, mirrors={})
        self.db.execute("PRAGMA query_only=ON")
        try:
            result = investigation.current(self.c, project, self.ticket)
        finally:
            self.db.execute("PRAGMA query_only=OFF")
        self.assertTrue(result["ready"])
        self.assertLessEqual(len(result["signals"]), 8)
        self.assertNotIn("private description", json.dumps(result))
        return result

    def test_upgrade_and_downgrade_cannot_hide_a_contrary_link(self):
        normal = self.regular, dict(metric="normal")
        special = self.special, dict(metric="holiday", environment="live")
        self.receive("first", metric="holiday")
        for i in range(64):
            self.receive(str(i))
        before = self.report(normal, special)
        self.assertEqual(before["linked"], dict(visible=8, more=True, mapping="conflict"))
        self.assertFalse(before["proposal"])
        self.assertIn("first", {s["id"] for s in before["signals"]})
        investigation.index_links(self.c)
        self.assertEqual(self.report(normal, special)["linked"], before["linked"])
        new = self.special, dict(environment="winter")
        self.assertEqual(self.report(normal, new)["proposal"]["acceptance"], [self.regular])
        self.receive("rollback", environment="winter")
        for i in range(100):
            self.receive("later-" + str(i), metric="holiday-" + str(i))
        updated = self.report(normal, new)
        self.assertFalse(updated["proposal"])
        self.assertEqual(updated["signals"][0]["id"], "later-99")
        self.assertIn("rollback", {s["id"] for s in updated["signals"]})
        self.assertEqual(updated["linked"]["mapping"], "conflict")

    def test_scope_and_disposition_are_checked_even_on_an_older_match(self):
        prior = self.special, dict(environment="winter")
        for i, change in enumerate((dict(ticket="other"), dict(project="other"), dict(disposition="episode"),
                                    dict(route="other"), dict(service="other"))):
            self.receive("other-" + str(i), environment="winter", **change)
        investigation.index_links(self.c)
        for i in range(9):
            self.receive(str(i))
        self.assertEqual(self.report(prior)["linked"]["mapping"], "unmapped")
        current = self.report((self.regular, {}), prior)
        self.assertEqual(current["proposal"]["acceptance"], [self.regular])
        self.assertEqual(current["linked"], dict(visible=8, more=True, mapping="unique"))
        self.assertTrue(all(s["id"].isdigit() for s in current["signals"]))

    def test_one_receipt_can_disprove_agreement_with_the_last_rule(self):
        self.receive("first", metric="special")
        for i in range(10):
            self.receive(str(i), metric="unknown")
        investigation.index_links(self.c)
        missing = [(self.regular, dict(metric="unreported-" + str(i))) for i in range(62)]
        report = self.report(*missing, (self.regular, dict(metric="special")),
                             (self.special, dict(metric="special", environment="live")))
        self.assertEqual(report["linked"]["mapping"], "conflict")
        ids = [s["id"] for s in report["signals"]]
        self.assertIn("first", ids)
        self.assertEqual(len(set(ids)), 8)
        self.assertFalse(report["proposal"])
