"""Exercise ranking through the public interface on a disposable project."""
from contextlib import closing
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import Factory, ROOT

FEES = """# Fees

Medicaid patients are never charged
a no-show fee.

## Cancelling

- A visit cancelled in time is free.
- Somebody who cancels late pays half,
  unless the office was closed.

| Office | Rule |
| --- | --- |
| Harbour | Walk-ins wait at the side door |

```sh
curl example.invalid/plain-command
```
"""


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


class Sentences(unittest.TestCase):
    """Rules in plain words, wherever the project keeps them."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        import core
        import prose
        self.core, self.prose = core, prose
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def project(self, **files):
        src = self.root / "src"
        for name, text in files.items():
            path = src / name.replace("__", "/").replace("_md", ".md").replace("_py", ".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        for args in (["init", "-qb", "main"], ["add", "."], ["commit", "-qm", "Start"]):
            subprocess.run(["git", "-C", str(src), "-c", "user.name=x", "-c", "user.email=x@example.invalid",
                            "-c", "core.hooksPath=/dev/null", *args], check=True, capture_output=True)
        c = self.enterContext(closing(self.core.Context(self.root / "home", self.core.uid(), True)))
        c.call("project.adopt", dict(id="p", repos=dict(src=str(src)), policy={}))
        return c

    def search(self, c, query, **more):
        return c.call("ontology.search", dict(project="p", query=query, **more))

    def test_a_plain_sentence_is_found_wherever_it_stands(self):
        c = self.project(AGENTS_md="# House rules\n\nNever send a reminder without consent.\n", docs__fees_md=FEES,
                         app__booking__NOTES_md="Guardians sign for a minor.\n",
                         app__booking__fee_py="def fee(patient):\n    return 0\n")
        for query, path, line, heading, text in (
                ("May we remind people who gave no consent?", "AGENTS.md", 3, "House rules", "Never send a reminder without consent."),
                ("no-show fee for Medicaid", "docs/fees.md", 3, "Fees", "Medicaid patients are never charged a no-show fee."),
                ("who signs for a minor", "app/booking/NOTES.md", 1, "", "Guardians sign for a minor."),
                ("cancels late", "docs/fees.md", 9, "Fees > Cancelling", "- Somebody who cancels late pays half, unless the office was closed."),
                ("harbour side door", "docs/fees.md", 14, "Fees > Cancelling", "| Harbour | Walk-ins wait at the side door |")):
            row = self.search(c, query)["documents"][0]
            self.assertEqual((row["path"], row["line"], row["heading"], row["text"], row["kind"]), (path, line, heading, text, "prose"))
            self.assertEqual(row["revision"], self.search(c, query)["revisions"]["src"])
        self.assertEqual(self.search(c, "plain-command")["documents"], [])
        self.assertEqual([(row["path"], row["text"]) for row in self.search(c, "house")["sources"]], [("AGENTS.md", "# House rules")])
        self.assertEqual(self.search(c, "charged")["sources"], [])
        self.assertEqual(self.search(c, "consent", limit=0)["documents"], [])
        self.assertEqual(self.search(c, "quarterly")["documents"], [])

    def test_code_and_documents_do_not_push_each_other_out(self):
        c = self.project(docs__fees_md=FEES, app__fee_py="".join(f"class Fee{n}: medicaid = {n}\n" for n in range(40)))
        found = self.search(c, "medicaid fee", limit=3)
        self.assertEqual({row["path"] for row in found["sources"]}, {"app/fee.py"})
        self.assertEqual((found["documents"][0]["path"], found["documents"][0]["line"]), ("docs/fees.md", 3))
        ticket = c.call("ticket.submit", dict(project="p", title="Charge the no-show fee for Medicaid", scope=["app/**"],
                                              acceptance=["Charged"], authorized=False))
        self.assertEqual(c.call("context", dict(ticket=ticket["id"]))["knowledge"]["documents"][0]["line"], 3)
        self.assertIn(("docs/fees.md", 3), {(r["path"], r["line"]) for r in c.call("ticket.refine", dict(ticket=ticket["id"]))["references"]})

    def test_a_rare_word_counts_more_than_common_ones(self):
        common = "".join(f"\nThe office and the team look at the list of the day, part {name}.\n" for name in ("one", "two", "three", "four"))
        c = self.project(docs__day_md=common + "\nInterpreters are booked by phone.\n")
        self.assertEqual(self.search(c, "The team and the interpreters of the office", limit=1)["documents"][0]["text"], "Interpreters are booked by phone.")

    def test_another_name_finds_the_page_that_explains_it_and_the_rules_that_use_it(self):
        c = self.project(docs__glossary_md="# Words\n\n**Guardian**, also called surety: the person who signs for a minor.\n",
                         docs__forms_md="# Forms\n\nEvery guardian signs before the first visit.\n",
                         docs__rooms_md="# Rooms\n\nThe large room has a surety bond on the wall.\n")
        found = lambda: [row["path"] for row in self.search(c, "surety")["documents"]]
        self.assertEqual(set(found()), {"docs/glossary.md", "docs/rooms.md"})
        c.call("ontology.put", dict(project="p", id="guardian", scope="office", aliases=["surety"],
                                    meaning="The person who signs for a minor", source="docs/glossary.md"))
        self.assertEqual(found()[0], "docs/glossary.md")
        self.assertEqual(found()[-1], "docs/forms.md")  # Its own words come first.

    def test_a_rule_about_passwords_stays_and_a_password_does_not(self):
        word, key = "pass" + "word", "gh" + "p_" + "a" * 36
        for text in (f"Never log a {word}.", "Tokens expire after a day.", f"A {word} is a person's own.", "Keep credentials out of tickets.",
                     "Sign it with Ed25519 and the private key."):
            self.assertEqual(self.prose.holds_value(text), " is " in text, text)  # In doubt it stays out.
        for text in (f"The {word} is swordfish", f"{word}: swordfish", f"The admin {word}, hunter2, is shared.", f"Use {key} for now.",
                     "Send Bear" + "er 12ab34cd", f"The {word} for https://me:swordfish@example.invalid"):
            self.assertTrue(self.prose.holds_value(text), text)
        self.assertTrue(self.prose.holds_value("hunter2", f"Admin {word}"))
        self.assertFalse(self.prose.holds_value("Ask the office for room12b before you start.", f"Admin {word}"))
        c = self.project(docs__access_md=f"Never log a {word}.\n\nThe {word} is swordfish.\n\n## Admin {word}\n\nhunter2\n")
        self.assertEqual([row["text"] for row in self.search(c, word)["documents"]], [f"Never log a {word}."])
        kept = c.read(c.need("index", "p")["blob"]).decode()
        self.assertNotIn("swordfish", kept)
        self.assertNotIn("hunter2", kept)
        self.assertEqual(c.need("index", "p")["withheld"], 2)

    def test_a_long_paragraph_is_split_and_loses_nothing(self):
        text = " ".join(f"Sentence number {n} speaks of room {n}." for n in range(120))
        pieces = [piece for _, _, piece in self.prose.paragraphs(text)]
        self.assertGreater(len(pieces), 3)
        self.assertLessEqual(max(map(len, pieces)), self.prose.LONGEST)
        self.assertEqual(" ".join(pieces), text)
        self.assertTrue(all(piece.endswith(".") for piece in pieces))
        self.assertEqual("".join(piece for _, _, piece in self.prose.paragraphs("x" * 2500)), "x" * 2500)

    def test_an_index_from_before_still_answers(self):
        c = self.project(docs__fees_md=FEES)
        old = [dict(repo="src", revision=c.need("index", "p")["sources"]["src"], path="docs/fees.md", line=1, text="# Fees", kind="observed")]
        c.put("index", "p", dict(c.need("index", "p"), rows=1, blob=c.blob(self.core.canonical(old).encode())))
        found = self.search(c, "fees")
        self.assertEqual((found["documents"], found["sources"]), ([], old))

    def test_an_index_from_before_is_built_again_by_itself(self):
        import knowledge

        def from_before():
            row = {k: v for k, v in c.need("index", "p").items() if k not in ("withheld", "id", "rev", "updated")}
            c.put("index", "p", dict(row, rows=0, blob=c.blob(b"[]")))
            c.commit()

        c = self.project(docs__fees_md=FEES)
        from_before()
        system = c.need("system", "instance")
        c.put("system", "instance", dict(system, paused=True))
        c.call("tick", {})
        self.assertEqual(self.search(c, "medicaid")["documents"], [])
        c.put("system", "instance", dict(c.need("system", "instance"), paused=False))
        c.call("tick", {})
        self.assertEqual(self.search(c, "medicaid")["documents"][0]["line"], 3)
        built = c.need("index", "p")["rev"]
        c.call("tick", {})
        self.assertEqual(c.need("index", "p")["rev"], built)
        from_before()
        with patch.object(knowledge, "index", side_effect=self.core.Error("git_failed")) as tried:
            for _ in range(3):
                c.call("tick", {})
        self.assertEqual((tried.call_count, self.search(c, "medicaid")["documents"]), (1, []))
