"""One agent examines a whole project and hands back one report. Offline, synthetic projects."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

import test_guardrail_answers as shared
from test_guardrail_answers import ROOT, WORKFLOW, core

sys.path.insert(0, str(ROOT / "engine"))
try:
    import guardrail_look
finally:
    sys.path.pop(0)


class Look(shared.Case):
    def setUp(self):
        super().setUp()
        self.start()
        self.commit(**{"scan.yml": WORKFLOW, "notes.md": "The staging site is scanned on every merge.\n"})
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def look(self, name="look", **extra):
        self.given = self.c.call("guardrail.look", dict(project="p", output=str(self.root / name), **extra))
        self.folder = Path(self.given["output"])
        return json.loads((self.folder / "questions.json").read_text())

    def report(self, *rows, raw=None, look=None):
        path = self.folder / "report.json"
        path.write_text(json.dumps(rows) if raw is None else raw)
        return self.c.call("guardrail.record", dict(project="p", look=look or self.given["look"], report=str(path)))

    def row(self, question="security.attack", state="covered", **extra):
        evidence = [dict(kind="source", repo="src", path="scan.yml", line=2)] if state in ("covered", "partial") else []
        return {**dict(question=question, state=state, why="The staging site is scanned", evidence=evidence), **extra}

    def refused(self, *rows):
        return {r["question"]: r["code"] for r in self.report(*rows)["refused"]}

    def test_an_agent_gets_every_question_and_the_source_and_nothing_private(self):
        self.commit(**{".env": "MODE=test\n"})
        asked = self.look()
        self.assertEqual(len(asked["questions"]), sum(len(a["questions"]) for a in self.view()["areas"].values()))
        source = self.folder / "source" / "src"
        self.assertEqual((source / "scan.yml").read_text(), WORKFLOW)
        self.assertFalse((source / ".env").exists() or (source / ".git").exists())
        self.assertEqual(asked["left_out"]["src"]["names"], [".env"])
        guide = (self.folder / "README.md").read_text()
        self.assertIn(self.project()["mirrors"]["src"], guide)
        # An instruction must not promise a state or a field that the report cannot use.
        self.assertTrue(all(f"- `{state}`:" in guide for state in shared.answers.STATES))
        self.assertTrue(all(f"`{name}`" in guide or f'"{name}"' in guide for name in guardrail_look.FIELDS))
        self.assertEqual(self.c.all("guardrail_answer"), [])

    def test_one_report_answers_many_questions(self):
        self.look()
        result = self.report(self.row(), self.row("running.alarms", "missing"),
                             self.row("running.recovery", "unknown", ask_client="Has anyone restored a backup?"))
        self.assertEqual([r["question"] for r in result["recorded"]],
                         ["security.attack", "running.alarms", "running.recovery"])
        self.assertEqual((result["refused"], len(result["unanswered"])), ([], self.given["questions"] - 3))
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["respondent_kind"], found["seen_working"]), ("covered", "agent", False))
        self.assertEqual(self.steps("ask"), ["running.recovery"])

    def test_one_bad_answer_does_not_lose_the_others_and_can_be_sent_again(self):
        self.look()
        bad = self.row("load.speed", evidence=[dict(kind="source", repo="src", path="scan.yml", line=99)])
        result = self.report(bad, self.row(), self.row("running.alarms", "covered", evidence=[]), "not an answer",
                             self.row("code.types", "sure"))
        self.assertEqual({r["question"]: r["code"] for r in result["refused"]},
                         {"load.speed": "evidence_missing", "running.alarms": "evidence_required",
                          None: "invalid_answer", "code.types": "invalid_answer"})
        self.assertEqual(self.question("load.speed")["state"], "unknown")
        again = self.report(self.row("load.speed"), self.row(why="Another reason"))
        self.assertEqual(([r["question"] for r in again["recorded"]], again["already"]),
                         (["load.speed"], ["security.attack"]))
        self.assertEqual(self.question("security.attack")["why"], "The staging site is scanned")

    def test_a_report_cannot_speak_for_a_person_or_choose_its_own_version(self):
        self.look()
        said = self.said()
        self.assertEqual(self.refused(self.row(evidence=[said])), {"security.attack": "person_only"})
        self.report(self.row(respondent_kind="human", expected=7, project="other", options=shared.OPTIONS))
        found = self.question("security.attack")
        self.assertEqual((found["respondent_kind"], found["revision"]), ("agent", 1))
        self.assertNotIn("said", found)
        self.assertNotIn("options", found)

    def test_a_correction_made_during_the_look_is_not_overwritten(self):
        self.look()
        self.c.call("guardrail.correct", dict(project="p", question="security.attack", state="covered",
                                              said="A firm does this. You missed it.", look_for=["pentest co"]))
        self.assertEqual(self.refused(self.row(state="missing")), {"security.attack": "stale_revision"})
        # The next agent is told what the person said and what to look for.
        given = next(q for q in self.look("second")["questions"] if q["id"] == "security.attack")
        self.assertEqual((given["said"]["note"], given["look_for"]),
                         ("A firm does this. You missed it.", ["pentest co"]))
        self.report(self.row(state="missing"))
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["said"]["standing"]), ("covered", "unconfirmed"))

    def test_the_source_may_move_on_during_the_look(self):
        self.look()
        note = dict(kind="source", repo="src", path="notes.md", line=1)
        self.commit(**{"scan.yml": "# Moved down by an unrelated edit\n" + WORKFLOW, "notes.md": "Scanning stopped.\n"})
        result = self.report(self.row(), self.row("security.code", evidence=[note]))
        self.assertEqual(self.question("security.attack")["evidence"][0]["line"], 3)
        self.assertEqual([(r["question"], r["code"]) for r in result["refused"]], [("security.code", "stale_source")])

    def test_a_second_look_asks_only_what_needs_another_look(self):
        self.look()
        self.report(self.row(), self.row("running.alarms", "missing"))
        self.commit(**{"scan.yml": "nothing here\n"})
        asked = {q["id"] for q in self.look("second")["questions"]}
        self.assertIn("security.attack", asked)
        self.assertNotIn("running.alarms", asked)
        self.assertIn("running.alarms", {q["id"] for q in self.look("third", all=True)["questions"]})

    def test_nothing_is_written_when_nothing_needs_a_look(self):
        self.look()
        self.report(*(self.row(q, "not_needed") for q in shared.QUESTIONS))
        with self.assertRaisesRegex(core.Error, "still holds") as caught:
            self.look("second")
        self.assertEqual(caught.exception.code, "nothing_to_look_at")
        self.assertFalse((self.root / "second").exists())

    def test_an_older_look_or_a_broken_report_is_refused_whole(self):
        self.look()
        old = self.given["look"]
        self.look("second")
        for code, call in (("look_replaced", lambda: self.report(self.row(), look=old)),
                           ("invalid_report", lambda: self.report(raw="{not json")),
                           ("invalid_report", lambda: self.report(raw="{}")),
                           ("invalid_report", lambda: self.report())):
            with self.assertRaises(core.Error) as caught:
                call()
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.c.all("guardrail_answer"), [])

    def test_two_answers_to_one_question_are_both_refused(self):
        self.look()
        self.assertEqual(self.refused(self.row(), self.row(state="missing")), {"security.attack": "answered_twice"})
        self.assertEqual(self.question("security.attack")["revision"], 0)

    def test_a_need_nobody_listed_can_be_added(self):
        self.look()
        self.report(self.row("security.staff", "missing", ask="Can a former employee still get in?"))
        self.assertEqual(self.question("security.staff")["state"], "missing")

    def test_ordinary_formatting_in_prose_is_accepted(self):
        self.look()
        self.report(self.row(why="Scanned on\nevery merge. "))
        self.assertEqual(self.question("security.attack")["why"], "Scanned on every merge.")
        self.assertEqual(self.report(self.row("load.speed", why="x" * 601))["refused"][0]["detail"],
                         "why takes 1 to 600 characters.")


if __name__ == "__main__":
    unittest.main()
