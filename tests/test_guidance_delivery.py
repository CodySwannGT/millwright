"""Exercise selection, launch, historical readback and exact receipt identity."""

import json
import time
import sys
import unittest

from helper import Factory, ROOT
import test_quality_mcp
from test_runtime import IMAGE

sys.path.insert(0, str(ROOT / "engine"))
import core
import guidance_delivery


class GuidanceDelivery(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.p = self.f("project.create", id="garden")
        self.f("project.create", id="other")

    def add(self, t, key, text, **kw):
        self.f("learning.add", ticket=t["id"], id=key, instruction=text, case=kw.pop("case", key),
               profile=t["profile"], due=int(time.time()) + 600, **kw)

    def test_policy_and_shadow_replay(self):
        f = self.f
        for value in [True, {"bytes": True}, {"bytes": 1}, {"bytes": 65537}, {"mode": "auto"}, {"max": 1}]:
            self.assertEqual(f.fail("project.policy", project="garden", expected=self.p["rev"],
                                    policy=dict(guidance=value)), "invalid_guidance")
        t = f("ticket.submit", project="garden", title="Handle leap day", scope=["app/**"],
              authorized=True, acceptance=["Calendar"], edits=["copy.patch"], profile="offline",
              verification={"Calendar": {"path": "app/index.html", "contains": "<h1>Home comfort appointment</h1>"}})
        self.add(t, "big", "x" * 4096)
        self.add(t, "large", "y" * 4096)
        self.add(t, "rare", "Handle leap day")
        result = f("run", ticket=t["id"], until="commit")
        args = dict(attempt=result["attempt"], offset=0)
        page = f("guidance.selection", project="garden", **args)
        plan = page["selection"]
        self.assertEqual((plan["mode"], plan["matched"], plan["proposed"]), ("shadow", 3, 2))
        self.assertTrue(all(item["included"] for item in page["lessons"]))
        self.assertEqual([item["id"] for item in page["lessons"] if item["proposed"]], ["rare", "big"])
        self.assertIsNone(page["next"])
        self.assertNotIn("xxx", json.dumps(page))
        self.add(t, "late", "Handle leap day")
        self.assertEqual(f("guidance.selection", project="garden", **args), page)
        self.assertEqual(f.fail("guidance.selection", project="other", **args), "project_scope")
        self.assertEqual(f.fail("guidance.selection", project="garden", attempt=result["attempt"],
                                offset=-1), "invalid_offset")
        self.assertEqual(f("guidance.audit", project="garden")["observed"]["selection"]["shadow_would_omit"], 1)
        replies = test_quality_mcp.QualityTools().exchange(f, [
            ("tools/call", dict(name="guidance_selection", arguments=args)),
            ("tools/call", dict(name="guidance_selection", arguments=dict(args, project="other")))])
        self.assertEqual(replies[3]["result"]["structuredContent"], page)
        self.assertTrue(replies[4]["result"]["isError"])

    def test_external_exact_bytes_and_receipts(self):
        f = self.f
        text = 'Leap day "\u2603"\n'
        limit = len(json.dumps([text]))
        program = f'''import json,sys,pathlib,hashlib
data=json.load(sys.stdin)
assert data["guidance"] == [{text!r}], data["guidance"]
assert "Never grant yourself permissions" in data["agent_mandate"]
assert data["intent"][0]["answer"] == {{"hours":24}}
assert data["work"]["scope"] == ["app/result.txt"]
pathlib.Path("app/result.txt").write_text("checked")
used=[hashlib.sha256(s.encode()).hexdigest() for s in data["guidance"]+["ignored"]]
print(json.dumps(dict(outcome="edited",guidance_used=used)))'''
        f("profile.put", id="calendar", provider="external", authorized=True, image=IMAGE,
          expires=int(time.time()) + 900, argv=["python3", "-ISc", program])
        f("project.policy", project="garden", expected=self.p["rev"],
          policy=dict(guidance=dict(mode="bounded", bytes=limit)))
        fields = dict(title="Leap day", acceptance=["Calendar"], scope=["app/result.txt"],
                      authorized=True, area="dates", profile="calendar",
                      verification={"Calendar": {"path": "app/result.txt", "equals": "checked"}})
        t = f("ticket.submit", project="garden", **fields)
        q = f("decision.ask", project="garden", tickets=[t["id"]], rule="cutoff",
              scope="office", audience=["owner"], fields=["hours"], question="How many hours?",
              options=[12, 24], recommendation="12", evidence=["terms"])
        f("decision.answer", question=q["id"], expected=q["rev"], answer={"hours": 24})
        self.add(f("ticket.submit", project="other", **fields), "foreign", text)
        self.add(t, "a", text, area="different")
        self.add(t, "first", "ignored")
        self.add(t, "same", text)
        self.add(t, "long", "Leap day calendar " * 100)
        self.add(t, "target", text, area="dates")
        result = f("run", ticket=t["id"], until="commit")
        page = f("guidance.selection", project="garden", attempt=result["attempt"])
        plan = page["selection"]
        self.assertTrue(page["launched"])
        self.assertEqual((plan["mode"], plan["matched"], plan["proposed_bytes"]), ("bounded", 4, limit))
        self.assertEqual([i["id"] for i in page["lessons"] if i["included"]], ["target"])
        receipt, = f("list", kind="guidance_receipt")
        self.assertTrue(receipt["proposed"] and receipt["acknowledged"])
        self.assertEqual((receipt["lesson"], receipt["lesson_revision"]), ("target", 1))
        for row in f("list", kind="lesson"):
            self.assertEqual(row["deliveries"], int(row["id"] == "target"))
        seen = f("guidance.audit", project="garden")["observed"]["selection"]
        self.assertEqual(seen["bounded_saved_bytes"], plan["eligible_bytes"] - limit)
        self.assertEqual(seen["bounded_omitted"], 3)

    def test_snapshot_and_retries(self):
        f = self.f
        t = f("ticket.submit", project="garden", title="Retry", profile="offline", authorized=True,
              scope=["app/**"], acceptance=["Same result"], edits=["copy.patch"],
              verification={"Same result": {"path": "app/index.html", "contains": "Home comfort appointment"}})
        c = core.Context(f.home, "retry")
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        for i in range(102):
            c.call("learning.add", dict(ticket=t["id"], id="tip%03d" % i, case="retry", instruction="same",
                                        profile="offline", due=1))
        c.put("lesson", "tip000", dict(c.need("lesson", "tip000"), active=False))
        c.unlock()
        attempt = f("run", ticket=t["id"], until="commit")["attempt"]
        page = f("guidance.selection", project="garden", attempt=attempt)
        self.assertEqual((page["next"], len(page["lessons"])), (100, 100))
        last = f("guidance.selection", project="garden", attempt=attempt, offset=page["next"])
        self.assertEqual([r["id"] for r in last["lessons"]], ["tip101"])
        self.assertIsNone(last["next"])

        c.lock()
        ticket = c.need("ticket", t["id"])
        sent, selected, summary = guidance_delivery.select(c, ticket, ticket)
        self.assertEqual(len(sent), 101)
        self.assertLess(len(core.canonical(summary)), 300)
        self.assertEqual(guidance_delivery.plan(ticket, sent, "bounded", 2)[3]["proposed_bytes"], 2)
        c.unlock()
        self.add(t, "duplicate", "same")
        c.lock()
        c.put("lesson", "tip001", dict(c.need("lesson", "tip001"), active=False))
        for _ in range(2):
            guidance_delivery.confirm(c, ticket, sent, selected, [None, {}, []])
        self.assertEqual(len(c.all("guidance_receipt")), 101)
        self.assertFalse(c.need("lesson", "tip001")["active"])
        self.assertEqual(c.need("lesson", "tip001")["deliveries"], 1)
        self.assertEqual(c.need("lesson", "duplicate")["deliveries"], 0)
        self.assertEqual(guidance_delivery.inspect(c, dict(project="garden", attempt=attempt)), page)
