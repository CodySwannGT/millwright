"""One agent examines a whole project and hands back one report. Offline, synthetic projects."""
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_control import repo
import test_guardrail_answers as shared
from test_guardrail_answers import ROOT, WORKFLOW, core

sys.path.insert(0, str(ROOT / "engine"))
try:
    import guardrail_look
    import intake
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
        self.given = self.c.call("guardrail.look", dict(dict(project="p", output=str(self.root / name)), **extra))
        self.folder = Path(self.given["output"])
        return json.loads((self.folder / "questions.json").read_text())

    def report(self, *rows, raw=None, look=None):
        path = self.folder / "report.json"
        path.write_text(json.dumps(dict(look=look or self.given["look"], answers=rows)) if raw is None else raw)
        return self.c.call("guardrail.record", dict(project="p", report=str(path)))

    def row(self, question="security.attack", state="covered", **extra):
        evidence = [dict(kind="source", repo="src", path="scan.yml", line=2)] if state in ("covered", "partial") else []
        return {**dict(question=question, state=state, why="The staging site is scanned", evidence=evidence), **extra}

    def refused(self, *rows):
        return {r["question"]: r["code"] for r in self.report(*rows)["refused"]}

    def test_an_agent_gets_every_question_and_the_source_and_nothing_private(self):
        self.commit(**{".env": "MODE=test\n"})
        asked = self.look()
        self.assertEqual(asked["look"], self.given["look"])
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

    def test_the_instructions_name_only_questions_that_exist(self):
        named = {name for name in re.findall(r"`([a-z]+\.[a-z][a-z-]*)`", guardrail_look.GUIDE)
                 if name.partition(".")[0] in shared.AREAS}
        self.assertLessEqual({"secrets.cared-for", "shipping.keeps-up", "shipping.acted-on"}, named)
        self.assertLessEqual(named, set(shared.QUESTIONS))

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

    def test_a_repository_that_joined_later_gets_every_answer_another_look(self):
        self.look()
        self.report(self.row(), self.row("behavior.pieces", "not_needed"), self.row("running.alarms", "missing", importance="low"),
                    self.row("running.recovery", "unknown", ask_client="Has anyone restored a backup?"))
        self.c.call("guardrail.correct", dict(project="p", question="behavior.pieces", state="not_needed", expected=1,
                                              said="It is one page"))
        self.look("since")
        self.report(self.row("behavior.pieces", "not_needed"))
        names = ["behavior.pieces", "running.alarms", "running.recovery", "security.attack"]
        self.assertEqual(self.steps("recheck"), [])
        repo(self.root / "lab", {"scan.yml": "on: nothing\n"})
        asked = dict(project="p", expected=self.project()["rev"], name="lab", path=str(self.root / "lab"))
        shown = self.c.call("project.extend", asked)
        self.assertEqual((shown["answers"], "Every readiness answer needs another look" in shown["effect"]), (4, True))
        self.c.call("project.extend", dict(asked, approve=shown["approve"]))
        self.assertEqual(sorted(self.steps("recheck")), names)
        found = {name: self.question(name) for name in names}
        self.assertEqual({q["reason"] for name, q in found.items() if name != "behavior.pieces"}, {"new_repository"})
        # It is covered in the repository that somebody looked at. About the other one nobody knows yet.
        self.assertEqual([found[name]["state"] for name in names], ["not_needed", "missing", "unknown", "partial"])
        self.assertEqual(found["behavior.pieces"]["said"]["standing"], "agrees")
        given = {q["id"]: q for q in self.look("again")["questions"]}
        self.assertEqual(given["security.attack"]["reason"], "new_repository")
        self.assertEqual((self.folder / "source/lab/scan.yml").read_text(), "on: nothing\n")
        self.report(self.row(), self.row("behavior.pieces", "not_needed"), self.row("running.alarms", "missing", importance="low"))
        self.assertEqual(self.steps("recheck"), ["running.recovery"])
        self.assertEqual((self.question("security.attack")["state"], self.question("security.attack")["reason"]), ("covered", "recorded"))

    def test_an_agent_that_was_looking_meanwhile_said_nothing_about_a_repository_that_joined(self):
        self.look()
        self.assertEqual([x.name for x in (self.folder / "source").iterdir()], ["src"])
        repo(self.root / "lab", {"scan.yml": "on: nothing\n"})
        asked = dict(project="p", expected=self.project()["rev"], name="lab", path=str(self.root / "lab"))
        self.c.call("project.extend", dict(asked, approve=self.c.call("project.extend", asked)["approve"]))
        self.assertEqual(self.report(self.row(), self.row("behavior.pieces", "not_needed"))["refused"], [])
        found = [self.question(name) for name in ("security.attack", "behavior.pieces")]
        self.assertEqual([(q["state"], q["reason"]) for q in found], [("partial", "new_repository"), ("not_needed", "new_repository")])
        self.assertEqual(sorted(self.steps("recheck")), ["behavior.pieces", "security.attack"])
        self.look("again")
        self.report(self.row(), self.row("behavior.pieces", "not_needed"))
        self.assertEqual((self.steps("recheck"), self.question("security.attack")["state"]), ([], "covered"))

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

    def test_a_line_with_fewer_copies_left_has_to_be_read_again(self):
        twice = "scan:\n  - run: scan_all\n  - run: other\n  - run: scan_all\n"
        self.commit(**{"scan.yml": twice})
        self.look()
        self.commit(**{"scan.yml": "scan:\n  - run: other\n  - run: scan_all\n"})
        self.assertEqual(self.refused(self.row()), {"security.attack": "stale_source"})

    def test_a_replacement_cannot_hide_an_answer_given_during_the_look(self):
        self.look()
        self.answer("security.attack", "missing")
        new = self.row("security.pentest", ask="Did a firm try to get in?", replaces="security.attack")
        self.assertEqual(self.refused(new), {"security.pentest": "stale_revision"})
        self.assertEqual(self.question("security.attack")["state"], "missing")
        # An answer from this same report is no surprise to its author.
        self.look("second", all=True)
        result = self.report(self.row(state="missing"), new)
        self.assertEqual([r["question"] for r in result["recorded"]], ["security.attack", "security.pentest"])

    def test_the_reply_can_be_read_whatever_the_report_held(self):
        self.look()
        odd = "\ud800"
        result = self.report(self.row(), self.row(odd), self.row("load.speed", why=odd, evidence=[]))
        json.dumps(result, ensure_ascii=False).encode()
        self.assertEqual(([r["question"] for r in result["recorded"]], [r["question"] for r in result["refused"]]),
                         (["security.attack"], ["?", "load.speed"]))

    def test_a_repository_that_cannot_be_read_to_the_end_is_left_out_whole(self):
        def fail(p, repo, revision, folder):
            (folder / "first.txt").write_text("only half")
            raise core.Error("source_unavailable")

        web = self.root / "web"
        repo(web, {"readme.txt": "Hello\n"})
        self.c.call("project.adopt", dict(id="m", repos={"src": str(self.src), "web": str(web)}, policy={}))
        real = intake._export

        def export(p, name, *rest):
            return [*(fail if name == "web" else real)(p, name, *rest), *(f"{n:02}.png" for n in range(30))]

        with patch.object(intake, "_export", export):
            asked = self.look(project="m")
        self.assertEqual(asked["unread_repositories"], dict(web="source_unavailable"))
        self.assertEqual((asked["left_out"]["src"]["count"] >= 30, len(asked["left_out"]["src"]["names"])), (True, 20))  # Enough for these questions.
        self.assertEqual(sorted(x.name for x in (self.folder / "source").iterdir()), ["src"])
        guide = (self.folder / "README.md").read_text()
        self.assertTrue("`unread_repositories`" in guide and "`left_out`" in guide)

    def test_places_that_can_never_be_evidence_are_not_read(self):
        self.look()
        self.commit(**{"notes.md": "Moved on.\n"})
        wrong = "..", ".git/config", ".env", "/etc/hosts"
        bad = [dict(kind="source", repo="src", path=path, line=1) for path in wrong]
        many = [dict(kind="source", repo="src", path=f"f{n}.txt", line=1) for n in range(9)]
        with patch.object(shared.answers, "_lines", wraps=shared.answers._lines) as read:
            result = self.report(self.row("load.speed", evidence=bad), self.row("load.capacity", evidence=many),
                                 self.row())
        self.assertEqual([r["question"] for r in result["recorded"]], ["security.attack"])
        self.assertEqual({path for call in read.call_args_list for _, path in call.args[2]}, {"scan.yml"})

    def test_a_refusal_says_what_to_change(self):
        self.look()
        now = core.now()
        run = dict(kind="run", ref="https://ci.example.com/runs/7", at=now - 60, until=now + 60, caught="nothing")
        result = self.report(
            self.row("load.speed", evidence=[dict(run, ref=run["ref"] + "?tab=1")]),
            self.row("load.capacity", evidence=[dict(run, at=now - 401 * shared.DAY)]),
            self.row("security.staff", ask="Can they still get in?", replaces="load.speed"))
        self.assertEqual([r["code"] for r in result["refused"]],
                         ["invalid_evidence", "invalid_evidence_dates", "invalid_replacement"])
        self.assertTrue(all(r["detail"] for r in result["refused"]))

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
                           ("invalid_report", lambda: self.report(raw=json.dumps([self.row()]))),
                           ("invalid_report", lambda: self.report())):
            with self.assertRaises(core.Error) as caught:
                call()
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.c.all("guardrail_answer"), [])

    def test_two_answers_to_one_question_are_both_refused(self):
        self.look()
        self.assertEqual(self.refused(self.row(), self.row(state="missing")), {"security.attack": "answered_twice"})
        self.assertEqual(self.question("security.attack")["revision"], 0)

    def test_a_report_says_when_each_safeguard_runs(self):
        self.look()
        for name in shared.MOMENTS:
            self.assertIn(f"`{name}` (", (self.folder / "README.md").read_text())
        hook = dict(kind="source", repo="src", path="notes.md", line=1,
                    runs=dict(when=["push"], stops=True, skippable=True))
        flow = dict(kind="source", repo="src", path="scan.yml", line=2,
                    runs=dict(when=["schedule", "pull_request"], stops=False, every_days=1))
        self.assertEqual(self.refused(self.row(evidence=[flow, hook]),
                                      self.row("load.speed", evidence=[dict(hook, runs=dict(when=["often"]))])),
                         {"load.speed": "invalid_runs"})
        found = self.question("security.attack")
        self.assertEqual(found["when"], ["push", "pull_request", "schedule"])
        self.assertEqual([row["runs"] for row in found["evidence"]], [flow["runs"], hook["runs"]])
        # The next agent sees it, and a line that is gone no longer says when anything runs.
        self.commit(**{"notes.md": "Nothing about scanning here.\n"})
        self.assertEqual(self.question("security.attack")["when"], ["pull_request", "schedule"])
        shown = next(q for q in self.look("again")["questions"] if q["id"] == "security.attack")
        self.assertEqual(shown["evidence"][0]["runs"], flow["runs"])

    def test_when_a_result_that_is_already_listed_comes_from_can_be_added(self):
        self.answer("security.attack", evidence=[self.ran()])
        self.assertEqual(self.question("security.attack")["when"], [])
        ref, runs = self.ran()["ref"], dict(when=["schedule"], every_days=365)
        self.look(all=True)
        self.assertEqual(self.refused(self.row(evidence=[dict(kind="run", ref=ref, runs=runs)])), {})
        found = self.question("security.attack")
        self.assertEqual((found["when"], found["seen_working"], found["evidence"][0]["runs"]),
                         (["schedule"], True, runs))
        self.look("again", all=True)
        self.assertEqual(self.refused(self.row(evidence=[dict(kind="run", ref=ref)])), {})
        self.assertEqual(self.question("security.attack")["when"], ["schedule"])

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
