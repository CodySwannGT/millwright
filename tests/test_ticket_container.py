"""Tickets that start by themselves, with every agent in its real container. Needs Docker, so the hosted checks leave it out."""
import json
import unittest

import test_ticket_agent as shared
from test_ticket_agent import agents
import test_ticket_prepare as prepare

PREPARER = """import json, pathlib, sys
data = json.load(sys.stdin)
here = pathlib.Path("prepare")
known = sys.argv[2:]  # The words that the test gave to the project. Without any there is no such file.
assert data["role"] == "foreman" and sorted(map(str, pathlib.Path().iterdir())) == ["_known.md"] * bool(known) + ["prepare"]
assert all(word in pathlib.Path("_known.md").read_text() for word in known) and "`_known.md`" in (here / "README.md").read_text()
given = json.loads((here / "ticket.json").read_text())
assert "report.json" in (here / "README.md").read_text() and "Friday" in (here / "source/site/hours.html").read_text()
assert "Saturday is missing" in given["text"], given
fill = {k: v for k, v in json.loads(sys.argv[1]).items() if k in given["fill_in"]}
(here / "report.json").write_text(json.dumps(dict(ticket=given["ticket"], fill=fill)))
print(json.dumps(dict(outcome="edited", model="local", usage=dict(input=0, output=0))))"""


class Container(shared.Case):
    def contain(self):
        self.assertTrue(self.c.call("commission", {})["qualified"])

    def test_a_tracker_ticket_is_done_by_an_agent_in_its_container(self):
        self.set()
        self.sync()
        self.agent(argv=["python3", "-ISc", shared.AGENT])
        t = self.complete()
        done = self.c.call("run", dict(ticket=t["id"]))
        self.assertEqual(done["state"], "completed", done)
        attempt = self.c.need("attempt", done["last_attempt"])
        self.assertEqual((attempt["route"]["profile"], attempt["start"]["origin"]), ("writer", "team"))
        self.assertFalse(self.of("1")["authorized"])


class Prepared(prepare.Case):
    launch = staticmethod(agents.launch)

    def setUp(self):
        super().setUp()
        self.contain()
        self.c.delete("profile", "anybody")

    contain = Container.contain

    def agent(self, key, role, *argv):
        self.c.call("profile.put", dict(
            id=key, provider="external", roles=[role], projects=["shop2"], image=shared.IMAGE, authorized=True,
            argv=["python3", "-ISc", *argv], expires=shared.core.now() + 10**6, expected=self.c.get("profile", key, {}).get("rev", 0)))

    def test_a_sentence_in_the_tracker_is_filled_in_and_done_in_two_containers(self):
        self.c.call("ontology.put", dict(project="shop2", id="late-opening", scope="shop", aliases=[], meaning="After six in the evening", source="Plan"))
        self.agent("reader", "foreman", PREPARER, json.dumps(prepare.FILL), "late-opening", "After six in the evening")
        self.agent("writer", "implementation", shared.AGENT)
        self.turn_on(agent=dict(profile="reader", revision=2, until=shared.core.now() + 10**5, seconds=600))
        self.new()
        self.assertIn("missing_scope", self.gaps())
        self.turn()
        self.assertEqual((self.row()["state"], self.gaps()), ("filled", []), getattr(self, "error", None))
        done = self.c.call("run", dict(ticket=self.of("1")["id"]))
        self.assertEqual((done["state"], done["authorized"]), ("completed", False), done)
        jobs = {t["kind"] if t.get("kind") else "work": self.c.need("attempt", t["last_attempt"])["route"]["profile"]
                for t in self.c.all("ticket") if t.get("last_attempt")}
        self.assertEqual(jobs, dict(prepare="reader", work="writer"))


TESTS = (Container, Prepared)


def load_tests(*_):
    return unittest.TestSuite(case(name) for case in TESTS for name in vars(case) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
