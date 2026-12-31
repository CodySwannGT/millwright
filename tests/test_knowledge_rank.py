"""Exercise ranking through the public interface on a disposable project."""
from contextlib import closing
import json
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
            path = src / name.replace("__", "/").replace("_md", ".md").replace("_py", ".py").replace("_rst", ".rst")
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
        self.assertEqual(self.search(c, "plain-command")["documents"][0]["text"], "curl example.invalid/plain-command")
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

    def test_no_password_is_stored_and_the_answer_says_where_to_read(self):
        word, key = "pass" + "word", "gh" + "p_" + "a" * 36
        holding = [f"The {word} for the admin account is swordfish.", f"Use swordfish as the {word}.", f"{word.title()} (staging): swordfish",
                   f"| Admin {word} | swordfish |", f"| Place | {word.title()} |\n|---|---|\n| Harbour | swordfish |",
                   f"Place | {word.title()}\n--- | ---\nHarbour | swordfish", f"## Admin {word}\n\nswordfish",
                   f"## Admin {word}\n\n### Harbour\n\nadmin / swordfish", f"Admin {word}\n---\n\nswordfish", f"## {word.title()} swordfish\n\nNo more.",
                   f"**Admin {word}**\n\nswordfish", f"The {word}:\n\n- swordfish\n- swordfish2", f"- {word}s\n  - Harbour, swordfish\n",
                   f"- We keep one {word} for each office.\n  - Harbour, swordfish\n",
                   f"```sh\nexport {word.upper()}=1\nlogin swordfish\n```", "p" + "wd: swordfish", "\u5bc6\u7801: swordfish",
                   f"<table>\n<tr><th>{word}</th></tr>\n\n<tr><td>swordfish</td></tr>\n</table>",
                   f"Set `{key}swordfish` first.", "Open https://" + "me:" + "swordfish7@example.invalid now."]
        c = self.project(**{f"docs__{n}_md": text + "\n" for n, text in enumerate(holding)},
                         docs__lists_rst=f"User   {word.title()}\n=====  ========\nroot   swordfish\n=====  ========\n",
                         docs__millwright__a_md=f"## Admin {word}\n\nswordfish 1\n",
                         app__deploy_py="db = 'postgres://" + "app:" + "swordfish7@db.example.invalid/1'\n")
        idx = c.need("index", "p")
        self.assertNotIn("swordfish", c.read(idx["blob"]).decode())
        self.assertGreater(idx["withheld"], len(holding))
        rows = [row for row in json.loads(c.read(idx["blob"])) if row["kind"] == "prose"]
        self.assertEqual({row["path"] for row in rows if row.get("withheld")}, {row["path"] for row in rows})
        self.assertEqual(len({row["path"] for row in rows}), len(holding) + 2)

    def test_a_rule_about_passwords_is_named_and_its_neighbours_are_shown(self):
        word = "pass" + "word"
        c = self.project(docs__rules_md=f"# Rules\n\nNever log a {word}.\n\nThe secretary books the design tokens review.\n\n"
                                        f"- Ask for a new {word} at the desk.\n- Lock the door at nine.\n\n| Rule | Why |\n|---|---|\n| Badge | Safety |\n")
        found = self.search(c, f"log {word}s or a {word}")["documents"]
        self.assertEqual([(row["path"], row["line"], row["heading"], row["text"]) for row in found],
                         [("docs/rules.md", 3, "Rules", word), ("docs/rules.md", 7, "Rules", word)])
        self.assertIn("Read it in the file", found[0]["withheld"])
        for query, line in (("secretary", 5), ("lock the door", 8), ("badge", 12)):
            self.assertEqual(self.search(c, query)["documents"][0]["line"], line)

    def test_only_the_sentence_that_names_a_password_is_kept_back(self):
        word = "pass" + "word"
        c = self.project(docs__desk_md=f"Visits start at eleven. The desk has a {word}. It is swordfish. Walk-ins wait at the side door.\n\n"
                                       f"Use the {word}: swordfish. Ask twice.\n\nVisits start at eleven. The {word} of Prof. Smith is swordfish in every office we have.\n")
        found = self.search(c, "walk-ins at the side door")["documents"][0]
        self.assertEqual(found["text"], f"Visits start at eleven. [{word} \u2026] Walk-ins wait at the side door.")
        self.assertIn("Read it in the file", found["withheld"])
        self.assertNotIn("swordfish", c.read(c.need("index", "p")["blob"]).decode())

    def test_a_page_about_a_credential_gateway_is_not_a_page_of_credentials(self):
        c = self.project(docs__gateway_md="# Connect a credential gateway\n\nStart the gateway before the first worker asks for a job.\n\nswordfish\n")
        found = self.search(c, "start the gateway")["documents"]
        self.assertEqual([(row["line"], row["heading"], "withheld" in row) for row in found],
                         [(3, "Connect a credential gateway", False), (5, "Connect a credential gateway", True)])
        self.assertNotIn("swordfish", c.read(c.need("index", "p")["blob"]).decode())

    def test_a_long_paragraph_is_split_and_loses_nothing(self):
        text = " ".join(f"Sentence number {n} speaks of room {n}." for n in range(120))
        cut = lambda body: [row["text"] for row in self.prose.rows(dict(path="a.md"), body)[0]]
        pieces = cut(text)
        self.assertGreater(len(pieces), 3)
        self.assertLessEqual(max(map(len, pieces)), self.prose.LONGEST)
        self.assertEqual(" ".join(pieces), text)
        self.assertTrue(all(piece.endswith(".") for piece in pieces))
        self.assertEqual("".join(cut("x" * 2500)), "x" * 2500)
        code = "\n".join(f"  run part {n}" for n in range(200))
        self.assertEqual("\n".join(cut(f"~~~\n{code}\n~~~")).split(), code.split())
        self.assertIn("Rare word", " ".join(cut("# " + "Long heading. " * 30 + "Rare word")))

    def test_every_format_keeps_its_text_under_its_headings(self):
        def told(path, body):
            return [(" > ".join(p.above), p.text, p.form) for p in self.prose.read(body, path) if p.form != "title"]
        self.assertEqual(told("a.rst", "=====\nGuide\n=====\n\nFirst.\n\nFees\n~~~~\n\nSecond.\n\nLate\n....\n\nThird.\n\nRooms\n~~~~~\n\nFourth.\n"),
                         [("Guide", "First.", "text"), ("Guide > Fees", "Second.", "text"), ("Guide > Fees > Late", "Third.", "text"),
                          ("Guide > Rooms", "Fourth.", "text")])
        self.assertEqual(told("a.adoc", "= Guide\n\nFirst.\n\nFees\n----\n\nSecond.\n\n[source,sh]\n----\nnpm test\n----\n\n== Rooms\n\n|===\n|Harbour |Two\n|===\n"),
                         [("Guide", "First.", "text"), ("Guide > Fees", "Second.", "text"), ("Guide > Fees", "[source,sh]", "text"),
                          ("Guide > Fees", "npm test", "code"), ("Guide > Rooms", "|Harbour |Two", "row")])
        self.assertEqual(told("a.md", "---\nname: guide\n---\n\nGuide\n=====\n\nFirst.\n\n```npm start``` runs it.\n\n## Rules for C#\n\nSecond.\n\n## Fees ##\n"
                                      "- One\n  more\n- Two\n---\n````sh\n# install\n```\nnpm test\n````\nLast.\r\n"),
                         [("", "name: guide", "text"), ("Guide", "First.", "text"), ("Guide", "```npm start``` runs it.", "text"),
                          ("Guide > Rules for C#", "Second.", "text"), ("Guide > Fees", "- One more", "item"), ("Guide > Fees", "- Two", "item"),
                          ("Guide > Fees", "# install\n```\nnpm test", "code"), ("Guide > Fees", "Last.", "text")])
        self.assertEqual(told("a.md", "```\nnever closed"), [("", "never closed", "code")])

    def test_one_odd_file_costs_neither_much_time_nor_much_room(self):
        started = time.process_time()
        for body in ("-" * 400000 + "x", "# a" + "=" * 400000 + "b", "`" * 400000 + "x", "|" * 400000, "a " * 200000, "-----BEGIN " * 40000,
                     "x\n" * 200000, "://" * 130000, "pass" * 100000):
            for path in ("a.md", "a.rst", "a.adoc"):
                self.prose.rows(dict(path=path), body)
        self.assertLess(time.process_time() - started, 60)
        found = self.prose.rows(dict(path="a.md"), "# " + "long " * 4000 + "\n\n" + "- a\n" * 2000)[0]
        self.assertLess(sum(len(row["heading"]) for row in found), 2100 * self.prose.TRAIL)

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
        for failure in (self.core.Error("git_failed"), MemoryError()):
            from_before()
            with patch.object(knowledge, "index", side_effect=failure) as tried:
                for _ in range(3):
                    c.call("tick", {})
            self.assertEqual((tried.call_count, self.search(c, "medicaid")["documents"]), (1, []))
