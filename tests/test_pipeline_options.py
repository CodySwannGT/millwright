"""What an owner can pick for the project's own pipeline, and what the chosen level allows."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).parents[1]
sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "tests")]
import core
from guardrail_questions import EFFECTS, RESULTS
import test_guardrail_look as shared

SLOW = "shipping.keeps-up"


def load_tests(_loader, _tests, _pattern):
    """The borrowed tests already run in their own file."""
    return unittest.TestSuite(Pipeline(name) for name in vars(Pipeline) if name.startswith("test_"))


class Pipeline(shared.Look):
    def option(self, effect, **extra):
        return dict(dict(id=effect, title=f"Change the long test run ({effect})", tradeoffs="Uses four machines",
                         spending="none", effect=effect), **extra)

    def offered(self, *effects, question=SLOW, state="partial", **extra):
        self.look(f"look{core.uid()}", all=True)
        return self.report(dict(question=question, state=state, why="A change waits two hours", evidence=[
            {k: v for k, v in self.ran(caught="nothing").items()}],
            options=[self.option(e) for e in effects or EFFECTS], **extra))

    def level(self, tier):
        ask = dict(project="p", expected=self.c.call("assurance.plan", dict(project="p"))["revision"],
                   settings=dict(tier=tier))
        self.c.call("assurance.configure", dict(ask, approve=self.c.call("assurance.configure", ask)["approve"]))

    def ticket(self):
        return self.c.need("ticket", self.question(SLOW)["choice"]["ticket"])

    def test_an_examining_agent_offers_changes_and_nothing_starts(self):
        before = len(self.c.all("ticket"))
        given = self.offered()
        self.assertEqual((given["refused"], len(given["recorded"])), ([], 1))
        found = self.question(SLOW)
        self.assertEqual(([o["effect"] for o in found["options"]], found["next"]), (list(EFFECTS), "choose"))
        self.assertEqual(len(self.c.all("ticket")), before)

    def test_a_pick_becomes_work_that_waits_for_the_owner(self):
        self.offered()
        self.choose("same", SLOW)
        ticket = self.ticket()
        self.assertFalse(ticket["authorized"])
        self.assertEqual(self.question(SLOW)["next"], "approve")
        self.assertIn(EFFECTS["same"], ticket["instructions"])
        self.assertIn("Do not ask for wider access", ticket["instructions"])
        self.assertTrue(any("before and after" in line for line in ticket["acceptance"]))

    def test_a_check_waits_only_at_a_level_that_allows_it(self):
        self.offered()
        for tier in (None, "regulated"):
            if tier:
                self.level(tier)
            for effect in ("later", "fewer"):
                with self.subTest(tier=tier, effect=effect), self.code("level_keeps_every_check"):
                    self.choose(effect, SLOW)
        self.assertNotIn("choice", self.question(SLOW))
        self.level("standard")
        self.choose("later", SLOW)
        self.assertIn("security, payments and sign-in stay before the release", self.ticket()["instructions"])

    def test_every_level_allows_a_change_that_keeps_all_checks(self):
        self.offered()
        self.level("regulated")
        self.choose("same", SLOW)
        self.assertFalse(self.ticket()["authorized"])

    def test_an_offer_says_what_happens_to_the_checks(self):
        for bad in (dict(effect="faster"), dict(effect=None), dict(extra=1)):
            with self.subTest(bad):
                self.look(f"look{core.uid()}", all=True)
                given = self.report(dict(question=SLOW, state="partial", why="Slow", evidence=[self.ran()],
                                         options=[dict(self.option("same"), **bad)]))
                self.assertEqual([r["code"] for r in given["refused"]], ["invalid_options"])
        option = self.option("same")
        del option["effect"]
        with self.code("invalid_options"):
            self.answer(SLOW, "partial", evidence=[self.ran()], options=[option])
        # Every other question keeps the options it always had.
        self.answer("load.capacity", "missing", options=[option])
        with self.code("invalid_options"):
            self.answer("load.speed", "missing", options=[self.option("same")])

    def test_only_the_two_questions_about_results_take_offers_from_a_report(self):
        self.look()
        self.report(self.row(options=[self.option("same")]))
        self.assertNotIn("options", self.question("security.attack"))
        for question in RESULTS:
            self.assertEqual(self.offered("same", question=question)["refused"], [])
            self.assertEqual(len(self.question(question)["options"]), 1)

    def test_the_agent_hears_which_level_the_owner_chose(self):
        self.assertIsNone(self.look("before")["level"])
        self.level("regulated")
        self.assertEqual(self.look("after", all=True)["level"], "regulated")
        guide = (self.folder / "README.md").read_text()
        self.assertFalse([e for e in EFFECTS if f"`{e}` ({EFFECTS[e]})" not in guide] or "@" in guide)
