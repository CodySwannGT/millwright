"""Exercise ranking through the public interface on a disposable project."""
import time
import unittest

from helper import Factory


class KnowledgeRank(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        self.f("project.create", id="book")

    def term(self, key, meaning, aliases=(), scope="office", project="book", expected=0):
        return self.f("ontology.put", project=project, id=key, meaning=meaning, aliases=list(aliases),
                      scope=scope, source="glossary", expected=expected)

    def search(self, query, **kw):
        return self.f("ontology.search", project="book", query=query, **kw)

    def test_rank_before_limit_and_pin_independently(self):
        f = self.f
        title = "Refund cancellation cutoff"
        t = f("ticket.submit", project="book", title=title, scope=["app/**"],
              authorized=False, acceptance=["Show policy"])
        q = f("decision.ask", project="book", tickets=[t["id"]], rule="cancellation",
              scope="office", audience=["owner"], fields=["hours"], question="How many hours?",
              options=[12, 24], recommendation="12", evidence=["terms"])
        d = f("decision.answer", question=q["id"], expected=q["rev"], answer={"hours": 24})
        before = f("context", ticket=t["id"])
        for n in range(101):
            self.term("form%03d" % n, "Refund accounting form " + str(n))
        self.term("cutoff", title)
        after = f("context", ticket=t["id"])
        facts = after["knowledge"]["facts"]
        self.assertEqual(len(facts), 6)
        self.assertEqual([r["record"]["id"] for r in facts[:2]], ["cutoff", "cancellation"])
        self.assertEqual(before["intent"], after["intent"])
        self.assertEqual(after["pins"], {"cancellation": d["rev"]})
        self.assertEqual(len(self.search(title, limit=200)["facts"]), 100)
        self.assertEqual(self.search(title, limit=1)["facts"], facts[:1])
        later = f("decision.revise", rule="cancellation", expected=d["rev"],
                  effective=int(time.time()) + 86400, answer={"hours": 72})
        self.assertEqual(self.search("cancellation", limit=1)["facts"][0]["record"], d)
        f("claim.record", project="book", scope="home", rule="cancellation", source="catalog",
          value={"hours": 72}, confidence=0.8)
        claim = self.search("cancellation", scope="home")["facts"][0]["record"]
        self.assertEqual(claim["standing"], "unresolved")
        self.assertIsNone(claim["governing_revision"])
        f("decision.revise", rule="cancellation", expected=later["rev"], withdraw=True)
        self.assertNotIn("decision", [r["type"] for r in self.search(title)["facts"]])
        self.assertEqual(f("context", ticket=t["id"])["intent"], [])

    def test_alias_order_scope_and_source_rank(self):
        self.f("project.create", id="other")
        self.term("early", "appointment")
        self.term("hidden", "appointment", scope="home")
        self.term("foreign", "SURETY", ["checkout"], project="other")
        self.term("private", "surety", ["booking"], scope="home")
        self.term("bond", "surety", ["appointment"])
        self.term("late", "appointment")

        def scoped():
            result = self.search("surety", scope="office")
            return [item["record"]["id"] for item in result["facts"]], result["sources"]

        ids, sources = scoped()
        self.assertEqual(ids, ["bond", "early", "late"])
        self.assertTrue(any(s["text"] == "appointment" for s in sources))
        self.assertTrue(all("appointment" in s["text"].lower() for s in sources))
        self.term("early", "appointment", expected=1)
        self.assertEqual(scoped(), (ids, sources))
        self.assertNotIn("hidden", [r["record"]["id"] for r in self.search("surety")["facts"]])
        self.assertEqual(self.search("appointment", limit=1)["sources"][0]["text"], "appointment")
        self.assertEqual(self.search("appoint")["sources"], [])
        booking = self.search("booking", limit=2)["sources"]
        self.assertTrue(any(row["path"] != "booking.py" and "booking" in row["text"] for row in booking))
        self.assertEqual(self.search("project rev updated")["facts"], [])

    def test_phrase_beats_scattered_matches(self):
        self.term("a", "door green label")
        self.term("b", "door", ["green"])
        self.term("z", "green door")
        self.assertEqual(self.search("GREEN door", limit=1)["facts"][0]["record"]["id"], "z")
        self.assertEqual(self.search("green", limit=0)["facts"], [])
        self.assertEqual(self.f.fail("ontology.search", project="book", query="green", limit=-1),
                         "invalid_limit")
