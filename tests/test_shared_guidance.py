"""The owner can enroll a platform supplement without changing the mandate."""

import hashlib
import json
import time
import unittest

from helper import Factory
from test_runtime import IMAGE


class SharedGuidance(unittest.TestCase):
    # Both comparisons launch 16 containers with a five-second limit per call.
    requires_exclusive_executor = True

    def setUp(self):
        f = self.f = Factory()
        self.addCleanup(f.close)
        f("project.create", id="factory")
        self.task = f("ticket.submit", project="factory", title="Inventory the four waitlist operations",
                      scope=["app/**"], acceptance=["Accurate count"], authorized=True,
                      verification={"Accurate count": {"path": "app/result.txt", "equals": "4\n"}})
        self.source = dict(id="sources", shared="source-links", profile="offline",
                           ticket=self.task["id"], case="named sources", due=1)

    def test_mandate_protected(self):
        f = self.f
        ctx = f("context", ticket=self.task["id"])
        before = f("guidance.audit", project="factory")
        self.assertEqual(before["mandate_bytes"], len(ctx["agent_mandate"].encode()))
        for key in ("mandate", "ownership", "AGENTS.md", "permissions"):
            self.assertEqual(f.fail("learning.add", **dict(self.source, shared=key)), "invalid_lesson")
        self.assertEqual(f.fail("learning.add", **self.source, instruction="different"), "invalid_lesson")
        source = f("learning.add", **self.source)
        expected = before["maintenance"]["shared"]["source-links"]
        self.assertEqual(expected, hashlib.sha256(source["instruction"].encode()).hexdigest())
        self.assertNotIn(source["instruction"], ctx["agent_mandate"])
        f("learning.scan")
        report = f("guidance.audit", project="factory")
        item, = report["maintenance"]["lessons"]
        self.assertEqual(item["instruction_sha256"], expected)
        self.assertFalse(item["registered"])
        self.assertIn("authorization", f("explain", ticket=item["pending"])["reasons"])
        self.assertNotIn(source["instruction"], json.dumps(report))
        self.assertEqual(ctx["agent_mandate"], f("context", ticket=self.task["id"])["agent_mandate"])
        self.assertEqual(before["mandate_sha256"], report["mandate_sha256"])

    def test_same_profile_replacement(self):
        f = self.f
        until = int(time.time()) + 600
        program = """import json,sys,pathlib,hashlib
data=json.load(sys.stdin)
if isinstance(data["work"],dict):
    assert 'Never grant yourself permissions' in data['agent_mandate']
    pathlib.Path('app/result.txt').write_text('inventory')
    used=[hashlib.sha256(s.encode()).hexdigest() for s in data['guidance']]
    print(json.dumps(dict(outcome="edited",guidance_used=used)))
else:
    print(json.dumps(len(data['work'])))"""
        profile = dict(id="inventory", provider="external", authorized=True, image=IMAGE, expires=until,
                       argv=["python3", "-ISc", program])
        f("profile.put", **profile, model="first")
        task = f("ticket.submit", project="factory", title="Inventory", profile="inventory",
                 scope=["app/result.txt"], authorized=True, acceptance=["Inventory report"],
                 verification={"Inventory report": {"path": "app/result.txt", "equals": "inventory"}})
        f("learning.add", **dict(self.source, profile="inventory", ticket=task["id"]))
        result = f("run", ticket=task["id"], until="commit")
        f("ticket.cancel", ticket=task["id"], expected=result["rev"], reason="receipt retained")
        grant = dict(id="omit", lesson="sources", kind="guidance", baseline="inventory", candidate="inventory",
                     until=until, recurring=True, runs=1, metric="context",
                     cases=[dict(input=list(range(n)), expected=n) for n in (1,2,3,4)])
        f("learning.scan")
        review = f("record", kind="lesson", id="sources")["review"]
        f("learning.register", **grant)
        self.assertEqual(f("learning.scan")["evaluation"]["result"]["verdict"], "accepted")
        lesson = f("record", kind="lesson", id="sources")
        self.assertEqual(f("status", ticket=review)["state"], "cancelled")
        self.assertFalse(lesson["active"])
        f("profile.put", **profile, expected=1, model="second")
        self.assertIsNone(f("learning.scan")["evaluation"])
        report = f("guidance.audit", project="factory")["maintenance"]
        self.assertEqual(report["recurring"], 0)
        item, = report["lessons"]
        self.assertTrue(item["active"])
        self.assertTrue(item["pending"])
        self.assertEqual(item["decision"], "profile_changed")
        self.assertFalse(item["registered"])
        f("learning.register", **dict(grant, id="second"))
        self.assertEqual(f("learning.scan")["evaluation"]["result"]["verdict"], "unobserved")
        self.assertTrue(f("record", kind="lesson", id="sources")["active"])
