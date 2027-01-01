"""Exercise ranking through the public interface on a disposable project."""
from contextlib import closing
import json
from pathlib import Path
import re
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
            path = src / name.replace("__", "/").replace("_md", ".md").replace("_py", ".py").replace("_rst", ".rst").replace("_yaml", ".yaml")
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

    def test_a_question_without_an_answer_finds_nothing_or_says_which_words_are_missing(self):
        c = self.project(docs__desk_md="# Desk\n\nThe morning clerk refills the greenhouse log.\n\n## Hours\n\nThe greenhouse opens at sunrise.\n",
                         docs__boats_md="# Boats\n\nOffer a paddle only after a swim vest is fitted.\n\nA paddle is a loan, and it is due at sunset.\n",
                         app__desk_py="def is_open(for_whom):\n    return True if for_whom else None  # the desk is open\n")
        c.call("ontology.put", dict(project="p", id="clerk", scope="desk", meaning="The person who is at the desk", source="docs/desk.md"))
        for query in ("Where is the skating rink?", "How much does a monthly pass cost?", "Handball", "Do you teach glassblowing?",
                      "Wo ist die Eishalle?", "O\u00f9 est la patinoire ?"):
            found = self.search(c, query)
            self.assertEqual((found["documents"], found["sources"], found["facts"]), ([], [], []), query)
        row = self.search(c, "What are the hours for canoe rentals?")["documents"][0]
        self.assertEqual((row["text"], row["missing"]), ("The greenhouse opens at sunrise.", ["canoe", "rentals"]))
        row = self.search(c, "When is a paddle due?")["documents"][0]
        self.assertEqual((row["text"], row.get("missing")), ("A paddle is a loan, and it is due at sunset.", None))
        self.assertNotIn("missing", self.search(c, "Who refills the greenhouse logs?")["documents"][0])
        self.assertTrue(self.search(c, "is it for the")["documents"])  # A question of such words alone still means them.

    def test_a_name_in_capitals_is_no_filler(self):
        """US is a country and "us" is not. Decisions, documents and code are found by the name, and only in the same form."""
        names = dict(US="Expand US delivery", IT="Notify IT staff", CAN="Decode CAN messages", WHO="Cite WHO statistics", DE="Localize DE pricing", ON="Expand ON delivery",
                     LA="Display LA pickups", April="Schedule April reminders", EU="Expand EU delivery", HR="Notify HR staff", UART="Decode UART messages",
                     UNICEF="Cite UNICEF statistics", FR="Localize FR pricing", QC="Expand QC delivery", NYC="Display NYC pickups")
        c = self.project(docs__regions_md="# Regions\n\nUS packages travel by rail.\n\nTell us when it is late, and who can help.\n", app__price_py="def US_price(): pass\ndef tell_us(): pass\n",
                         docs__terms_md="# Freight\n\nOverland loads close at noon.\n\nSeaborne loads close at dusk.\n\nPneumatic loads close at dawn.\n")
        rule = lambda key, value: c.call("claim.record", dict(project="p", scope="desk", rule=key, source="notes", value=value, confidence=.8))
        for name in names:
            rule(f"about-{name}", f"{name} parcels need a form")
        for n, name in enumerate(("us", "it", "can", "who", "de", "on", "la", "may")):
            rule(f"small-{n}", f"Pictures {name} example")
        for n, word in enumerate(("The", "In", "Is", "At", "For", "Of", "To", "On")):
            rule(f"title-{n}", f"{word} box holds cakes")
        c.call("ontology.put", dict(project="p", id="carriage", scope="desk", meaning="What a parcel costs", aliases=["US rate"], source="notes"))
        found = lambda query: [fact["record"].get("rule", fact["record"]["id"]) for fact in self.search(c, query)["facts"]]
        for name, title in names.items():
            self.assertEqual([rule for rule in found(title) if rule != "carriage"], [f"about-{name}"], title)
        for word in ("The", "In", "Is", "At", "For", "Of", "To", "On"):
            self.assertEqual(found(f"Tales {word} Green Valleys") + found(f"Tales {word.lower()} green valleys"), [])
        self.assertEqual(found("Unrelated us carton"), [])
        self.assertEqual(found("TELL WHO CAN PRINT IT ON SITE"), [])  # Everything in capitals says nothing about a name.
        self.assertEqual(sorted(found("US")), ["about-US", "carriage"])
        self.assertIn("carriage", found("Expand US delivery"))
        seen = self.search(c, "Expand US delivery")
        self.assertEqual([(row["text"], row["missing"]) for row in seen["documents"]], [("US packages travel by rail.", ["delivery", "expand"])])
        # A glossary adds its other words for a name in capitals, and not for the small word.
        for key, meaning, aliases in (("inland", "Loads by road", ["US", "overland"]), ("ocean", "Loads for US harbours", ["seaborne"]), ("tubes", "Loads that reach us", ["pneumatic"])):
            c.call("ontology.put", dict(project="p", id=key, scope="desk", meaning=meaning, aliases=aliases, source="notes"))
        texts = " ".join(row["text"] for row in self.search(c, "Expand US delivery")["documents"])
        self.assertEqual([word in texts for word in ("Overland", "Seaborne", "Pneumatic")], [True, True, False])
        self.assertEqual([row["text"] for row in seen["sources"] if row["path"] == "app/price.py"], ["US_price"])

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

    def test_no_password_is_stored_wherever_it_stands(self):
        word, key, fence = "pass" + "word", "gh" + "p_" + "a" * 36, "`" * 3
        block = lambda text: f"{fence}sh\n{text}\n{fence}"
        head = lambda name: f"| Host | User | {name} |\n|---|---|---|\n| Harbour | root | swordfish |"
        holding = [f"The {word} for the admin account is swordfish.", f"Use swordfish as the {word}.", f"{word.title()} (staging): swordfish",
                   f"| Admin {word} | swordfish |", head(word.title()), head("Pass"), head("PW"), "## Credentials overview\n\n" + head("Value"),
                   f"Place | {word.title()}\n--- | ---\nHarbour | swordfish", f"| Host | {word.title()} |\n\n\n| Harbour | swordfish |",
                   f"## Admin {word}\n\nswordfish", f"## Admin {word}\n\n### Harbour\n\nadmin / swordfish", f"Admin {word}\n---\n\nswordfish",
                   f"## {word.title()} swordfish\n\nNo more.", f"**Admin {word}**\n\nswordfish", f"The {word}:\n\n- swordfish\n- swordfish2",
                   f"- We keep one {word} for each office.\n  - Harbour, swordfish\n", f"{word}s:\n\nadmin: swordfish\n\nguest: swordfish3",
                   f"Log in as admin with swordfish. This {word} is the same on every machine.", f"Here is the staging {word}.\n\nswordfish",
                   f"The staging {word} changes every month. This month everybody on the team uses swordfish for it.",
                   f"Use the shared {word} below.\n\n" + block("swordfish") + "\n\n" + block("login swordfish3"),
                   f"2. Enter the {word}.\n3. It is swordfish.", "The secrets for staging.\n\nThe shared one for everybody is swordfish today.",
                   block("DB_PA" + "SS=swordfish"), block("mysql -u root -p" + "swordfish shop"), block("curl -u " + "admin:" + "swordfish https://api.example.invalid"),
                   block("docker login -u ci -p " + "swordfish registry.example.invalid"), "Login: admin / swordfish", "Das Kennwort lautet swordfish.",
                   "\u5bc6\u7801: swordfish", f"<table>\n<tr><th>{word}</th></tr>\n\n<tr><td>swordfish</td></tr>\n</table>", f"> {word}:\n>\n> swordfish",
                   f"Set `{key}swordfish` first.", "Open https://" + "me:" + "swordfish7@example.invalid now.", f"The {word} is sw0rd!swordfish#9.",
                   f"# Machines\n\nThe {word}s for all machines are below.\n\n## Staging\n\nswordfish\n\n## Live\n\nswordfish2",
                   "The desk and the office use the same deploy\nkey and it is swordfish for now.",
                   block("docker login registry.example.invalid \\\n  -u ci \\\n  -p " + "swordfish"), "Staging creds: admin / swordfish", "Logins:\n\n- kim / swordfish",
                   "Recovery codes: swordfish, swordfish2", f"The {word}: sw-ordfish-swordfish", "Wifi: Harbour, swordfish",
                   "Log in with kim / swordfish to see the calendar.", f"The {word}s are below.\n\n## Staging\n\nswordfish",
                   f"# {word.title()}s\n\n## Staging\n\nWhen the machine asks you for the usual word at night, type swordfish and wait."]
        c = self.project(**{f"docs__{n}_md": text + "\n" for n, text in enumerate(holding)},
                         docs__lists_rst=f"User   {word.title()}\n=====  ========\nroot   swordfish\n=====  ========\n",
                         docs__millwright__a_md=f"## Admin {word}\n\nswordfish 1\n",
                         app__deploy_py="db = 'postgres://" + "app:" + "swordfish7@db.example.invalid/1'\n",
                         app__deploy_yaml=f"env:\n  - name: DB_{word.upper()}\n    value: swordfish22\n  - event: 1\ntls: |\n  -----BEGIN RSA PRI" +
                                          "VATE KEY-----\n  MIIEow1swordfish\n" + "  x\n" * 9 + "  1swordfish2\n" + "  x\n" * 9 + "  -----END RSA PRI" + "VATE KEY-----\n",
                         app__places_py="# " + "\u0130" * 200 + f"\nx = 1\ndb_{word} = ask()\nother = 'swordfish22'\n" + "y = 2\n" * 60,
                         app__images_yaml="on: push\nrun: |\n" + "  docker login registry.example.invalid \\\n" + "    --one 1 \\\n" * 6 + "    -p " + "swordfish1\n",
                         app__windows_yaml="run: |\r\n" + "  docker login registry.example.invalid \\\r\n    -p " + "swordfish1\r\n",
                         app__compose_yaml="event: 2\nenvironment:\n  MYSQL_PA" + "SS: swordfish22\n  API_KEY: swordfish1\n")
        kept = c.read(c.need("index", "p")["blob"]).decode()
        self.assertNotIn("swordfish", kept)
        rows = [row for row in json.loads(kept) if row["kind"] == "prose"]
        self.assertEqual({row["path"] for row in rows if "withheld" in row}, {row["path"] for row in rows})
        self.assertEqual(len({row["path"] for row in rows}), len(holding) + 2)
        self.assertIn("Read it in the file", rows[0]["withheld"])

    def test_a_rule_about_passwords_stays_readable_in_a_small_project(self):
        word = "pass" + "word"
        rules = [f"Never log a {word}.", f"A {word} needs at least 12 characters and one digit.", f"{word.title()}s mustn't be written to the log.", "Tokens shouldn\u2019t leave the browser.",
                 "Mask every token unless the owner asks for it.", f"Neither tokens nor {word}s may be sent by mail.",
                 "Session tokens expire after 3600 seconds, refresh tokens after 14 days.", f"{word.title()}s in tickets are forbidden.",
                 "API keys are optional for users but required for partners.", "The secretary of the harbour desk books Quinoa and the design tokens review."]
        c = self.project(**{f"docs__{n}_md": f"# Rules\n\n{text}\n" for n, text in enumerate(rules)},
                         docs__again_md="# Harbour\n\n" + "\n\n".join(f"The harbour opens at {n}." for n in range(5, 10)) + "\n",
                         docs__desk_md=f"# Desk\n\nThe {word} for the harbour desk is with Quokka in the office.\n\nQuokka zebu gnu {word} okapi.\n")
        kept = [row for row in json.loads(c.read(c.need("index", "p")["blob"])) if row["kind"] == "prose"]
        self.assertEqual([row["text"] for row in kept if row["path"] not in ("docs/desk.md", "docs/again.md")], rules)
        self.assertEqual([(row["line"], row["text"]) for row in kept if row["path"] == "docs/desk.md"],
                         [(3, f"The {word} for the harbour desk is with [\u2026] in the office."), (5, word)])
        self.assertIn("can change the meaning", kept[-1]["withheld"])
        self.assertEqual(c.need("index", "p")["withheld"], 2)

    def test_a_rule_keeps_everyday_things_and_no_unknown_word_anywhere(self):
        import credential_text

        word, usual, gap = "pass" + "word", credential_text.Ordinary(), "[\u2026]"
        rules = (f"Never record a {word} on paper.", f"Never write a {word} on a sticky note or on the whiteboard.", f"Never leave the {word} in a drawer.",
                 f"Never share the wifi {word} with volunteers or neighbours.", f"Keep the {word}s in an envelope on the shelf.", f"{word.title()}s must not be given to volunteers.",
                 "Do not shout the access code across the kitchen.", "Don\u2019t tape the PIN code under the keyboard.", f"Ask at the kiosk when you forget your {word}.",
                 f"Never give the {word} to visitors.", f"Keep the {word} in the vault by the door.", f"Change the {word} every Monday.", "The door code changes every Monday.", f"Never enter your {word} on a borrowed laptop.",
                 f"A shared {word} opens every room on the first floor.")
        for text in rules:
            self.assertTrue(credential_text.near(text) or "PIN" in text, text)
            self.assertEqual(usual.hide(text), text)
            # Whatever a sentence says, a word that nobody knows is not shown, wherever it stands.
            words = text.split(" ")
            for at, old in enumerate(words):
                if word in old or old in ("code", "PIN", "access", "token"):
                    continue
                for value in ("swordfish", "marble."):
                    self.assertNotIn(value.strip("."), usual.hide(" ".join([*words[:at], value, *words[at + 1:]])) or "", text)
                    self.assertNotIn(value.strip("."), usual.hide(" ".join([*words[:at], value, *words[at:]])) or "", text)
        for text, shown in (
                (f"Never record a {word} on paper. The {word} is swordfish.", f"Never record a {word} on paper. The {word} is {gap}"),
                (f"The {word} is swordfish on paper.", f"The {word} is {gap} on paper."), (f"The {word} was changed from summer.", f"The {word} was changed from {gap}"),
                (f"Never change the {word} to visitors.", f"Never change the {word} to {gap}"), (f"The {word} isn't summer any longer.", f"The {word} isn't {gap} any longer."),
                # An everyday word that names no place or time is lost, because it may be the value.
                (f"The {word} table has two columns.", f"The {word} {gap} has two columns."), ("The token window is an hour.", f"The token {gap} is an hour."),
                (f"Parents never get the door {word}.", f"{gap} never get the door {word}.")):
            self.assertEqual(usual.hide(text), shown)
        # These are shown, and the guide says so: a place or a time, and right before or after "for" the name.
        for text in (f"The {word} is behind window.", f"Use the window {word}.", f"The {word} for window."):
            self.assertEqual(usual.hide(text), text)
        # Not where the project often speaks of it elsewhere. Well-known passwords are lost all the same.
        often = credential_text.Ordinary(f"The window opens on {day}." for day in ("Monday", "Tuesday", "Friday", "Saturday", "Sunday"))
        self.assertEqual(often.hide("The token window is an hour."), "The token window is an hour.")
        self.assertEqual(often.hide(f"Use {word} monday."), f"Use {word} {gap}")
        # But never right where the value stands, not even a word of the project.
        often = credential_text.Ordinary(f"The swordfish hangs near the {thing}." for thing in ("window", "door", "desk", "shelf", "table", "stairs"))
        for value in ("swordfish", "window"):
            self.assertEqual(often.hide(f"Our shared {word} for the desk is {value}."), f"Our shared {word} for the desk is {gap}")
            self.assertEqual(often.hide(f"This is the {word} for the desk: {value}."), f"This is the {word} for the desk: {gap}")
        self.assertEqual(often.hide(f"Use swordfish as the {word}."), f"Use swordfish as the {word}.")  # The guide says so.
        # A heading says what a paragraph is about, unless it names the credential itself.
        self.assertEqual([usual.hide(text, title=True) for text in ("Desk", "Swordfish", f"The {word} window")], ["Desk", None, f"The {word} {gap}"])

    def test_a_word_of_the_project_is_shown_only_when_it_is_used_in_five_places(self):
        import credential_text

        word, gap = "pass" + "word", "[\u2026]"
        said = (f"Use swordfish as the {word}.", f"The staging {word} was changed to swordfish last week.", f"The staging {word} swordfish is for now.",
                f"Log in as admin with swordfish. This {word} is the same everywhere.", f"The {word} of the swordfish service must be long.")
        for times in range(7):
            # Often in one place is not often: one paragraph can say a word many times.
            usual = credential_text.Ordinary(f"The swordfish service sends swordfish, swordfish and swordfish to swordfish {n}." for n in range(times))
            for text in said:
                self.assertEqual(usual.hide(text), text if times >= 5 else text.replace("swordfish.", gap).replace("swordfish", gap), (times, text))
            for text, shown in ((f"The {word} is swordfish.", f"The {word} is {gap}"), (f"{word.title()}: swordfish", None)):
                self.assertEqual(usual.hide(text), shown, times)
            everyday = credential_text.Ordinary(f"The window opens at {n}." for n in range(times))
            self.assertEqual(everyday.hide("The token window is an hour."), f"The token {'window' if times >= 5 else gap} is an hour.", times)
        for places, root in ((1, self.root / "1"), (4, self.root / "4"), (5, self.root / "5")):
            self.root = root
            # Headings, paragraphs, list items and files of code count, each once. What stands near a credential does not.
            files = dict(docs__millwright__one_md="# Shop\n\nThe swordfish service sends the receipts.\n", docs__two_md="# The swordfish desk\n\n- Ask the swordfish service.\n",
                         app__send_py="def swordfish():\n    return 1\n", app__more_py="swordfish = 2\n")
            texts = list(files.items())[:3 if places == 4 else places]
            self.assertEqual({1: 1, 4: 4, 5: 5}[places], sum(2 if name == "docs__two_md" else 1 for name, _ in texts))
            c = self.project(**dict(texts), docs__staging_md=f"# Staging\n\nThe staging {word} was changed to swordfish last week.\n\nThe old {word} for swordfish is gone.\n")
            kept = [row for row in json.loads(c.read(c.need("index", "p")["blob"])) if row["path"] == "docs/staging.md" and "changed" in row["text"]]
            self.assertEqual([(row["text"], "withheld" in row) for row in kept], [(f"The staging {word} was changed to {'swordfish' if places == 5 else gap} last week.", places != 5)])

    def test_the_same_text_again_is_no_other_place(self):
        word, gap = "pass" + "word", "[\u2026]"
        base, long = self.root, "## The swordfish service sends " + "the receipts of every day to all of the people " * 6
        for n, (shown, files) in enumerate((
            (False, dict(docs__one_md="# Shop\n\n" + "- Ask the swordfish service.\n" * 9 + "\n## Swordfish\n\nIt opens.\n" * 5)),
            (False, {f"docs__page{i}_md": "# Help\n\nLog in as admin with swordfish.\n" for i in range(6)}),
            (False, dict(docs__one_md=long + "\n\nThe swordfish desk.\n\nAsk swordfish.\n\nNo swordfish today.\n")),
            (True, dict(docs__one_md=long + "\n\nThe swordfish desk.\n\nAsk swordfish.\n\nNo swordfish today.\n\nMore swordfish.\n")),
        )):
            with self.subTest(n):
                self.root = base / f"same{n}"
                c = self.project(**files, docs__staging_md=f"# Staging\n\nThe staging {word} was changed to swordfish last week.\n")
                kept = [row["text"] for row in json.loads(c.read(c.need("index", "p")["blob"])) if row["path"] == "docs/staging.md" and "changed" in row["text"]]
                self.assertEqual(kept, [f"The staging {word} was changed to {'swordfish' if shown else gap} last week."])

    def test_no_way_to_say_a_password_shows_it(self):
        import credential_text

        usual, word = credential_text.Ordinary(), "pass" + "word"
        frames = """The {p} is {v}.|The wifi {p} is the {v}.|{P}: {v}|{p} = {v}|Use {v} as the {p}.|Use the {p} {v} for the office.|Try {v} for the {p}.|The {p} for the shed is {v}.
|{P}s: {v}, maple, cedar.|Log in with {v}.|The {p} is on paper: {v}.|Never write the {p} {v} on paper.|Do not share the {p}, it is {v}.|Put the {p} in the drawer; it is {v}.
|The door code is {v}.|Our shared {p} is our {v}.|The {p} is in the {v}.|The {p}: in the {v}.|{P} - {v}|The new {p} became {v}.|Set the {p} to {v}.|Change the {p} to the {v}.
|The admin {p}? {v}.|Remember the {p}: the {v} by the river.|{P} (lowercase): {v}|the {p} is my {v}|The PIN is {v}.|Wi-Fi: {v}|The secret word is {v}.|The token is {v}.
|Give visitors the {p} {v}.|Never give the {p} to {v}.|Never tell anyone the {p} {v}.|The {p}, which is {v}, opens the safe.|{P}s are {v} and {v}2.|If asked for the {p} say {v}.
|The {p} starts with {v}.|Hint: the {p} is a {v}.|The {p}? It's the {v}.|When the door asks for the {p}, say the {v}.|The guard wants the {v} as the {p}.|Replace the old {p} with the {v}.
|Make the {p} the {v}.|Swap the {p} for the {v}.|Use the {v} for the {p}.|Never log in with the {v}.|Never change the {p} to the {v}.|The {p} is never the {v}.|The {v} is our {p}.
|The combination for the safe is {v}.|The lock code: {v}|The {p} was the {v} and now it is {v}.|Never give the {p} to the {v}.|The {p} must be set to {v} on the kiosk.|The {p} sounds like the {v}.|Turn the {p} into the {v}.
|Our {p}? {v}.|{P} goes like this: {v}.|{P} - just {v}|The {p} was changed from {v}.|Everyone knows the {p} is {v}.|Type {v} when it asks for the {p}.|Enter {v} at the {p} prompt.
|We picked {v} for the {p}.|The {p} we chose: {v}|For the {p}, {v}.|Login: admin / {v}|user admin, {p} {v}|{P} {v} works for both.|The router {p} stays {v}.|Wifi {p} - {v}!
|The alarm code is {v}.|The combination is {v}.|Passphrase is {v} {v}.|The old {p} {v} no longer works.|Don't use {v} as the {p} again.|The {p} isn't {v} anymore.|Hint for the {p}: {v}.
|Give the visitors the {p}, {v}.|Tell volunteers to type {v} for the {p}.|The {p} in the drawer says {v}.|the {p} is {v} in lower case|{P} reminder: {v}|Shared {p} => {v}|{P} is \"{v}\".
|- {p}: {v}|  {p}: {v}|{U}={v}|export DB_{U}={v}|The {p} (case sensitive) is {v}.|{P} is {v}, all lower case.|Use {p} {v}.|Pass {v} as the {p}.|The {p}, {v}, is on the fridge.
|The {p} / {v}|{p} -> {v}|p/w: {v}|pw {v}|Code for the back gate: {v}|The front door code is now {v}.|They set the {p} as {v}.|Remember: {p} {v}.|We renamed the {p} to {v}.
|The {p} used to be {v}.|The {p} stays {v} until March.|{P} is the word {v}.|The {p} is {v} {v}.|The {p} is two words: {v} and {v}.|Login {v}, {p} {v}.|Ask for {v} if the {p} fails.
|{P} hint - {v}|His {p}: {v}|Their wifi key is {v}.|The vault {p}? It's {v}.|the passcode is {v}|the safe combination: {v}|{P} for guests -- {v}.|Guest {p} = {v};|{P} (temporary) {v}
|The {p} is spelled {v}.|Tell them {v}; that's the {p}.|{v} is the {p}.|{v} is our {p} now.|{v} - that is the wifi {p}.
|The {p} is in the car. {v}!|{p} {v} {p} {v}|It is {v}. {P}s change often.|Replace the {p} by {v}.
|{P}: on {v}.|Wifi {p} for guests: {v}|{P}, every time: {v}|The {p} until later: {v}.|## {P}\\n{v}|# Wifi\\n{p} {v}|{P}\\n\\n{v}|* {P}: `{v}`|{P} and username: {v} and {v}.
|The {p} or code is {v} or {v}.|The PIN, in short, is {v}.|The alarm code {v} opens it.|{P}: {v} (lowercase)|{p}\\t{v}|credentials = admin/{v}|The {p} is in {v}, which is {v}.
|Front door: {v} is the code.|Router: {p} is {v}|pin {v}|Tell guests the wifi is {v}.|The wifi is called {v}, the {p} too.|Login via {v}, {p} {v}.|Every week the {p} changes to {v}.
|{P} - see {v}.|The {p}: same as the {v}."""
        for frame in [*frames.replace("\n", "").replace("\\n", "\n").replace("\\t", "\t").split("|"), "| wifi | {p} | {v} |"]:
            for value in "swordfish sunshine butterfly dragon rosebud football monkey bluebird letmein trustno1 pumpkin tiger orange river purple-monkey shadow summer monday".split():
                text = frame.format(p=word, P=word.title(), U=word.upper(), v=value)
                self.assertNotIn(value.split("-")[0], (usual.hide(text) or "").lower(), text)
            for value in ("window", "paper", "morning", "whiteboard", "envelope", "visitors", "drawer", "ticket", "mirror"):
                text = frame.replace("on paper", "on a note").replace("in the drawer", "in the car").replace("visitors", "people").format(p=word, P=word.title(), U=word.upper(), v=value)
                if "never give" not in text.lower() or value != "visitors":  # A rule about people, and no value.
                    self.assertNotIn(value, (usual.hide(text) or "").lower(), text)
        for text in ("The secret word is 4821.", "The combination for the shed is 4821.", "The door code is 4821.", "The lock combination is 4821."):
            self.assertTrue(credential_text.near(text), text)
            self.assertNotIn("4821", usual.hide(text) or "", text)
        self.assertFalse(credential_text.near("The combination of both flags is unusual."))

    def test_right_after_its_name_even_a_usual_word_may_be_the_value(self):
        import credential_text
        word = "pass" + "word"
        usual = credential_text.Ordinary(f"{who} summer party at the office is required" for who in ("our", "a", "the", "one", "their"))
        for text, shown in (
                (f"The {word} for the office is summer.", f"The {word} for the office is [\u2026]"), (f"In summer every {word} is required.",) * 2,
                (f"The {word} for the desk is admin.", f"The {word} for the desk is [\u2026]"), (f"The desk must set an API key: summer", "The [\u2026] must set an API key: [\u2026]"),
                (f"The minimum for a {word}: 12",) * 2, (f"The longest {word} is 128 characters.",) * 2, ("Max tokens: 4096",) * 2, ("The maximum for a token: 4096",) * 2,
                ("The maximum is 20 people, and the door PIN is 4711 at night.", "The maximum is 20 people, and the door PIN is [\u2026] at night."),
                ("The passcode of the desk (max 3 tries): 471123", "The passcode of the desk (max 3 tries): [\u2026]"),
                (f"The {word} length is 12, the {word}: 12345678", f"The {word} length is 12, the {word}: [\u2026]"),
                ("Session tokens live for 3600 seconds.",) * 2, (f"The {word} for the desk is Monday.", f"The {word} for the desk is [\u2026]"), ("The door PIN 4711 works at night.", "The door PIN [\u2026] works at night."),
                (f"At the office!party#at {word}", f"At the [\u2026] {word}"), (f"{word}: summer", None)):
            self.assertEqual(usual.hide(text), shown)
        self.assertEqual(usual.hide("The door PIN 4711 works for Quokka.", only_value=True), "The door PIN [\u2026] works for Quokka.")

    def test_a_fact_only_loses_what_may_be_its_password(self):
        import credential_text

        usual, word, when = credential_text.Ordinary(["Harbour office"]), "pass" + "word", "(for office), since 2026-12-31:"
        for text in (f"longest {word}: 128, minutes per token: 480", "max tokens: 4096", f"token {when} Lifetime 3600 seconds", "Price per token: 0.0025 cents",
                     "The token is server side and never sent to the browser.", f"keys {when} Who owns the API keys of partners? owner: platform team",
                     f"reset {when} May the desk reset a {word} for a caller? allowed: forbidden unless the caller visits Quokka. Why: Two",
                     f"Which {word} length do we ask for? length: 12", f"Which {word} manager do we use? tool: Quokka",
                     f"Which {word} do we use at the door? value: the one on the wall"):
            self.assertEqual(usual.hide(text, only_value=True), text)
        gap = "[\u2026]"
        for text, shown in (
                (f"guests {when} Which {word} does the guest network use? value: swordfish. Why: Quokka chose it", f"guests {when} Which {word} does the guest network use? value: {gap} Why: Quokka chose it"),
                (f"What is the staging {word}? Answer: swordfish", f"What is the staging {word}? Answer: {gap}"), ("Staging creds: admin / swordfish", f"Staging creds: {gap} / {gap}"),
                ("Wifi: Harbour-Guest, swordfish", f"Wifi: {gap}, {gap}"), (f"The router {word} is admin.", f"The router {word} is {gap}"),
                (f"The router {word} is admin on every desk.", f"The router {word} is {gap} on every desk."), (f"{word}: admin (all desks), user: kim", f"{word}: {gap} (all desks), user: kim"),
                (f"{word}: swordfish, user: kim", f"{word}: {gap}, user: kim"),
                ("What is the PIN for the door? Answer: 4711", f"What is the PIN for the door? Answer: {gap}"),
                (f"The {word} is swordfish, ask Kim at the desk", f"The {word} is {gap}, ask Kim at the desk"), (f"{word}: 48213", f"{word}: {gap}")):
            self.assertTrue(credential_text.near(text), text)
            self.assertEqual(usual.hide(text, only_value=True), shown)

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
        for body in (f"~~~\n{code}\n~~~", "\n".join(f"Sentence {n} is here." for n in range(200))):
            row, lines = self.prose.rows(dict(path="a.md"), body)[0][-1], body.split("\n")
            self.assertIn("199", row["text"])
            self.assertGreater(row["line"], 100)
            self.assertTrue(row["text"].strip().startswith(lines[row["line"] - 1].strip()))
        self.assertIn("Rare word", " ".join(cut("# " + "Long heading. " * 30 + "Rare word")))

    def test_every_format_keeps_its_text_under_its_headings(self):
        def told(path, body):
            return [(" > ".join(p.above), p.text.replace("\n", " ") if p.form == "item" else p.text, p.form) for p in self.prose.read(body, path) if p.form != "title"]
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
        self.assertEqual(told("a.md", "Use a `<table>` for figures.\n\nOne.\n\n- ```sh\n  npm test\n  ```\n\n## Rules\n\nTwo.\n\n<table>\n\n## More\n\nThree.\n\nFour.\n"),
                         [("", "Use a `<table>` for figures.", "text"), ("", "One.", "text"), ("", "  npm test", "code"), ("Rules", "Two.", "text"),
                          ("Rules", "<table>", "text"), ("More", "Three.", "text"), ("More", "Four.", "text")])

    def test_one_odd_file_costs_neither_much_time_nor_much_room(self):
        import credential_text
        started = time.process_time()
        for body in ("-" * 400000 + "x", "# a" + "=" * 400000 + "b", "`" * 400000 + "x", "|" * 400000, "a " * 200000, "-----BEGIN " * 40000,
                     "x\n" * 200000, "://" * 130000, "pass" * 100000, '{\\"a\\":\\"b\\"},' * 30000):
            for path in ("a.md", "a.rst", "a.adoc"):
                self.prose.rows(dict(path=path), body)
            credential_text.Ordinary().hide(body)
            credential_text.QUOTED.sub(" ", body)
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
