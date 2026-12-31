"""An agent can look up what the factory knows, with its own tools, in the middle of its work."""
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import repo
from test_runtime import IMAGE

sys.path.insert(0, str(ROOT / "engine"))
try:
    import agents
    import core
    import known
    import worker_io
finally:
    sys.path.pop(0)

AGENT = """
import json, pathlib, sys
task = json.load(sys.stdin)
page = pathlib.Path(task["known"]["file"])
rule = next(line for line in page.read_text().splitlines() if "minor" in line)
pathlib.Path("app/hours.txt").write_text(rule + "\\n")
page.write_text("changed")
print(json.dumps(dict(outcome="edited", usage={})))
"""


class Known(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        repo(self.root / "src", {"hours.txt": "9 to 5\n", "fees.md": "# Fees\n\nMedicaid patients are never charged a no-show fee.\n"})
        self.c = self.enterContext(closing(core.Context(self.root / "home", core.uid(), True)))
        self.c.call("project.adopt", dict(id="shop", repos=dict(app=str(self.root / "src")), policy={}))
        self.c.call("project.create", dict(id="other"))

    def term(self, project="shop", **fields):
        return self.c.call("ontology.put", {**dict(project=project, id="guardian", scope="office", meaning="The person who signs for a minor",
                                                   aliases=["surety"], source="docs/glossary.md"), **fields})

    def decide(self, answer=None):
        t = self.c.call("ticket.submit", dict(project="shop", title="Show hours", scope=["app/hours.txt"], acceptance=["Shown"],
                                              verification={"Shown": dict(path="app/hours.txt", contains="minor")}, authorized=True))
        q = self.c.call("decision.ask", dict(project="shop", tickets=[t["id"]], rule="cancelling", scope="office", audience=["owner"],
                                             fields=["hours"], question="How long before a visit can somebody cancel?", options=[12, 24],
                                             recommendation="24", evidence=["terms"]))
        if answer:
            self.c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer=answer, rationale="The desk needs a day"))
        return self.c.need("ticket", t["id"])

    def test_nothing_known_makes_no_page(self):
        self.assertIsNone(known.page(self.c, "shop"))
        self.term(project="other")
        self.assertIsNone(known.page(self.c, "shop"))

    def test_each_fact_is_one_line_with_its_source(self):
        self.term()
        self.decide()
        page = known.page(self.c, "shop")
        self.assertIn("## What words mean here\n\n- guardian (for office): The person who signs for a minor. Also called: surety. "
                      "From: docs/glossary.md\n", page)
        self.assertIn("## Still open. Do not guess these.\n\n- cancelling (for office): How long before a visit can somebody cancel?\n", page)
        self.assertNotIn("## Decided", page)
        self.assertNotIn("owner", page)

    def test_a_decision_replaces_its_question(self):
        self.decide(dict(hours=24))
        self.c.call("claim.record", dict(project="shop", scope="office", rule="cancelling", source="fees.md", value=dict(hours=12), confidence=.8))
        page = known.page(self.c, "shop")
        day = time.strftime("%Y-%m-%d", time.gmtime())
        self.assertIn(f"## Decided\n\n- cancelling (for office), since {day}: hours: 24. Why: The desk needs a day\n", page)
        self.assertIn("- cancelling (for office): hours: 12. From: fees.md. Differs from the decision\n", page)
        self.assertNotIn("Still open", page)

    def test_a_password_stays_out_and_a_large_page_says_what_is_missing(self):
        self.term(meaning="The pass" + "word is swordfish")
        self.assertIsNone(known.page(self.c, "shop"))
        self.assertEqual(self.c.call("ontology.ask", dict(project="shop", query="guardian"))["facts"], [])
        for n in range(4):
            self.term(id=f"word{n}", meaning=f"Meaning {n} " + "x" * 200)
        with patch.object(known, "LARGEST", 1400):
            page = known.page(self.c, "shop")
        self.assertLess(len(page), 1700)
        self.assertIn("more did not fit", page)

    def test_the_question_gives_the_same_facts_and_no_internal_details(self):
        self.term()
        self.decide(dict(hours=24))
        seen = self.c.call("ontology.ask", dict(project="shop", query="Can a surety cancel for a minor?"))
        self.assertEqual(seen["facts"][0], dict(type="term", id="guardian", text="guardian (for office): The person who signs for a minor. "
                                                "Also called: surety. From: docs/glossary.md"))
        for fact in seen["facts"]:
            self.assertIn("- " + fact["text"] + "\n", known.page(self.c, "shop"))
        self.assertNotIn("question", {fact["type"] for fact in self.c.call("ontology.ask", dict(project="shop", query="cancelling"))["facts"]})
        self.assertEqual(self.c.call("ontology.ask", dict(project="shop", query="no-show fee"))["documents"][0],
                         dict(repo="app", path="fees.md", line=3, heading="Fees", text="Medicaid patients are never charged a no-show fee."))
        self.assertIs(seen["authorized"], False)
        self.assertNotIn("audience", json.dumps(seen))
        self.assertEqual(self.c.call("ontology.ask", dict(project="other", query="guardian"))["facts"], [])
        for wrong in (dict(query=""), dict(query="x" * 513), dict(query="x", limit=0), dict(query="x", limit=21), dict(query="x", scope="home")):
            with self.assertRaises(core.Error):
                self.c.call("ontology.ask", dict(project="shop", **wrong))

    def test_a_working_agent_finds_it_beside_the_source_and_it_never_comes_back(self):
        """An ordinary process stands in for the container. It gets the same folder and the same assignment."""
        self.term()
        self.c.call("profile.put", dict(id="reader", provider="external", roles=["implementation"], projects=["shop"], image=IMAGE,
                                        authorized=True, argv=["true"], expires=core.now() + 86400))
        t = self.decide(dict(hours=24))
        t = self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(authorized=True)))
        self.c.put("ticket", t["id"], dict(t, profile="reader"))
        slot = self.c.call("claim", dict(ticket=t["id"]))
        space = self.c.call("git.prepare", dict(ticket=t["id"], attempt=slot["id"]))
        with patch.object(agents, "native", return_value=([sys.executable, "-c", AGENT], None)), \
                patch.object(agents.checks, "private_docker", return_value="unix:///nonexistent"):
            agents.launch(self.c, self.c.need("ticket", t["id"]), space, slot)
        work = Path(space["paths"]["app"])
        self.assertIn("guardian (for office): The person who signs for a minor.", (work / "hours.txt").read_text())
        self.assertEqual([p for p in work.parent.rglob(known.NAME)], [])

    def test_the_container_drops_it_before_it_returns_the_work(self):
        seed, tmp = self.root / "seed", self.root / "tmp"
        (seed / "app").mkdir(parents=True)
        tmp.mkdir()
        (seed / "app/a.txt").write_text("a")
        (seed / known.NAME).write_text("known")
        script = worker_io.WRAPPER.replace("/tmp", str(tmp)).replace("/seed", str(seed))
        archive = subprocess.run(["sh", "-c", script, "millwright", "cat", known.NAME], check=True, capture_output=True).stdout
        back = self.root / "back"
        back.mkdir()
        self.assertEqual(worker_io.receive(archive, dict(app=str(back)), 1 << 20), b"known")
        self.assertEqual([p.name for p in back.iterdir()], ["a.txt"])
