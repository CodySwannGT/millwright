"""Autonomous maintenance, exercised only through public RPCs and local workers."""

import tempfile
import unittest
from pathlib import Path

from test_control import repo
import test_economy


# One pinned worker for production tickets and both arms. It explicitly
# acknowledges the legacy instruction, but not the one for discounts.
WORKER = """if isinstance(work, dict):
    import hashlib
    from pathlib import Path
    used = [hashlib.sha256(g.encode()).hexdigest() for g in spec['guidance'] if 'legacy' in g]
    Path('app/summary.txt').write_text(work['title'] + '\\n')
    print(json.dumps(dict(outcome='edited', guidance_used=used)))
else:
    assert set(spec) == {'work', 'guidance', 'parameters'}
    assert not spec['parameters']
    mode = 'discount' if work[0] < -100 else 'legacy'
    include = work[0] >= 0 or any(mode in g for g in spec['guidance'])
    print(json.dumps(sum(work if include else work[:-1])))"""


def cases(first):
    return [dict(input=[first + i, 5, 3], expected=first + i + 8) for i in range(4)]


class Maintenance(unittest.TestCase):
    def test_backlogged_guidance(self):
        trials = test_economy.ProtectedTrials()
        trials.setUp()
        self.addCleanup(trials.doCleanups)
        f = trials.f
        trials.profile("local", WORKER)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        source = Path(tmp.name) / "source"
        repo(source, {"base.txt": "baseline\n"})
        f("project.adopt", id="busy", repos={"app": str(source)}, policy={"static_only": True})
        f("commission")

        def enqueue(i, kind="feature", dependencies=()):
            return f("ticket.submit", project="busy", title=f"Summary {i}", kind=kind,
                     area="totals" if kind == "feature" else "recovery", priority=20-i,
                     dependencies=list(dependencies), profile="local", scope=["app/**"],
                     acceptance=["save title"], authorized=True,
                     verification={"save title": {"path": "app/summary.txt", "equals": f"Summary {i}\n"}})["id"]

        backlog = [enqueue(i) for i in range(5)]
        incident = enqueue(10, "incident")
        prerequisite = enqueue(-1, "repair")
        dependent = enqueue(11, "incident", [prerequisite])
        for name, text in (
            ("legacy", "Include the last term on legacy requests."),
            ("discount", "Include the last term on discount requests."),
            ("unknown", "Use numbered sections."),
        ):
            f("learning.add", id=name, ticket=backlog[0], area="totals", profile="local",
              instruction=text, case=text, due=1)
        grant = dict(id="trim", lesson="legacy", kind="guidance", baseline="local", candidate="local",
                     metric="context", until=trials.expiry, runs=1, cases=cases(0), due=1,
                     recurring=True, review_after=1, followups=[cases(-4)])
        self.assertEqual(f.fail("learning.register", **dict(grant, candidate="offline")), "guidance_profile")
        self.assertEqual(f.fail("learning.register", **grant, pairs=[]), "protected_evaluation")
        trim = f("learning.register", **grant)
        f("learning.register", id="retain", lesson="discount", kind="guidance", baseline="local",
          candidate="local", metric="context", until=trials.expiry, runs=1, cases=cases(-110), due=2)
        self.assertEqual(f.fail("learning.run", id="trim", pairs=[]), "protected_evaluation")

        def reviews():
            return [t for t in f("list", kind="ticket") if t.get("role") == "maintenance"]

        def no_review():
            self.assertFalse(reviews())
            self.assertFalse(f("list", kind="evaluation"))
            self.assertEqual(f("record", kind="suite", id="trim"), trim)

        def dispatch(ticket):
            result = f("tick")
            self.assertEqual(result.get("id"), ticket, result)
            self.assertEqual(result["state"], "completed", result)
            self.assertTrue(result["release"])
            self.assertTrue(f("explain", ticket=backlog[-1])["eligible"])

        f("configure", autonomous=False)
        self.assertEqual(f("tick")["state"], "idle")
        no_review()
        f("configure", autonomous=True)
        f("pause")
        self.assertEqual(f("tick")["state"], "idle")
        no_review()
        f("resume")
        dispatch(incident)
        no_review()
        self.assertFalse(f("explain", ticket=dependent)["eligible"])
        dispatch(prerequisite)
        self.assertTrue(f("explain", ticket=dependent)["eligible"])
        no_review()
        dispatch(dependent)
        no_review()

        def inspect(count, name, decision, verdict, active):
            rows = f("list", kind="evaluation")
            self.assertEqual(len(rows), count, rows)
            lesson = f("record", kind="lesson", id=name)
            self.assertIn("last_review", lesson, rows)
            row, = [r for r in rows if r["id"] == lesson["last_review"]]
            self.assertEqual(row["profiles"], trim["profiles"])
            self.assertTrue(row["evidence"])
            self.assertEqual(row["cash"], 0)
            self.assertTrue(row["result"]["protected"])
            self.assertEqual(row["result"]["verdict"], verdict)
            self.assertEqual((lesson["decision"], lesson["active"]), (decision, active))
            return lesson, row

        dispatch(backlog[0])
        retired, first = inspect(1, "legacy", "retire", "accepted", False)
        self.assertEqual((retired["uses"], retired["deliveries"]), (1, 1))
        self.assertEqual((first["suite"], first["pairs"]), ("trim", 8))
        self.assertEqual(first["result"]["accepted"], [8, 8])
        receipts = {x["lesson"]: x["acknowledged"] for x in f("list", kind="guidance_receipt")
                    if x["ticket"] == backlog[0]}
        self.assertTrue(receipts["legacy"])
        self.assertFalse(receipts["discount"])

        review, = reviews()
        self.assertFalse(review["authorized"])
        self.assertEqual(f("record", kind="lesson", id="unknown")["review"], review["id"])
        self.assertIn("authorization", f("explain", ticket=review["id"])["reasons"])
        self.assertEqual(f.fail("claim", ticket=review["id"]), "ineligible")

        dispatch(backlog[1])
        retained, second = inspect(2, "discount", "retain", "regression", True)
        self.assertEqual((retained["uses"], retained["deliveries"]), (0, 2))
        self.assertEqual((second["suite"], second["pairs"]), ("retain", 8))
        self.assertEqual(second["result"]["accepted"], [8, 0])

        dispatch(backlog[2])
        restored, third = inspect(3, "legacy", "restore", "regression", True)
        self.assertEqual((restored["uses"], restored["deliveries"]), (1, 1))
        self.assertEqual(restored["contrary"]["evaluation"], third["id"])
        self.assertEqual((third["suite"], third["pairs"]), ("trim", 16))
        self.assertEqual(third["result"]["accepted"], [16, 8])
        self.assertNotEqual(first["casebook"], third["casebook"])
        self.assertEqual(f("record", kind="suite", id="trim")["cycle"], 1)
        self.assertEqual(reviews(), [review])
        self.assertTrue(f("record", kind="lesson", id="unknown")["active"])

        # The new profile is allowed to work but may not inherit an old evaluation grant.
        previous = f("record", kind="profile", id="local")
        f("profile.put", id="local", provider="external", model="python-revised", authorized=True,
          expires=trials.expiry, image=previous["image"], argv=previous["argv"], expected=previous["rev"])
        dispatch(backlog[3])
        self.assertEqual(len(f("list", kind="evaluation")), 3)
        updated = f("record", kind="lesson", id="legacy")
        self.assertEqual((updated["decision"], updated["active"]), ("profile_changed", True))
        self.assertIn(updated["review"], [t["id"] for t in reviews() if not t["authorized"]])
        self.assertEqual(sum(t["id"] == review["id"] for t in reviews()), 1)
