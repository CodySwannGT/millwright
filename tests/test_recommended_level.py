"""How much to check before a release: what is recommended, why, and that nothing changes by itself."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).parents[1]
sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "tests")]
import core
from guardrail_questions import HISTORY
import recommended_level as level
import test_guardrail_look as shared

DAY = 86400
NETS = tuple(level.NEEDS)


def load_tests(_loader, _tests, _pattern):
    """The borrowed tests already run in their own file."""
    return unittest.TestSuite(Level(name) for name in vars(Level) if name.startswith("test_"))


class Level(shared.Look):
    def handles(self, *yes, no=(), **extra):
        place = [dict(kind="source", repo="src", path="scan.yml", line=2)]
        rows = [dict(what=w, applies=True, why="Seen in the app", evidence=place) for w in yes]
        self.look(f"look{core.uid()}", all=True)
        path = self.folder / "report.json"
        path.write_text(json.dumps(dict(look=self.given["look"], handles=[
            *rows, *(dict(what=w, applies=False, why="Looked and found none") for w in no)],
            answers=[self.row("security.attack")], **extra)))
        return self.c.call("guardrail.record", dict(project="p", report=str(path)))

    def nothing(self, *besides):
        return self.handles(*besides, no=[w for w in level.HANDLES if w not in besides])

    def nets(self, *without):
        for name in NETS:
            if name not in without:
                self.answer(name, "covered", evidence=[self.ran()])

    def told(self):
        return self.view()["recommended_level"]

    def test_checks_may_wait_only_when_errors_are_noticed_explained_and_undone(self):
        self.nothing()
        self.nets()
        self.assertEqual((self.told()["level"], self.told()["missing"]), ("prototype", []))
        for name in NETS:
            with self.subTest(name):
                self.answer(name, "partial", evidence=[self.ran()])
                told = self.told()
                self.assertEqual((told["level"], [m["question"] for m in told["missing"]]), (None, [name]))
                self.assertIn("Run every check", told["until_then"])
                self.assertNotIn("preview", told)
                self.answer(name, "covered", evidence=[self.ran()])

    def test_a_written_plan_to_undo_a_release_is_not_a_try(self):
        self.nothing()
        self.nets("shipping.undo")
        said = {k: v for k, v in self.ran().items() if k in ("at", "until")}
        for evidence in ([self.cite()], [dict(said, kind="statement", **{"from": "vendor"},
                                              note="The hosting service can roll back a release")]):
            with self.subTest(evidence[0]["kind"]):
                self.answer("shipping.undo", "covered", evidence=evidence)
                told = self.told()
                self.assertEqual((told["level"], [m["question"] for m in told["missing"]]), (None, ["shipping.undo"]))
                self.assertNotIn("preview", told)
        # How the checks ran says nothing about it, so it cannot even be cited here.
        with self.assertRaisesRegex(core.Error, "nothing else"):
            self.answer("shipping.undo", "covered", evidence=[self.ran(ref=HISTORY + "77b882f4b4c0e99e", caught="nothing")])
        self.assertEqual([m["question"] for m in self.told()["missing"]], ["shipping.undo"])
        self.c.call("guardrail.correct", dict(project="p", question="shipping.undo", state="covered", expected=2,
                                              said="We rolled back in the spring and it worked"))
        self.assertEqual(self.told()["level"], "prototype")

    def test_what_a_person_said_in_an_answer_counts_as_a_try(self):
        self.nothing()
        self.nets("shipping.undo")
        said = {k: v for k, v in self.ran().items() if k in ("at", "until")}
        self.answer("shipping.undo", "covered", evidence=[dict(said, kind="statement", **{"from": "client"},
                                                               note="We rolled back in the spring and it worked")])
        self.assertEqual(self.told()["level"], "prototype")

    def test_money_gets_the_strict_level_however_relaxed_the_rest_looks(self):
        self.nothing("money")
        self.nets()
        told = self.told()
        self.assertEqual((told["level"], told["because"][0]["what"], told["missing"]), ("regulated", "money", []))
        self.assertEqual(told["because"][0]["evidence"][0]["path"], "scan.yml")

    def test_personal_details_and_sign_in_get_the_middle_level(self):
        self.nets()
        for what in ("personal_data", "identity"):
            with self.subTest(what):
                self.nothing(what)
                self.assertEqual(self.told()["level"], "standard")

    def test_a_word_in_a_file_name_only_makes_the_advice_stricter_until_somebody_looks(self):
        self.commit(**{"transactions.py": "def begin(): pass\n"})
        self.nets()
        told = self.told()
        self.assertEqual((told["level"], told["because"][0]["guess"]), ("regulated", True))
        self.nothing()
        self.assertEqual((self.told()["level"], self.told()["because"]), ("prototype", []))

    def test_nothing_looser_is_recommended_before_somebody_said_what_the_project_handles(self):
        self.nets()
        self.assertEqual((self.told()["level"], self.told()["not_examined"]), (None, list(level.HANDLES)))
        self.handles(no=["money"])
        self.assertEqual((self.told()["level"], "money" in self.told()["not_examined"]), (None, False))

    def test_a_claim_is_looked_at_again_when_its_source_is_gone(self):
        self.nothing("money")
        self.commit(**{"scan.yml": "name: other\n"})
        self.assertIn("money", self.told()["not_examined"])

    def test_reading_the_advice_changes_nothing_and_its_preview_works(self):
        self.nothing("money")
        before = self.c.call("assurance.plan", dict(project="p"))
        preview = self.told()["preview"]
        self.assertEqual(self.c.call("assurance.plan", dict(project="p")), before)
        self.assertFalse(before["configured"])
        self.assertIn("approve", self.c.call(preview["op"], preview["args"]))
        self.assertFalse(self.c.call("assurance.plan", dict(project="p"))["configured"])

    def choose(self, settings):
        ask = dict(project="p", expected=self.c.call("assurance.plan", dict(project="p"))["revision"], settings=settings)
        self.c.call("assurance.configure", dict(ask, approve=self.c.call("assurance.configure", ask)["approve"]))

    def test_a_choice_that_is_looser_is_named_and_a_stricter_one_is_left_alone(self):
        self.nets()
        self.nothing("money")
        self.choose(dict(tier="prototype", obligations=["Example rule 7"]))
        told = self.told()
        self.assertTrue(told["looser_than_recommended"])
        self.assertEqual(told["preview"]["args"]["settings"], dict(tier="regulated", obligations=["Example rule 7"]))
        self.choose(dict(tier="regulated"))
        self.nothing()
        told = self.told()
        self.assertEqual((told["level"], told["chosen"]), ("prototype", "regulated"))
        self.assertFalse({"preview", "looser_than_recommended"} & set(told))

    def test_a_bad_claim_is_refused_without_losing_the_answers(self):
        place = [dict(kind="source", repo="src", path="scan.yml", line=2)]
        good = dict(what="money", applies=True, why="Seen", evidence=place)
        for bad in ([], "money", [dict(good, what="cats")], [good, good], [dict(good, evidence=[])],
                    [dict(good, applies="yes")], [dict(good, why="")], [dict(good, extra=1)],
                    [dict(good, evidence=[dict(place[0], line=99)])], [dict(good, evidence=[self.ran()])]):
            with self.subTest(bad):
                self.look(f"look{core.uid()}", all=True)
                path = self.folder / "report.json"
                path.write_text(json.dumps(dict(look=self.given["look"], handles=bad, answers=[self.row()])))
                given = self.c.call("guardrail.record", dict(project="p", report=str(path)))
                self.assertIn("code", given["handles_refused"])
                self.assertEqual(len(given["recorded"]), 1)
        self.assertEqual(self.told()["not_examined"], list(level.HANDLES))

    def test_the_agent_is_asked_what_the_project_handles(self):
        self.look()
        guide = (self.folder / "README.md").read_text()
        self.assertFalse([w for w in level.HANDLES if f"`{w}` ({level.HANDLES[w]})" not in guide] or "@" in guide)
