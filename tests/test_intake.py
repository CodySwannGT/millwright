"""Prepare a project for agents new to it. Offline, in process, synthetic projects."""
import csv
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import Factory, ROOT
from test_control import git, repo
import test_assurance

sys.path.insert(0, str(ROOT / "engine"))
try:
    import core
    import guardrail_answers
    import intake
    import intake_words
    import knowledge
    from operations import INTAKE
finally:
    sys.path.pop(0)

DAY = 86400
RULE = "# Medicaid patients are never charged a no-show fee.\n"


class Case(test_assurance.Case):
    """A clinic with six finished changes. Each one is work a new session can try again."""

    template = None

    def setUp(self):
        super().setUp()
        if not Case.template:
            Case.template = self.build()
        saved, self.done = Case.template[0], list(Case.template[1])
        shutil.rmtree(self.src)
        shutil.copytree(saved.name, self.src)
        self.adopt()
        self.packets = 0

    def build(self):
        done = []
        (self.src / "docs").mkdir()
        for no in range(6):
            (self.src / f"part{no}.py").write_text(f"def part{no}():\n    return {no}\n")
            (self.src / "fees.py").write_text(RULE + f"FEE = {20 + no}\n")
            git(self.src, "add", ".")
            git(self.src, "commit", "-qm", f"Add part {no}")
            done.append(git(self.src, "rev-parse", "HEAD"))
        saved = tempfile.TemporaryDirectory()
        shutil.copytree(self.src, saved.name, dirs_exist_ok=True)
        return saved, done

    def call(self, op, **a):
        return self.c.call("intake." + op, a)

    def status(self):
        return self.call("status", project="p")

    def steps(self, view=None):
        return [row["do"] for row in (view or self.status())["next"]]

    def tasks(self, *numbers, session="picker", **changes):
        rows = [dict(dict(id=f"t{no}", repo="src", done=self.done[no], ask=f"Add part {no}."), **changes)
                for no in numbers]
        return self.call("tasks", project="p", session=session, tasks=rows,
                         expected=self.c.get("intake", "p", {}).get("rev", 0))

    def out(self):
        self.packets += 1
        return str(self.root / f"packet{self.packets}")

    def begin(self, session):
        return self.call("begin", project="p", session=session, output=self.out())

    def tried(self, session):
        while True:
            r = self.attempt(self.begin(session))
            if not r["tasks_left"]:
                return r

    def attempt(self, r, **changes):
        return self.call("attempt", **dict(dict(round=r["id"], expected=r["rev"], task=r["task"], summary="Added it.",
                                                guesses=[]), **changes))

    def assigned(self, r):
        return self.c.need("intake_round", r["id"])["tasks"]

    def graded(self, session, wrong=(), result="done", grader="grader"):
        r = self.tried(session)
        rows = [dict(task=t, result=result, wrong=list(wrong)) for t in self.assigned(r)]
        return self.call("grade", round=r["id"], expected=r["rev"], session=grader, results=rows)

    def round(self, session, wrong=(), result="done", files=(), questions=(), ready=True):
        r = self.graded(session, wrong, result)
        return self.call("finish", round=r["id"], expected=r["rev"], ready=ready, files=list(files),
                         questions=list(questions))

    def page(self, text="Medicaid patients never pay a no-show fee. It is a compliance rule.\n", path="docs/rules.md",
             sources=None, **changes):
        return dict(dict(repo="src", path=path, text=text, why="Says why the fee is waived",
                         sources=[dict(kind="source", repo="src", path="fees.py", line=1)] if sources is None else sources),
                    **changes)

    def more(self, **files):
        """Finish one more change and offer it as a task."""
        self.commit(**files)
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.tasks(len(self.done) - 1)
        return self.done[-1]

    def ask(self, id="waiver", importance="high", **changes):
        return dict(dict(id=id, ask="Does the waiver cover pending Medicaid too?", importance=importance,
                         matters="Someone could be charged unlawfully", guess="Yes", looked="fees.py"), **changes)

    def reply(self, id="waiver", text="Yes, pending too", by="Clinic manager", **changes):
        q = self.c.need("intake_question", intake._key("p", id))
        row = dict(id=id, version=q["version"], by=by, **(dict(answer=text) if text else {}))
        return self.call("answer", project="p", answers=[dict(row, **changes)])


FAKE = "hunter" + "22"  # Not a credential. Built from parts so scanners do not mistake the tests for a leak.
WRONG = [dict(guess="Everyone pays the fee", truth="Medicaid patients never do")]


class Stopping(Case):
    def test_two_clean_fresh_rounds_finish_intake(self):
        self.tasks(0, 1, 2, 3)
        self.assertEqual(self.status()["state"], "not_started")
        self.assertEqual(self.steps(), ["round"])
        view = self.round("s1")
        self.assertEqual((view["state"], view["clean_rounds"]), ("in_progress", 1))
        view = self.round("s2")
        self.assertEqual((view["state"], view["clean_rounds"], view["next"]), ("ready", 2, []))

    def test_claiming_to_be_ready_counts_for_nothing(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", WRONG, ready=True)
        view = self.round("s2", result="failed", ready=True)
        self.assertEqual((view["state"], view["clean_rounds"]), ("in_progress", 0))
        self.assertEqual([r["claimed_ready"] for r in view["rounds"]], [True, True])

    def test_modest_session_does_not_hold_back_evidence(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", ready=False)
        self.assertEqual(self.round("s2", ready=False)["state"], "ready")

    def test_one_wrong_guess_restarts_the_count(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1")
        self.assertEqual(self.round("s2", WRONG)["clean_rounds"], 0)
        view = self.round("s3")
        self.assertEqual((view["state"], view["clean_rounds"]), ("in_progress", 1))
        self.assertEqual(self.steps(view), ["tasks"])

    def test_wrong_guess_after_ready_reopens_intake(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1"), self.round("s2")
        self.assertEqual(self.round("s3", WRONG)["state"], "in_progress")

    def test_walking_away_cannot_hide_a_wrong_guess(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1")
        r = self.graded("s2", WRONG)
        self.call("finish", round=r["id"], expected=r["rev"], abandoned="Session ended")
        self.assertEqual(self.status()["clean_rounds"], 0)

    def test_lost_session_does_not_use_up_its_tasks(self):
        self.tasks(0, 1)
        r = self.begin("s1")
        self.call("finish", round=r["id"], expected=r["rev"], abandoned="Session crashed")
        view = self.status()
        self.assertEqual((view["tasks"]["untried"], view["rounds"][0]["state"]), (2, "abandoned"))
        self.assertEqual(self.assigned(self.begin("s2")), ["t0", "t1"])

    def test_important_open_question_blocks_and_a_minor_one_does_not(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", questions=[self.ask("minor", "low")])
        view = self.round("s2", questions=[self.ask()])
        self.assertEqual((view["state"], view["clean_rounds"], self.steps(view)[0]), ("in_progress", 2, "answer"))
        self.assertEqual(view["next"][0]["questions"], ["waiver"])
        self.reply(text="Nobody knows.")
        view = self.status()
        self.assertEqual((view["state"], view["questions"]["nobody_knows"], view["questions"]["open"]), ("ready", 1, 1))
        self.assertIn("waiver", [q["key"] for q in view["questions"]["list"]])

    def test_important_answer_must_reach_a_new_session(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1"), self.round("s2", questions=[self.ask()])
        self.reply()
        view = self.status()
        self.assertEqual((view["state"], self.steps(view)), ("in_progress", ["round"]))
        self.assertEqual(view["next"][0]["why"], intake_words.STEPS["ingest"])
        self.assertEqual(self.round("s3")["state"], "ready")

    def test_asking_again_cannot_hide_an_important_answer(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1"), self.round("s2", questions=[self.ask()])
        r = self.begin("s3")
        self.reply(text="No, never")
        self.attempt(r), self.attempt(self.begin("s3"))
        r = self.c.all("intake_round")[-1]
        r = self.call("grade", round=r["id"], expected=r["rev"], session="grader",
                      results=[dict(task=t, result="done", wrong=[]) for t in r["tasks"]])
        view = self.call("finish", round=r["id"], expected=r["rev"], ready=True, questions=[self.ask(reopen="Legal may know")])
        self.assertEqual((view["state"], self.steps(view)), ("in_progress", ["tasks"]))

    def test_important_answer_changed_after_asking_again_needs_a_new_session(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1", questions=[self.ask()])
        self.reply(text="Yes")
        self.round("s2")
        self.assertEqual(self.round("s3", questions=[self.ask(reopen="The code disagrees")])["state"], "ready")
        self.reply(text="No, never")
        self.assertEqual(self.status()["state"], "in_progress")

    def test_ungraded_work_stops_the_count(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1")
        r = self.tried("s2")
        self.assertEqual(self.status()["clean_rounds"], 1)
        self.call("finish", round=r["id"], expected=r["rev"], abandoned="Session ended")
        self.assertEqual(self.status()["clean_rounds"], 0)
        self.assertEqual(self.round("s3")["state"], "in_progress")

    def test_only_a_person_can_say_an_important_question_matters_less(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", questions=[self.ask()])
        view = self.round("s2", questions=[self.ask(importance="low")])
        self.assertEqual((view["state"], view["questions"]["list"][0]["importance"]), ("in_progress", "high"))
        self.reply(text=None, importance="low")
        self.assertEqual(self.status()["state"], "ready")

    def test_important_question_is_withdrawn_only_with_evidence(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1", questions=[self.ask()])
        view = self.round("s2", questions=[dict(id="waiver", withdraw="Looks fine")])
        self.assertEqual((view["set_aside"], view["state"]), ([dict(id="waiver", why="source_required")], "in_progress"))
        row = dict(id="waiver", withdraw="The code says so", sources=[dict(kind="source", repo="src", path="fees.py", line=1)])
        view = self.round("s3", questions=[row])
        self.assertEqual((view["state"], view["set_aside"]), ("ready", []))
        q = view["questions"]["list"][0]
        self.assertEqual((q["state"], q["why"], q["settled"][0]["path"]), ("withdrawn", "The code says so", "fees.py"))

    def test_question_a_person_rated_is_theirs_to_close(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", questions=[self.ask()])
        self.assertEqual(self.reply(text=None, importance="high")["recorded"], ["waiver"])
        self.assertEqual(self.reply(text=None, importance="high")["recorded"], [])
        row = dict(id="waiver", withdraw="Settled", sources=[dict(kind="source", repo="src", path="fees.py", line=1)])
        view = self.round("s2", questions=[row])
        self.assertEqual((view["set_aside"], view["state"]), ([dict(id="waiver", why="person_decides")], "in_progress"))

        # Answering it once does not hand that decision to a session either.
        self.reply(text="Yes")
        self.more(a="1"), self.more(b="1")
        self.round("s3", questions=[self.ask(reopen="The law changed")])
        self.assertEqual(self.status()["state"], "ready")
        self.reply(text=None, importance="high")
        self.more(c="1"), self.more(d="1")
        view = self.round("s4", questions=[row])
        self.assertEqual((view["set_aside"], view["state"]), ([dict(id="waiver", why="person_decides")], "in_progress"))

    def test_link_alone_does_not_settle_an_important_question(self):
        self.tasks(0, 1)
        row = dict(id="waiver", withdraw="Fine", sources=[dict(kind="link", ref="https://example.com/x")])
        self.round("s1", questions=[self.ask()])
        self.more(a="1"), self.more(b="1")
        self.assertEqual(self.round("s2", questions=[row])["set_aside"], [dict(id="waiver", why="source_required")])

    def test_old_result_asks_for_a_fresh_look(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1"), self.round("s2")
        with patch.object(intake, "now", return_value=core.now() + intake.AGE + DAY):
            view = self.status()
            self.assertEqual((view["state"], self.steps(view)), ("recheck", ["round"]))
            self.assertIsNone(intake.ready(self.c, self.project()))


class Freshness(Case):
    def test_session_is_new_only_once(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1")
        for session in ("s1", "picker", "grader"):
            with self.subTest(session), self.code("session_already_used"):
                self.begin(session)
        with self.code("session_already_used"):
            self.tasks(4, session="s1")

    def test_nobody_grades_a_project_they_wrote_context_for(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1")
        r = self.tried("s2")
        rows = [dict(task=t, result="done", wrong=[]) for t in self.assigned(r)]
        for session in ("s1", "s2"):
            with self.subTest(session), self.code("own_work"):
                self.call("grade", round=r["id"], expected=r["rev"], session=session, results=rows)

    def test_every_round_gets_work_nobody_has_tried(self):
        self.tasks(0, 1, 2, 3, 4)
        self.assertEqual(self.assigned(self.begin("s1")), ["t0", "t1"])
        r = self.c.all("intake_round")[0]
        self.call("finish", round=r["id"], expected=r["rev"], abandoned="Restart")
        self.round("s2"), self.round("s3")
        self.assertEqual([r["tasks"] for r in self.c.all("intake_round")][1:], [["t0", "t1"], ["t2", "t3"]])
        # One task is too little to call a round clean.
        with self.code("tasks_required"):
            self.begin("s4")

    def test_work_finished_after_the_pages_is_preferred_and_counted(self):
        self.tasks(0, 1, 2, 3)
        self.assertEqual(self.round("s1")["rounds"][-1]["new_work"], 2)
        for no in (6, 7):
            self.commit(**{f"part{no}.py": f"x = {no}\n"})
            self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.tasks(7)
        view = self.round("s2")
        self.assertEqual(self.c.all("intake_round")[-1]["tasks"], ["t2", "t7"])
        self.assertEqual((view["state"], view["rounds"][-1]["new_work"]), ("ready", 1))

    def test_a_repository_that_joined_later_is_untested_ground(self):
        self.tasks(0, 1, 2, 3, 4)
        self.round("s1")
        view = self.round("s2")
        self.assertEqual((view["state"], view["clean_rounds"], view["untested_repositories"]), ("ready", 2, []))
        other = self.root / "lab"
        # All of it is older than the sessions before. None of them could read it.
        self.enterContext(patch.dict(os.environ, GIT_COMMITTER_DATE="2020-01-01T00:00:00Z"))
        repo(other, {"tests.csv": "blood,12\n"})
        for no in range(4):
            (other / f"kit{no}.csv").write_text(f"{no}\n")
            git(other, "add", ".")
            git(other, "commit", "-qm", f"Add kit {no}")
            self.done.append(git(other, "rev-parse", "HEAD"))
        asked = dict(project="p", expected=self.project()["rev"], name="lab", path=str(other))
        self.c.call("project.extend", dict(asked, approve=self.c.call("project.extend", asked)["approve"]))
        view = self.status()
        self.assertEqual((view["state"], view["clean_rounds"], view["untested_repositories"]), ("recheck", 0, ["lab"]))
        self.assertIsNone(intake.ready(self.c, self.project()))
        step = next(row for row in view["next"] if row["do"] == "tasks")
        self.assertEqual((step["repositories"], step["count"]), (["lab"], 3))
        self.assertIn("no session has worked in", step["why"])
        # It has not been read by anybody, so all of its work counts as new.
        self.tasks(6, 7, repo="lab")
        view = self.round("s3")
        self.assertEqual((view["clean_rounds"], view["untested_repositories"], view["rounds"][-1]["new_work"]), (1, [], 2))
        self.assertEqual(view["state"], "recheck")
        self.tasks(8, repo="lab")
        self.assertEqual(self.round("s4")["state"], "ready")
        self.assertIsNotNone(intake.ready(self.c, self.project()))

    def test_work_that_waited_on_another_branch_is_not_new(self):
        git(self.src, "checkout", "-qb", "side")
        with patch.dict("os.environ", GIT_COMMITTER_DATE="2020-01-01T00:00:00Z"):
            self.commit(late="1")
        side = git(self.src, "rev-parse", "HEAD")
        git(self.src, "checkout", "-q", "main")
        self.tasks(0, 1, 2)
        self.round("s1")
        git(self.src, "merge", "-q", "--no-ff", "-m", "Merge late", "side")
        self.refresh()
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.tasks(6)
        self.assertEqual(self.begin("s2")["new_work"], 0)
        with self.code("duplicate_task"):
            self.done.append(side)
            self.tasks(7)

    def test_steps_cannot_be_skipped(self):
        self.tasks(0, 1)
        r = self.begin("s1")
        with self.code("attempts_first"):
            self.call("compare", round=r["id"], output=self.out())
        for op in ("grade", "repair"):
            with self.subTest(op), self.code("wrong_step"):
                self.call(op, round=r["id"], **(dict(output=self.out()) if op == "repair" else dict(
                    expected=r["rev"], session="grader", results=[])))
        with self.code("wrong_step"):
            self.call("finish", round=r["id"], expected=r["rev"], ready=True)
        with self.code("round_in_progress"):
            self.begin("s2")

    def test_attempts_and_grades_cover_every_task(self):
        self.tasks(0, 1)
        r = self.begin("s1")
        for task in ("t1", "other", ["t0"]):
            with self.subTest(task=task), self.code("wrong_task"):
                self.attempt(r, task=task)
        r = self.attempt(r)
        self.assertEqual((r["state"], r["tasks_left"], self.steps()[0]), ("trying", 1, "next"))
        r = self.attempt(self.begin("s1"))
        self.assertEqual((r["state"], r["tasks_left"]), ("tried", 0))
        one = dict(task="t0", result="done", wrong=[])
        for rows in ([one], [one, one], [one, dict(one, task="other")], [one, dict(one, task=["t1"])]):
            with self.subTest(rows=rows), self.code("every_task_once"):
                self.call("grade", round=r["id"], expected=r["rev"], session="grader", results=rows)

    def test_lost_packet_can_be_written_again(self):
        self.tasks(0, 1)
        first = self.begin("s1")
        again = self.begin("s1")
        self.assertEqual((first["id"], first["rev"]), (again["id"], again["rev"]))
        self.assertNotEqual(first["output"], again["output"])
        self.assertEqual((Path(first["output"]) / "README.md").read_text(), (Path(again["output"]) / "README.md").read_text())


class Packet(Case):
    def files(self, r):
        root = Path(r["output"])
        return {str(f.relative_to(root)): f.read_text() for f in root.rglob("*") if f.is_file()}

    def dropped(self, before):
        """People land the page reworded, then take it back. Nobody may be tested on it, settled or not."""
        if before:
            self.commit(**{"docs/rules.md": before})
        self.tasks(0, 1)
        self.round("s1", files=[self.page()])
        self.commit(**{"docs/rules.md": "Medicaid patients do not pay a no-show fee.\n"})
        if before:
            self.commit(**{"docs/rules.md": before})
        else:
            (self.src / "docs/rules.md").unlink()
            self.commit(x="1")
        for session in ("s2", "s3"):
            self.more(a=session), self.more(b=session)
            r = self.begin(session)
            self.assertEqual((r["new_work"], self.files(r).get("project/docs/rules.md")), (2, before))
            self.call("finish", round=r["id"], expected=r["rev"], abandoned="Only looking")
            if session == "s2":
                self.call("settle", project="p", files=["src/docs/rules.md"], why="The team took it back")

    def test_text_people_took_back_is_not_shown_when_it_was_sent_twice(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        first = self.page()["text"]
        second = first + "Never text a patient about a debt.\n"
        for session, text in (("s1", first), ("s2", second), ("s3", second)):
            self.round(session, files=[self.page(text)])
            self.commit(**{"docs/rules.md": text, "x": session})
        self.commit(**{"docs/rules.md": first})
        self.more(a="1"), self.more(b="1")
        r = self.begin("s4")
        self.assertEqual((r["new_work"], self.files(r)["project/docs/rules.md"]), (2, first))

    def test_page_people_removed_is_not_shown_to_a_newcomer(self):
        self.dropped(None)

    def test_page_people_put_back_is_shown_as_it_is(self):
        self.dropped("Everyone pays.\n")

    def test_session_sees_the_project_before_the_work_and_no_answer(self):
        # Chosen newest first. The newer snapshot holds the finished older task, so it has to wait.
        self.tasks(3, 2)
        for no in (2, 3):
            r = self.begin("s1")
            files = self.files(r)
            self.assertIn(f"project/part{no - 1}.py", files)
            self.assertNotIn(f"project/part{no}.py", files)
            everything = "\n".join(files.values()) + json.dumps(self.status())
            for revision in self.done:
                self.assertNotIn(revision, everything)
            self.assertFalse(any(".git/" in name for name in files))
            self.assertIn(f"Add part {no}.", files["README.md"])
            self.assertNotIn(f"Add part {5 - no}.", files["README.md"])
            self.attempt(r)

    def test_grader_sees_both_sides(self):
        self.tasks(2, 3)
        r = self.begin("s1")
        self.attempt(r, guesses=["Parts start at zero"], patch="+def part2():\n+    pass\n")
        with self.code("attempts_first"):
            self.call("compare", round=r["id"], output=self.out())
        self.attempt(self.begin("s1"))
        files = self.files(self.call("compare", round=r["id"], output=self.out()))
        row = json.loads(files["tasks.json"])[0]
        self.assertEqual((row["done"], row["base"], row["attempt"]["guesses"]),
                         (self.done[2], self.done[1], ["Parts start at zero"]))
        self.assertIn("part2", files["t2.patch"])
        self.assertIn(row["done"], git(Path(row["mirror"]), "rev-list", "main"))

    def test_repair_folder_holds_the_grade_the_pages_and_the_answers(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", WRONG, files=[self.page()], questions=[self.ask(), self.ask("later", "low")])
        self.reply()
        r = self.tried("s2")
        files = self.files(self.call("compare", round=r["id"], output=self.out()))
        self.assertIn("Yes, pending too", files["README.md"])
        self.assertEqual(files["pages/src/docs/rules.md"], self.page()["text"])
        r = self.call("grade", round=r["id"], expected=r["rev"], session="grader",
                      results=[dict(task=t, result="done", wrong=WRONG) for t in self.assigned(r)])
        files = self.files(self.call("repair", round=r["id"], output=self.out()))
        self.assertEqual(files["pages/src/docs/rules.md"], self.page()["text"])
        self.assertEqual(json.loads(files["grade.json"])[0]["wrong"], WRONG)
        guide = files["README.md"]
        self.assertIn(self.project()["mirrors"]["src"], guide)
        waiting, told = guide.index("`later`"), guide.index("`waiver`")
        self.assertLess(guide.index("not answered yet"), waiting)
        self.assertLess(guide.index("already told us"), told)
        self.assertLess(waiting, told)

    def test_session_reports_are_taken_from_its_own_file(self):
        self.tasks(0, 1, 2, 3)
        r = self.begin("s1")
        report = Path(r["output"]) / "report.json"
        good = dict(task="t0", summary="Added it.", guesses=[])
        send = lambda **a: self.call("attempt", **dict(dict(round=r["id"], expected=r["rev"], report=str(report)), **a))
        for text in ("not json", "[]", json.dumps(dict(good, round="other")), json.dumps(dict(good, session="s9"))):
            report.write_text(text)
            with self.subTest(text), self.code("invalid_report"):
                send()
        report.write_text(json.dumps(dict(good, test_run="3 passed")))
        link = self.root / "link.json"
        link.symlink_to(report)
        with self.code("invalid_report"):
            send(report=str(link))
        with self.code("absolute_file_required"):
            send(report="report.json")
        r1 = send()
        self.assertEqual((r1["tasks_left"], r1["ignored"]), (1, ["test_run"]))
        r = self.attempt(self.begin("s1"))
        rows = [dict(task=t, result="failed", wrong=[dict(WRONG[0], evidence="fees.py")]) for t in ("t0", "t1")]
        report.write_text(json.dumps(rows))
        r = self.call("grade", round=r["id"], expected=r["rev"], session="grader", report=str(report))
        report.write_text(json.dumps(dict(ready=True, abandoned="x")))
        with self.code("invalid_report"):
            self.call("finish", round=r["id"], expected=r["rev"], report=str(report))
        report.write_text("[" * 200000)
        with self.code("invalid_report"):
            self.call("finish", round=r["id"], expected=r["rev"], report=str(report))
        source = dict(kind="source", repo="src", path="fees.py", line=1, note="The rule")
        report.write_text(json.dumps(dict(ready=True, questions=[dict(self.ask(), owner="Clinic")],
                                          files=[self.page(sources=[source])])))
        view = self.call("finish", round=r["id"], expected=r["rev"], report=str(report))
        self.assertEqual((view["clean_rounds"], view["ignored"]), (0, ["files.sources.note", "questions.owner"]))

    def test_next_session_gets_what_the_last_one_wrote_and_what_people_said(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", WRONG, files=[self.page()], questions=[self.ask()])
        self.reply()
        files = self.files(self.begin("s2"))
        self.assertIn("compliance rule", files["project/docs/rules.md"])
        self.assertIn("Yes, pending too (Clinic manager)", files["README.md"])
        self.assertIn("We had guessed: Yes", files["README.md"])

    def test_page_changed_with_the_work_does_not_give_it_away(self):
        self.tasks(0, 1, 2)
        self.round("s1", files=[self.page()])
        self.commit(**{"docs/rules.md": self.page()["text"]})
        late = {"fees.py": RULE + "FEE = 25\nLATE = 15\n", "docs/rules.md": self.page()["text"] + "Late: LATE = 15.\n"}
        self.more(**late)
        self.attempt(self.begin("s2"))
        r = self.begin("s2")
        self.assertEqual((r["task"], r["new_work"]), ("t6", 1))
        self.assertEqual(self.files(r)["project/docs/rules.md"], self.page()["text"])

    def test_page_first_landed_with_the_work_does_not_give_it_away(self):
        self.tasks(0, 1, 2)
        self.round("s1", files=[self.page()])
        self.more(**{"late.py": "LATE = 15\n", "docs/rules.md": self.page()["text"] + "Late: LATE = 15.\n"})
        self.attempt(self.begin("s2"))
        # Nobody has said yet which version is right, so the session gets neither.
        self.assertNotIn("project/docs/rules.md", self.files(self.begin("s2")))

    def test_older_work_that_landed_the_page_does_not_give_itself_away(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()])
        self.commit(**{"late.py": "LATE = 15\n", "docs/rules.md": self.page()["text"] + "Late: LATE = 15.\n"})
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.round("s2")
        self.tasks(4, 6)
        self.attempt(self.begin("s3"))
        r = self.begin("s3")
        self.assertEqual((r["task"], self.files(r).get("project/docs/rules.md")), ("t6", None))

    def test_corrected_page_about_another_repository_comes_along(self):
        web = self.root / "web"
        repo(web, {"index.js": "1\n"})
        self.c.call("project.adopt", dict(id="m", repos={"src": str(self.src), "web": str(web)}, policy={}))
        clock = iter(range(core.now() + 100, core.now() + 900, 100))

        def save(root, name, text):
            (root / name).write_text(text)
            git(root, "add", ".")
            with patch.dict("os.environ", GIT_COMMITTER_DATE=f"@{next(clock)} +0000"):
                git(root, "commit", "-qm", name)
            return git(root, "rev-parse", "HEAD")

        choose = lambda **done: self.call("tasks", project="m", session="picker", tasks=[
            dict(id=name, repo="src" if name < "u" else "web", done=oid, ask="Add it.") for name, oid in done.items()],
            expected=self.c.get("intake", "m", {}).get("rev", 0))
        begin = lambda session: self.call("begin", project="m", session=session, output=self.out())
        choose(t0=self.done[0], t1=self.done[1])
        self.attempt(begin("s1"))
        r = self.attempt(begin("s1"))
        r = self.call("grade", round=r["id"], expected=r["rev"], session="grader",
                      results=[dict(task=t, result="done", wrong=[]) for t in ("t0", "t1")])
        self.call("finish", round=r["id"], expected=r["rev"], ready=True, files=[self.page()])
        for text in (self.page()["text"], "Only active Medicaid is waived.\n"):
            save(self.src, "docs/rules.md", text)
        save(web, "start.js", "1\n")
        # The page is changed again for the work, just before the work itself lands in the other repository.
        done = dict(w1=save(web, "a.js", "a\n"))
        save(self.src, "docs/rules.md", "Only active Medicaid is waived.\nLate: LATE = 15 in web/b.js.\n")
        done["w2"] = save(web, "b.js", "LATE = 15\n")
        self.c.call("project.refresh", dict(project="m", expected=self.c.need("project", "m")["rev"]))
        choose(**done)
        for _ in range(2):
            r = begin("s2")
            self.assertEqual((r["new_work"], self.files(r)["pages/src/docs/rules.md"]),
                             (2, "Only active Medicaid is waived.\n"))
            self.attempt(r)

    def test_draft_the_team_wrote_over_reaches_the_next_repair(self):
        self.commit(**{"docs/rules.md": "Fees.\n"})
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()])
        self.call("propose", project="p", output=self.out())
        self.commit(**{"docs/rules.md": "Fees!\n"})
        view = self.status()
        self.assertEqual((view["files"]["src/docs/rules.md"]["state"], "reconcile" in self.steps(view)), ("conflict", True))
        with self.code("repository_changed"):
            self.call("propose", project="p", output=self.out())
        r = self.graded("s2")
        files = self.files(self.call("repair", round=r["id"], output=self.out()))
        self.assertEqual((files["pages/src/docs/rules.md"], files["drafts/src/docs/rules.md"]), ("Fees!\n", self.page()["text"]))
        self.assertIn("`src/docs/rules.md`", files["README.md"])

    def test_team_version_in_the_snapshot_wins_over_an_older_draft(self):
        self.tasks(0, 1, 2)
        self.round("s1", files=[self.page()])
        self.commit(**{"docs/rules.md": "Reworded in review.\n"})
        self.more(late="1")
        self.attempt(self.begin("s2"))
        self.assertEqual(self.files(self.begin("s2"))["project/docs/rules.md"], "Reworded in review.\n")

    def test_pages_about_other_repositories_come_along(self):
        web = self.root / "web"
        repo(web, {"index.js": "1\n"})
        self.c.call("project.adopt", dict(id="m", repos={"src": str(self.src), "web": str(web)}, policy={}))
        rows = [dict(id=f"t{no}", repo="src", done=self.done[no], ask="Add it.") for no in range(4)]
        self.call("tasks", project="m", session="picker", tasks=rows)
        begin = lambda session: self.call("begin", project="m", session=session, output=self.out())
        self.attempt(begin("s1"))
        r = self.attempt(begin("s1"))
        r = self.call("grade", round=r["id"], expected=r["rev"], session="grader",
                      results=[dict(task=t, result="done", wrong=[]) for t in ("t0", "t1")])
        self.call("finish", round=r["id"], expected=r["rev"], ready=True,
                  files=[self.page(repo="web", sources=[dict(kind="source", repo="src", path="fees.py", line=1)])])
        files = self.files(begin("s2"))
        self.assertEqual(files["pages/web/docs/rules.md"], self.page()["text"])
        self.assertIn("other repositories", files["README.md"])

    def test_private_files_and_links_stay_out(self):
        (self.src / ".env").write_text("SYNTHETIC=1\n")
        (self.src / "link").symlink_to("/etc/hosts")
        self.commit(**{"part6.py": "x = 6\n"})
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.commit(**{"part7.py": "x = 7\n"})
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.commit(**{"part8.py": "x = 8\n"})
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.tasks(7, 8)
        r = self.begin("s1")
        root = Path(r["output"]) / "project"
        self.assertIn("- `.env`", (root.parent / "README.md").read_text())
        self.assertEqual(r["left_out"], 2)
        self.assertTrue((root / "part6.py").exists())
        self.assertFalse((root / ".env").exists() or (root / "link").is_symlink())

    def test_file_name_this_computer_cannot_hold_does_not_stop_a_round(self):
        oid = subprocess.run(["git", "-C", str(self.src), "hash-object", "-w", "--stdin"], input=b"menu\n",
                             capture_output=True, check=True).stdout.strip()
        subprocess.run(["git", "-C", str(self.src), "update-index", "--add", "-z", "--index-info"], check=True,
                       input=b"100644 " + oid + b"\tcaf\xe9.txt\0")
        git(self.src, "commit", "-qm", "Add the menu")
        for no in (6, 7):
            (self.src / f"part{no}.py").write_text("x = 1\n")
            git(self.src, "add", f"part{no}.py"), git(self.src, "commit", "-qm", f"Add part {no}")
            self.done.append(git(self.src, "rev-parse", "HEAD"))
        git(self.src, "rm", "-q", "--cached", "caf*"), git(self.src, "commit", "-qm", "Drop the menu")
        self.refresh()
        self.tasks(6, 7)
        r = self.begin("s1")
        held = [os.fsencode(f.name) for f in (Path(r["output"]) / "project").iterdir()]
        self.assertNotIn(b"caf\xe9.txt", held)
        self.assertEqual(r["left_out"], 1)
        self.assertIn("non-UTF-8 path (hex) 636166e92e747874", (Path(r["output"]) / "README.md").read_text())

    def test_page_replaces_a_file_that_was_in_its_way(self):
        (self.src / "guide").write_text("old")
        self.commit(x="1")
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.commit(y="1")
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        self.tasks(0, 1, 6, 7)
        self.round("s1", files=[self.page(path="guide/rules.md")])
        self.attempt(self.begin("s2"))
        self.assertIn("project/guide/rules.md", self.files(self.begin("s2")))

    def test_output_is_new_private_and_outside_the_factory(self):
        self.tasks(0, 1)
        taken = self.root / "taken"
        taken.mkdir()
        for output, code in (("relative", "absolute_output_required"), (str(taken), "output_exists"),
                             (str(self.c.home / "x"), "output_inside_factory"),
                             (str(self.src / "x"), "output_inside_repository"),
                             (str(self.root / "no" / "x"), "output_folder_missing")):
            with self.subTest(output), self.code(code):
                self.call("begin", project="p", session="s1", output=output)
        self.assertEqual(list(taken.iterdir()), [])
        self.assertEqual(self.c.all("intake_round"), [])
        r = self.begin("s1")
        self.assertEqual(Path(r["output"]).stat().st_mode & 0o077, 0)

    def test_failed_packet_leaves_nothing_behind(self):
        self.tasks(0, 1)
        with patch.object(intake, "_export", side_effect=core.Error("source_budget")), self.code("source_budget"):
            self.begin("s1")
        with patch.object(intake, "_place", side_effect=OSError(28, "No space left")), self.assertRaises(OSError):
            self.begin("s1")
        self.assertFalse((self.root / "packet1").exists() or (self.root / "packet2").exists())


class Tasks(Case):
    def test_only_finished_work_on_the_branch(self):
        git(self.src, "checkout", "-qb", "side")
        self.commit(side="1")
        side = git(self.src, "rev-parse", "HEAD")
        git(self.src, "checkout", "-q", "main")
        first = git(self.src, "rev-list", "--max-parents=0", "HEAD")
        for changes, code in ((dict(done=side), "unknown_revision"), (dict(done="main"), "invalid_revision"),
                              (dict(done=first), "nothing_before_this"), (dict(repo="other"), "invalid_intake"),
                              (dict(ask=" "), "invalid_intake")):
            with self.subTest(changes), self.code(code):
                self.tasks(0, **changes)
        self.tasks(0)
        for changes in ({}, dict(id="again")):
            with self.subTest(changes), self.code("duplicate_task"):
                self.tasks(0, **changes)

    def test_task_that_cannot_be_used_is_dropped_before_anyone_tries_it(self):
        self.tasks(0, 1, 2)
        drop = lambda *names: self.call("tasks", project="p", session="picker", drop=list(names),
                                        expected=self.c.get("intake", "p")["rev"])
        self.assertEqual(drop("t0")["tasks"], dict(chosen=2, added=0, dropped=1))
        self.assertEqual(self.assigned(self.begin("s1")), ["t1", "t2"])
        for name in ("t1", "never-chosen"):
            with self.subTest(name), self.code("task_in_use"):
                drop(name)
        self.tasks(0)

    def test_same_work_counts_once(self):
        git(self.src, "checkout", "-qb", "side", "HEAD~1")
        self.commit(side="1")
        side = git(self.src, "rev-parse", "HEAD")
        git(self.src, "checkout", "-q", "main")
        git(self.src, "merge", "-q", "--no-ff", "-m", "Merge side", "side")
        merge = git(self.src, "rev-parse", "HEAD")
        git(self.src, "commit", "-q", "--allow-empty", "-m", "Trigger a build")
        self.refresh()
        self.done += [side, merge, git(self.src, "rev-parse", "HEAD")]
        self.commit(**{"rule.py": "if a:\n    b()\nc()\n"})
        for text in ("if a:\n    b()\n    c()\n", "if a:\n    b()\n  c()\n"):
            self.more(**{"rule.py": text})  # In Python an indent is a real change.
        self.tasks(6)
        for number, code in ((7, "duplicate_task"), (8, "nothing_changed")):
            with self.subTest(number), self.code(code):
                self.tasks(number)
        self.tasks(0)
        with self.code("duplicate_task"):
            self.tasks(1, id="T0")

    def test_task_too_big_to_hand_out_is_refused_when_it_is_chosen(self):
        with patch.object(intake, "SOURCE", 10), self.code("source_budget"):
            self.tasks(5)

    def test_choosing_is_bound_to_the_list_that_was_read(self):
        self.tasks(0, 2)
        self.round("s1")
        self.call("tasks", project="p", session="picker", expected=self.status()["tasks"]["rev"],
                  tasks=[dict(id="t3", repo="src", done=self.done[3], ask="x")])
        with self.code("stale_revision"):
            self.call("tasks", project="p", session="picker", tasks=[dict(id="t1", repo="src", done=self.done[1], ask="x")])


class Pages(Case):
    def finish(self, **a):
        self.tasks(0, 1, 2, 3, 4, 5)
        r = self.graded("s1", WRONG)
        return lambda **more: self.call("finish", **dict(dict(round=r["id"], expected=r["rev"], ready=False), **a, **more))

    def test_page_needs_a_source_that_holds(self):
        finish = self.finish()
        cases = [([], "source_required"), ([dict(kind="source", repo="src", path="fees.py", line=99)], "evidence_missing"),
                 ([dict(kind="answer", id="nobody-asked")], "no_such_answer"),
                 ([dict(kind="commit", repo="src", revision="0" * 40)], "unknown_revision"),
                 ([dict(kind="commit", repo=["src"], revision=self.done[0])], "invalid_source"),
                 ([dict(kind="link", ref="https://example.com/x?token=1")], "invalid_source"),
                 ([dict(kind="hunch")], "invalid_source")]
        for sources, code in cases:
            with self.subTest(sources), self.code(code):
                finish(files=[self.page(sources=sources)])
        self.assertEqual(self.c.need("intake", "p")["files"], {})
        view = finish(files=[self.page(sources=[dict(kind="commit", repo="src", revision=self.done[0]),
                                                dict(kind="link", ref="https://example.com/tickets/4")])])
        self.assertEqual(view["files"]["src/docs/rules.md"]["state"], "draft")

    def test_well_sourced_page_is_kept_and_a_refusal_says_why(self):
        self.commit(**{"rules.py": "".join(f"RULE_{no} = {no}\n" for no in range(12))})
        finish = self.finish()
        lines = [dict(kind="source", repo="src", path="rules.py", line=no + 1) for no in range(12)]
        with self.code("duplicate_source"):
            finish(files=[self.page(sources=[*lines, lines[0]])])
        with self.assertRaises(core.Error) as caught:
            finish(files=[self.page(sources=lines * 4)])
        self.assertIn("at most 40", str(caught.exception))
        finish(files=[self.page(sources=lines)])
        self.commit(**{"rules.py": "RULE_0 = 0\n"})
        self.assertEqual(len(self.status()["files"]["src/docs/rules.md"]["changed_sources"]), 11)

    def test_only_markdown_inside_the_project(self):
        finish = self.finish()
        for path, code in (("fees.py", "invalid_file"), ("../out.md", "invalid_file"), ("/abs.md", "invalid_file"),
                           ("a//b.md", "invalid_file"), (".git/x.md", "invalid_file"), ("a\\b.md", "invalid_file")):
            with self.subTest(path), self.code(code):
                finish(files=[self.page(path=path)])
        with self.code("duplicate_file"):
            finish(files=[self.page(), self.page(path="docs/RULES.md")])

    def test_ordinary_writing_is_accepted_and_hidden_characters_are_not(self):
        finish = self.finish()
        for text in ("Safe\u202eetar", "Null\0"):
            with self.subTest(text), self.code("invalid_intake"):
                finish(files=[self.page(text)])
        finish(files=[self.page("Café\u00a0rules\r\n\r\n- 👩‍⚕️ sees “walk-ins”\n")])

    def test_drafts_never_touch_the_repository(self):
        before = git(self.src, "status", "--porcelain"), git(self.src, "rev-parse", "HEAD")
        policy = self.project()["policy"]
        self.finish()(files=[self.page()], questions=[self.ask()])
        self.assertEqual((git(self.src, "status", "--porcelain"), git(self.src, "rev-parse", "HEAD")), before)
        self.assertEqual(self.project()["policy"], policy)
        self.assertEqual(self.c.all("ticket"), [])

    def test_changed_source_reopens_the_page(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1", files=[self.page()])
        self.assertEqual(self.round("s2")["state"], "ready")
        self.commit(**{"part0.py": "def part0():\n    return 9\n"})
        self.assertEqual(self.status()["state"], "ready")
        self.commit(**{"fees.py": "# Everyone pays the no-show fee.\nFEE = 30\n"})
        view = self.status()
        self.assertEqual(view["state"], "recheck")
        self.assertEqual(self.steps(view)[:2], ["correct", "round"])
        self.assertEqual(view["files"]["src/docs/rules.md"]["changed_sources"][0]["status"], "gone")

    def test_changed_answer_reopens_the_page(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", questions=[self.ask(importance="low")])
        self.reply()
        self.round("s2", files=[self.page(sources=[dict(kind="answer", id="waiver")])])
        self.assertEqual(self.status()["state"], "ready")
        self.reply(text="No, only active Medicaid")
        self.assertEqual(self.status()["files"]["src/docs/rules.md"]["changed_sources"],
                         [dict(kind="answer", id="waiver", status="changed")])

    def test_page_follows_the_repository_after_it_lands(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()])
        self.commit(**{"docs/rules.md": self.page()["text"]})
        state = lambda: self.status()["files"]["src/docs/rules.md"]["state"]
        self.assertEqual(state(), "landed")
        self.commit(**{"docs/rules.md": "The team rewrote this.\n"})
        self.assertEqual(state(), "edited")
        r = self.begin("s2")
        self.assertEqual((Path(r["output"]) / "project/docs/rules.md").read_text(), "The team rewrote this.\n")

    def test_repository_change_under_a_draft_is_not_overwritten(self):
        self.tasks(0, 1)
        self.round("s1", files=[self.page()])
        self.commit(**{"docs/rules.md": "Written by the team first.\n"})
        view = self.status()
        self.assertEqual((view["files"]["src/docs/rules.md"]["state"], "reconcile" in self.steps(view)), ("conflict", True))
        with self.code("repository_changed"):
            self.call("propose", project="p", output=self.out())

    def test_unhelpful_page_can_be_removed(self):
        self.commit(**{"docs/old.md": "Always fax the form.\n"})
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page(None, "docs/old.md", [], why="Nobody faxes anything now"), self.page()])
        self.commit(**{"part9.py": "x = 9\n"})
        self.done.append(git(self.src, "rev-parse", "HEAD"))
        out = self.call("propose", project="p", output=self.out())
        self.assertEqual((out["remove"], out["approval"]), (["src/docs/old.md"], "required"))
        self.assertEqual((Path(out["output"]) / "src/docs/rules.md").read_text(), self.page()["text"])
        self.assertFalse((Path(out["output"]) / "src/docs/old.md").exists())
        self.round("s2", files=[self.page(None)])
        self.assertNotIn("src/docs/rules.md", self.status()["files"])


    def test_change_made_while_a_session_repairs_is_not_lost(self):
        self.commit(**{"docs/rules.md": "Fees are weekly.\n"})
        finish = self.finish()
        self.commit(**{"docs/rules.md": "Fees are weekly.\nNever on Sunday.\n"})
        view = finish(files=[self.page()])
        self.assertEqual(view["files"]["src/docs/rules.md"]["state"], "conflict")

    def test_one_conflict_does_not_hold_back_the_other_pages(self):
        self.finish()(files=[self.page(), self.page(path="docs/other.md")])
        self.commit(**{"docs/rules.md": "Written by the team first.\n"})
        out = self.call("propose", project="p", output=self.out())
        self.assertEqual((list(out["files"]), out["conflicts"]), (["src/docs/other.md"], ["src/docs/rules.md"]))

    def test_review_may_change_a_page_before_it_lands(self):
        self.finish()(files=[self.page()])
        with self.code("not_in_conflict"):
            self.call("settle", project="p", files=["src/docs/rules.md"], why="x")
        self.commit(**{"docs/rules.md": "Medicaid patients never pay a no-show fee.\n"})
        view = self.status()
        self.assertEqual((view["files"]["src/docs/rules.md"]["state"], "reconcile" in self.steps(view)), ("conflict", True))
        view = self.call("settle", project="p", files=["src/docs/rules.md"], why="The review shortened it")
        self.assertEqual((view["files"]["src/docs/rules.md"]["state"], "reconcile" in self.steps(view)), ("edited", False))
        (self.src / "docs/rules.md").unlink()
        self.commit(x="1")
        self.assertEqual(self.status()["files"]["src/docs/rules.md"]["state"], "removed")

    def test_reviewed_page_that_people_remove_is_not_offered_again(self):
        self.finish()(files=[self.page()])
        self.commit(**{"docs/rules.md": "Medicaid patients do not pay a no-show fee.\n"})
        (self.src / "docs/rules.md").unlink()
        self.commit(x="1")
        self.assertEqual(self.status()["files"]["src/docs/rules.md"]["state"], "conflict")
        with self.code("repository_changed"):
            self.call("propose", project="p", output=self.out())

    def test_going_back_from_an_older_version_that_landed_is_a_decision(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()])
        self.round("s2", files=[self.page(self.page()["text"] + "Never text a patient about a debt.\n")])
        self.commit(**{"docs/rules.md": self.page()["text"]})
        self.assertEqual(self.status()["files"]["src/docs/rules.md"]["state"], "draft")
        (self.src / "docs/rules.md").unlink()
        self.commit(x="1")
        self.assertEqual((self.status()["state"], self.status()["files"]["src/docs/rules.md"]["state"]),
                         ("recheck", "conflict"))

    def test_going_back_past_the_version_a_draft_builds_on_is_a_decision(self):
        self.tasks(0, 1, 2, 3, 4, 5)
        first = self.page()["text"]
        second = first + "Never text a patient about a debt.\n"
        for session, text in (("s1", first), ("s2", second)):
            self.round(session, files=[self.page(text)])
            self.commit(**{"docs/rules.md": text})
        self.round("s3", files=[self.page(second + "Ask billing first.\n")])
        self.assertEqual(self.status()["files"]["src/docs/rules.md"]["state"], "draft")
        self.commit(**{"docs/rules.md": first})
        self.assertEqual((self.status()["state"], self.status()["files"]["src/docs/rules.md"]["state"]),
                         ("recheck", "conflict"))

    def test_settling_the_wording_does_not_clear_a_changed_rule(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()]), self.round("s2")
        self.commit(**{"fees.py": "# Everyone pays the no-show fee.\nFEE = 30\n"})
        self.commit(**{"docs/rules.md": "Medicaid patients do not pay a no-show fee.\n"})
        settle = dict(project="p", files=["src/docs/rules.md"], why="Reworded in review")
        with self.code("source_changed"):
            self.call("settle", **settle)
        self.assertEqual(self.status()["state"], "recheck")
        view = self.call("settle", **settle, checked=True)
        self.assertEqual((view["state"], view["files"]["src/docs/rules.md"]["settled"]["why"], view["untested_pages"]),
                         ("ready", "Reworded in review", ["src/docs/rules.md"]))

    def test_newer_draft_survives_when_an_older_one_lands(self):
        self.tasks(0, 1, 2, 3)
        newer = self.page()["text"] + "Never text a patient about a debt.\n"
        self.round("s1", files=[self.page()]), self.round("s2", files=[self.page(newer)])
        self.commit(**{"docs/rules.md": self.page()["text"]})
        view = self.status()
        self.assertEqual((view["state"], self.steps(view)), ("ready", ["propose"]))
        out = self.call("propose", project="p", output=self.out())
        self.assertEqual((Path(out["output"]) / "src/docs/rules.md").read_text(), newer)
        self.more(a="1"), self.more(b="1")
        r = self.begin("s3")
        self.assertEqual((Path(r["output"]) / "project/docs/rules.md").read_text(), newer)

    def test_same_page_sent_twice_still_belongs_to_the_team_after_it_lands(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()])
        self.commit(**{"docs/rules.md": self.page()["text"]})
        self.round("s2", files=[self.page()])
        self.commit(**{"docs/rules.md": self.page()["text"] + "Ask billing first.\n"})
        self.assertEqual((self.status()["state"], self.steps()), ("ready", []))

    def test_page_people_removed_stays_removed(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()]), self.round("s2")
        self.commit(**{"docs/rules.md": self.page()["text"]})
        (self.src / "docs/rules.md").unlink()
        self.commit(**{"fees.py": "# Everyone pays now.\nFEE = 1\n"})
        view = self.status()
        self.assertEqual((view["files"]["src/docs/rules.md"]["state"], view["state"], view["next"]), ("removed", "ready", []))

    def test_page_that_cites_another_written_page_follows_it(self):
        policy = "Medicaid patients never pay a no-show fee.\nAsk billing.\n"
        self.commit(**{"docs/policy.md": policy})
        self.tasks(0, 1, 2, 3)
        cited = self.page(sources=[dict(kind="source", repo="src", path="docs/policy.md", line=1)])
        more = self.page(policy + "Refunds take five days.\n", path="docs/policy.md")
        self.round("s1", files=[cited, more]), self.round("s2")
        self.commit(**{"docs/rules.md": cited["text"], "docs/policy.md": more["text"]})
        self.assertEqual(self.status()["state"], "ready")
        self.commit(**{"docs/policy.md": "Everyone pays the no-show fee.\nAsk billing.\n"})
        view = self.status()
        self.assertEqual((view["state"], view["files"]["src/docs/rules.md"]["changed_sources"][0]["status"]), ("recheck", "gone"))

    def went_back(self, first, second):
        rule = "Medicaid patients never pay a no-show fee.\nAsk billing.\n"
        self.tasks(0, 1, 2, 3, 4, 5)
        self.round("s1", files=[self.page(first, path="docs/policy.md")])
        self.commit(**{"docs/policy.md": first})
        self.round("s2", files=[self.page(rule, path="docs/policy.md")] if second else [])
        self.commit(**{"docs/policy.md": rule})
        self.round("s3", files=[self.page(sources=[dict(kind="source", repo="src", path="docs/policy.md", line=1)])])
        self.assertEqual(self.status()["state"], "ready")
        self.commit(**{"docs/policy.md": first})
        self.assertEqual((self.status()["state"], self.steps()[0]), ("recheck", "correct"))

    def test_taking_back_a_rule_the_team_added_is_noticed(self):
        self.went_back("Ask billing.\n", False)

    def test_going_back_to_an_older_rule_intake_wrote_is_noticed(self):
        self.went_back("Everyone pays, Medicaid included.\nAsk billing.\n", True)

    def test_source_can_be_in_any_script(self):
        self.commit(**{"docs/policy.md": "メディケイドの患者には無断キャンセル料を請求しない。\n"})
        self.tasks(0, 1)
        self.round("s1", files=[self.page(sources=[dict(kind="source", repo="src", path="docs/policy.md", line=1)])])
        self.assertEqual(self.status()["files"]["src/docs/rules.md"]["changed_sources"], [])

    def test_reversed_rule_is_noticed_even_after_intake_reworded_it(self):
        self.commit(**{"docs/policy.md": "Medicaid patients never pay a no-show fee.\nAsk billing.\n"})
        self.tasks(0, 1, 2, 3)
        cited = self.page(sources=[dict(kind="source", repo="src", path="docs/policy.md", line=1)])
        reworded = self.page("People on Medicaid are never charged for a missed visit.\nAsk billing.\n", path="docs/policy.md")
        self.round("s1", files=[cited, reworded]), self.round("s2")
        self.commit(**{"docs/rules.md": cited["text"], "docs/policy.md": reworded["text"]})
        self.assertEqual(self.status()["state"], "ready")
        self.commit(**{"docs/policy.md": "Everyone pays for a missed visit, Medicaid included.\nAsk billing.\n"})
        self.assertEqual((self.status()["state"], self.steps()[0]), ("recheck", "correct"))

    def test_landing_what_was_proposed_is_not_news(self):
        self.commit(**{"docs/old.md": "Medicaid is free.\nFax the form.\n"})
        self.tasks(0, 1, 2, 3)
        cited = [dict(kind="source", repo="src", path="docs/old.md", line=1)]
        self.round("s1", files=[self.page(sources=cited), self.page(None, "docs/old.md", [], why="Now in the rules page")])
        self.assertEqual(self.round("s2")["state"], "ready")
        self.call("propose", project="p", output=self.out())
        (self.src / "docs/old.md").unlink()
        self.commit(**{"docs/rules.md": self.page()["text"]})
        self.assertEqual((self.status()["state"], self.steps()), ("ready", []))

    def test_page_people_edited_still_follows_its_sources(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()]), self.round("s2")
        self.commit(**{"docs/rules.md": self.page()["text"]})
        self.commit(**{"docs/rules.md": self.page()["text"] + "Ask the manager.\n"})
        self.assertEqual(self.status()["state"], "ready")
        self.commit(**{"fees.py": "# Everyone pays the no-show fee.\nFEE = 30\n"})
        self.assertEqual((self.status()["state"], self.steps()[0]), ("recheck", "correct"))
        self.commit(**{"docs/rules.md": "Everyone pays the no-show fee.\n"})
        self.assertEqual(self.status()["state"], "ready")
        self.commit(**{"fees.py": "# Everyone pays the no-show fee.\nFEE = 31\n"})
        self.assertEqual(self.status()["state"], "ready")

    def test_unreadable_repository_is_reported_and_never_ready(self):
        self.tasks(0, 1, 2, 3)
        self.round("s1", files=[self.page()]), self.round("s2")
        shutil.rmtree(self.project()["mirrors"]["src"])
        view = self.status()
        self.assertEqual((view["state"], view["files"]["src/docs/rules.md"]["state"]), ("recheck", "unavailable"))
        area = self.c.call("quality.guardrails", dict(project="p"))["areas"]["context"]
        self.assertEqual(next(q for q in area["questions"] if q["id"] == "context.newcomer")["evidence"], [])

    def test_page_names_work_on_every_computer(self):
        self.finish()(files=[self.page()])
        r = self.graded("s2")
        with self.code("duplicate_file"):
            self.call("finish", round=r["id"], expected=r["rev"], ready=True, files=[self.page(path="docs/RULES.md")])
        with self.code("invalid_file"):
            self.call("finish", round=r["id"], expected=r["rev"], ready=True, files=[self.page(path="é" * 120 + ".md")])
        view = self.call("finish", round=r["id"], expected=r["rev"], ready=True, files=[self.page(path="docs/credentials.md")])
        self.assertEqual(view["untested_pages"], ["src/docs/credentials.md"])


class Credentials(Case):
    def test_common_shapes_are_refused_and_places_are_not(self):
        letters = "a1B2c3D4" * 4
        refused = [f"DB_PASSWORD={FAKE}", f"STRIPE_SECRET_KEY = {FAKE}", f"client_secret: {FAKE}", f"token: {FAKE}",
                   "Authorization: Bearer " + letters, f"postgres://app:{FAKE}@db.internal/main", "xox" + "b-" + letters,
                   "github" + "_pat_" + letters, "AI" + "za" + letters + "abc", "-----BEGIN " + "ENCRYPTED PRIVATE KEY-----"]
        accepted = ["The API key is base64-encoded by the client.", "Pass" + "word: at-least-12 characters",
                    "The secret is stored under billing in the vault.", "Token: see docs/access.md", "secret: arn:aws:secretsmanager:us-east-1:1:secret:billing",
                    "Set `API_KEY=${BILLING_KEY_2}` first.", "postgres://user:" + "password@localhost/dev", "Send a bearer token."]
        refused += [f"Password for admin: {FAKE}", f"| password | {FAKE} |"]
        accepted += ["I set `token = parts[1]` and moved on.", "Read the signing secret: src/config.py:12",
                     "The token is 24-hour and then refreshed.", "The API key is 32-character hex.", "Token: JWT-RS256",
                     "secret = os.environ[\"S3_KEY\"]"]
        for text in refused:
            with self.subTest(text), self.code("credential_text"):
                intake._prose(text, 1000)
        for text in accepted:
            with self.subTest(text):
                self.assertEqual(intake._prose(text, 1000), text)
        # Tests in a project hold made-up credentials. A session's patch may carry them.
        for text in (f"+URL = 'postgres://test:{FAKE}@localhost'\n", f"+PASSWORD = '{FAKE}'\n", "+PAGE = '\x0c'\n"):
            with self.subTest(text):
                self.assertEqual(intake._plain(text, 1000), text)

    def test_long_text_is_checked_quickly(self):
        for part in ("a.", "token:", "eyJaaaaaaaa-", "a://b:", "x/", "token for a ", "bearer "):
            text = (part * intake.FILE)[:intake.FILE]
            began = time.process_time()
            intake._CREDENTIAL.search(text), intake._KEY.search(text)
            with self.subTest(part):
                self.assertLess(time.process_time() - began, 1)

    def test_refusal_says_where_to_look(self):
        with self.assertRaises(core.Error) as caught:
            intake._prose("Fine so far. The admin password is " + FAKE, 1000)
        self.assertIn("after 'password'", str(caught.exception))
        self.assertNotIn(FAKE, str(caught.exception))

    def test_link_with_a_credential_is_refused(self):
        self.tasks(0, 1)
        r = self.graded("s1")
        link = dict(kind="link", ref="https://example.com/" + "gh" + "p_" + "a1" * 20)
        with self.code("credential_text"):
            self.call("finish", round=r["id"], expected=r["rev"], ready=True, files=[self.page(sources=[link])])

    def test_credentials_are_refused_everywhere(self):
        self.tasks(0, 1)
        key = "AK" + "IA" + "A" * 16
        r = self.begin("s1")
        for text in (key, "The admin password is " + FAKE):
            for field in (dict(summary=text), dict(guesses=[text])):
                with self.subTest(field), self.code("credential_text"):
                    self.attempt(r, **field)
        # A fixture inside a patch is ordinary code. A key-shaped value is not.
        with self.code("credential_text"):
            self.attempt(r, patch=key)
        self.attempt(r, patch=f'+password = "{FAKE}"\n')
        r = self.attempt(self.begin("s1"))
        r = self.call("grade", round=r["id"], expected=r["rev"], session="grader",
                      results=[dict(task=t, result="done", wrong=[]) for t in ("t0", "t1")])
        for extra in (dict(files=[self.page("api key: " + FAKE)]), dict(questions=[self.ask(guess="Password: " + FAKE)])):
            with self.subTest(extra), self.code("credential_text"):
                self.call("finish", round=r["id"], expected=r["rev"], ready=True, **extra)
        self.call("finish", round=r["id"], expected=r["rev"], ready=True, questions=[self.ask()], files=[
            self.page("The API key is kept in the vault under billing. The admin password is in 1Password.\n")])
        self.assertEqual(self.reply(text="The password is " + FAKE)["skipped"], [dict(id="waiver", why="credential_text")])
        self.assertEqual(self.status()["questions"]["open"], 1)


class Sheet(Case):
    def setUp(self):
        super().setUp()
        self.tasks(0, 1, 2, 3)
        self.round("s1", WRONG, questions=[
            self.ask("later", "low", ask="Is the café menu ours?", guess="=HYPERLINK(1)"), self.ask()])
        self.path = self.root / "questions.csv"
        self.call("sheet", project="p", output=str(self.path))

    def rows(self):
        return list(csv.reader(io.StringIO(self.path.read_text(encoding="utf-8-sig"), newline="")))

    def save(self, rows, **kw):
        out = io.StringIO()
        csv.writer(out, **kw).writerows(rows)
        self.path.write_bytes(out.getvalue().encode("utf-8-sig"))
        return self.call("answer", project="p", file=str(self.path))

    def test_important_questions_come_first_and_formulas_do_not_run(self):
        head, first, second = self.rows()
        self.assertEqual((first[0], second[0]), ("waiver", "later"))
        self.assertEqual(head[5], "Our best guess (may be wrong)")
        self.assertEqual(second[5], "'=HYPERLINK(1)")
        self.assertIn("café", second[3])
        self.assertEqual(first[7], "")

    def test_sheet_says_what_was_answered_before_and_why_it_is_asked_again(self):
        self.reply(text="No. Legal confirmed.")
        self.round("s2", questions=[self.ask(reopen="The law changed in March")])
        text = self.call("sheet", project="p")["csv"]
        self.assertIn("Clinic manager: No. Legal confirmed.\nWe ask again because: The law changed in March", text)

    def test_answers_come_back_from_the_same_sheet(self):
        rows = self.rows()
        # Spreadsheet programs differ by region. A corrected answer in the same sheet replaces the first.
        for delimiter, text in ((",", "No"), (";", "Yes, always"), ("\t", "Yes")):
            with self.subTest(delimiter):
                rows[1][8:] = [text, "Clinic manager"]
                self.assertEqual(self.save(rows, delimiter=delimiter), dict(
                    recorded=["waiver"], skipped=[], important=[dict(id="waiver", answer=text)], open=1))
        self.assertEqual(self.save(rows)["recorded"], [])
        q = self.c.need("intake_question", intake._key("p", "waiver"))
        self.assertEqual((q["state"], q["answer"], q["by"], q["guess"]), ("answered", "Yes", "Clinic manager", "Yes"))
        self.assertEqual(self.status()["questions"]["open"], 1)

    def test_people_decide_how_much_a_question_matters(self):
        rows = self.rows()
        rows[1][2], rows[1][9] = "Low", "Clinic manager"
        self.assertEqual(self.save(rows), dict(recorded=["waiver"], skipped=[], important=[], open=2))
        view = self.round("s2", questions=[self.ask()])
        self.assertEqual({q["key"]: q["importance"] for q in view["questions"]["list"]}, dict(waiver="low", later="low"))
        self.assertNotIn("answer", self.steps(view))
        rows[2][2], rows[2][9] = "urgent", "Clinic manager"
        self.assertEqual(self.save([rows[0], rows[2]])["skipped"], [dict(id="later", why="invalid_importance")])
        # Clearing the rating is not a rating. Changing it in a row that lost its version is reported.
        rows[2][2], rows[2][8] = "", "Yes"
        self.assertEqual(self.save([rows[0], rows[2]])["recorded"], ["later"])
        rows[1][1:3] = ["1", "medium"]
        self.assertEqual(self.save(rows[:2])["skipped"], [dict(id="waiver", why="question_changed")])

    def test_second_person_does_not_replace_the_first(self):
        rows = self.rows()
        rows[1][8:] = ["No. Legal confirmed in writing.", "Clinic manager"]
        self.save(rows)
        rows[1][8:] = ["Yes", "Front desk"]
        self.assertEqual(self.save(rows)["skipped"], [dict(id="waiver", why="answered_by_someone_else")])
        self.assertEqual(self.reply(text="Yes", by="Front desk", replace=True)["recorded"], ["waiver"])
        self.reply("later", None, "Clinic manager", importance="high")
        lower = lambda **a: self.reply("later", None, "Front desk", importance="low", **a)
        self.assertEqual(lower()["skipped"], [dict(id="later", why="rated_by_someone_else")])
        self.assertEqual(lower(replace=True)["recorded"], ["later"])
        # Nobody knowing is not worth defending once somebody does.
        self.reply("later", "Nobody knows", "Front desk")
        self.assertEqual(self.reply("later", "It is ours", "Cook")["recorded"], ["later"])

    def test_one_person_not_knowing_is_not_an_answer(self):
        for text in ("I don't know", "Not sure.", "TBD", "?", "n/a", "I'm not sure", "Not sure, ask Dana", "No clue",
                     "We don\u2019t know yet", "idk", "Will check", "Nobody but Dana knows", "No one outside billing knows.",
                     "Nobody knows except Dana", "Only Dana knows", "Dana knows", "Ask Dana", "ask the front desk.",
                     "I have no idea", "We\u2019ve no clue"):
            with self.subTest(text):
                self.assertEqual(self.reply(text=text)["skipped"], [dict(id="waiver", why="not_an_answer")])
        self.assertEqual(self.reply(text="Nobody  knows, sorry")["recorded"], ["waiver"])
        self.assertEqual(self.status()["questions"]["nobody_knows"], 1)
        done = self.reply(text="Dana in billing decides.")
        self.assertEqual(done["important"], [dict(id="waiver", answer="Dana in billing decides.")])
        for text in ("Unknown callers are refused.", "Staff should ask billing.", "I don't know of any exceptions.", "Not sure of the date, but always $25.",
                     "We do not know their status at booking, so charge nobody."):
            with self.subTest(text):
                self.assertEqual(self.reply(text=text)["recorded"], ["waiver"])

    def test_session_rating_changed_since_the_export_is_not_a_person_deciding(self):
        rows = self.rows()
        self.round("s2", questions=[self.ask("later", "medium", ask="Is the café menu ours?", guess="=HYPERLINK(1)")])
        rows[2][8:] = ["Yes", "Clinic manager"]
        self.assertEqual(self.save(rows)["recorded"], ["later"])
        q = self.c.need("intake_question", intake._key("p", "later"))
        self.assertEqual((q["importance"], q.get("rated"), q["state"]), ("medium", None, "answered"))

    def test_one_bad_row_does_not_lose_the_others(self):
        rows = self.rows()
        rows[1][8:] = ["Yes", ""]
        rows[2][8:] = ["Nobody knows", "Clinic manager"]
        rows.append(["made-up", "1", "", "", "", "", "", "", "Hello", "Someone"])
        result = self.save(rows)
        self.assertEqual(result["recorded"], ["later"])
        self.assertEqual(result["skipped"], [dict(id="waiver", why="name_required"), dict(id="made-up", why="unknown_question")])

    def test_answer_to_an_older_question_is_not_applied(self):
        rows = self.rows()
        rows[1][8:] = ["Yes", "Clinic manager"]
        self.round("s2", questions=[self.ask(ask="Does the waiver cover expired Medicaid?")])
        self.assertEqual(self.save(rows)["skipped"], [dict(id="waiver", why="question_changed")])

    def test_unusable_sheet_says_what_to_do(self):
        self.path.write_bytes("Id,Version\ncaf\u00e9".encode("latin-1"))
        with self.code("invalid_sheet"):
            self.call("answer", project="p", file=str(self.path))
        self.path.write_text("a,b\n1,2\n")
        with self.code("invalid_sheet"):
            self.call("answer", project="p", file=str(self.path))
        with self.code("output_exists"):
            self.call("sheet", project="p", output=str(self.path))

    def test_answered_question_is_not_asked_again_without_a_reason(self):
        self.reply()
        # Asking again never costs the session the rest of its report.
        view = self.round("s2", files=[self.page()], questions=[self.ask(), dict(id="later", withdraw="Not our menu")])
        self.assertEqual((view["set_aside"], view["questions"]["open"], view["questions"]["withdrawn"]),
                         ([dict(id="waiver", why="already_answered")], 0, 1))
        self.assertEqual(list(view["files"]), ["src/docs/rules.md"])
        self.tasks(4, 5)
        view = self.round("s3", questions=[self.ask(reopen="The law changed")])
        self.assertEqual((view["set_aside"], view["questions"]["open"]), ([], 1))

    def test_asking_again_keeps_the_answer_and_holds_nothing_up(self):
        self.tasks(4, 5)
        self.reply()
        cited = self.page(sources=[dict(kind="answer", id="waiver")])
        self.round("s2", files=[cited], questions=[dict(id="later", withdraw="Not our menu")])
        view = self.round("s3", questions=[self.ask(reopen="The law may have changed")])
        self.assertEqual((view["state"], self.steps(view)), ("ready", ["propose"]))
        self.assertEqual([(q["importance"], q["state"], q["answer"]) for q in view["questions"]["list"]
                          if q["key"] == "waiver"], [("medium", "open", "Yes, pending too")])
        self.assertEqual(view["files"]["src/docs/rules.md"]["changed_sources"], [])
        # A later session cannot raise it. A person can, and a different answer reopens the page.
        self.more(**{"part6.py": "x = 6\n"}), self.more(**{"part7.py": "x = 7\n"})
        r = self.begin("s4")
        self.assertIn("Asked again: The law may have changed", (Path(r["output"]) / "README.md").read_text())
        self.call("finish", round=r["id"], expected=r["rev"], abandoned="Only read the folder")
        view = self.round("s5", questions=[self.ask()])
        self.assertEqual(view["state"], "ready")
        self.reply(text="No", importance="high")
        view = self.status()
        self.assertEqual((view["state"], len(view["files"]["src/docs/rules.md"]["changed_sources"])), ("in_progress", 1))

    def test_asking_again_never_loses_what_the_first_person_said(self):
        self.reply(text="No. Legal confirmed in writing.")
        self.round("s2", questions=[self.ask(reopen="The law may have changed")])
        self.assertEqual(self.reply(text="Nobody knows", by="Front desk")["skipped"],
                         [dict(id="waiver", why="answered_by_someone_else")])
        self.assertEqual(self.reply(text="Yes since March", by="Front desk")["recorded"], ["waiver"])
        q = self.c.need("intake_question", intake._key("p", "waiver"))
        self.assertEqual((q["answer"], [(b["answer"], b["by"]) for b in q["before"]]),
                         ("Yes since March", [("No. Legal confirmed in writing.", "Clinic manager")]))

    def test_changing_your_mind_about_asking_again_keeps_the_answer(self):
        self.tasks(4, 5)
        self.reply()
        self.round("s2", files=[self.page(sources=[dict(kind="answer", id="waiver")])], questions=[self.ask(reopen="Maybe")])
        view = self.round("s3", questions=[dict(id="waiver", withdraw="It still holds")])
        q = self.c.need("intake_question", intake._key("p", "waiver"))
        self.assertEqual((q["state"], q["answer"], q["by"]), ("answered", "Yes, pending too", "Clinic manager"))
        self.assertEqual((view["state"], view["files"]["src/docs/rules.md"]["changed_sources"]), ("ready", []))

    def test_question_answered_while_a_session_works_does_not_cost_its_report(self):
        r = self.graded("s2")
        self.reply()
        rows = [dict(id="waiver", withdraw="Found it"), dict(id="made-up", withdraw="Gone"), self.ask("other", "low")]
        view = self.call("finish", round=r["id"], expected=r["rev"], ready=True, files=[self.page()], questions=rows)
        self.assertEqual(view["set_aside"], [dict(id="waiver", why="already_answered"), dict(id="made-up", why="not_open")])
        self.assertEqual((list(view["files"]), view["questions"]["open"]), (["src/docs/rules.md"], 2))

    def test_rating_met_by_an_answer_does_not_come_back(self):
        self.tasks(4, 5)
        self.reply(importance="high")
        self.round("s2")
        self.assertEqual(self.round("s3", questions=[self.ask(reopen="Maybe")])["state"], "ready")

    def test_nobody_knows_cannot_be_turned_back_into_a_blocker(self):
        self.reply(text="nobody knows")
        self.round("s2", questions=[self.ask(reopen="Someone in billing may know")])
        self.tasks(4, 5)
        self.assertEqual(self.round("s3")["state"], "ready")


class Upkeep(Case):
    def finished(self, paths):
        t = self.ticket()
        t = self.c.put("ticket", t["id"], dict(t, state="completed"), t["rev"])
        cand = self.candidate(t, paths)
        return self.c.put("ticket", t["id"], dict(t, candidate=cand["id"]), t["rev"])

    def test_finished_work_says_whether_it_changed_what_is_written(self):
        self.finished(["fees.py"])
        self.assertEqual(self.steps(), ["tasks"])
        self.tasks(0, 1, 2, 3)
        self.round("s1"), self.round("s2")
        t = self.finished(["fees.py"])
        self.finished(["fees.py", "docs/rules.md"])
        log = self.finished(["fees.py", "CHANGELOG.md"])
        step = next(row for row in self.status()["next"] if row["do"] == "check")
        self.assertLessEqual({t["id"], log["id"]}, set(step["tickets"]))
        for ticket in step["tickets"]:
            self.call("note", project="p", ticket=ticket, result="nothing", why="Only moved code")
        self.assertEqual(self.steps(), [])

    def test_note_needs_finished_work_in_this_project(self):
        t = self.ticket()
        with self.code("invalid_intake"):
            self.call("note", project="p", ticket=t["id"], result="nothing", why="x")

    def test_worker_is_reminded_only_after_intake_starts(self):
        t = self.ticket()
        self.assertNotIn("written_context", knowledge.brief(self.c, t, "implementer"))
        self.tasks(0)
        self.assertEqual(knowledge.brief(self.c, t, "implementer")["written_context"], intake_words.WORKER)

    def test_worker_finds_what_a_person_said(self):
        self.tasks(0, 1)
        self.round("s1", questions=[self.ask()])
        search = lambda: [f for f in self.c.call("ontology.search", dict(project="p", query="pending medicaid"))["facts"]
                          if f["type"] == "intake_question"]
        self.assertEqual(search(), [])
        self.reply()
        self.assertEqual([f["record"]["answer"] for f in search()], ["Yes, pending too"])


class Report(Case):
    def question(self):
        area = self.c.call("quality.guardrails", dict(project="p"))["areas"]["context"]
        return next(q for q in area["questions"] if q["id"] == "context.newcomer")

    def test_report_credits_fresh_sessions_only_while_it_holds(self):
        self.tasks(0, 1, 2, 3)
        self.assertEqual((self.question()["state"], self.question()["evidence"]), ("unknown", []))
        self.round("s1", files=[self.page()])
        self.assertEqual(self.question()["evidence"], [])
        self.round("s2")
        self.assertEqual([(e["id"], e["grade"]) for e in self.question()["evidence"]], [("fresh_sessions", "verified")])
        self.commit(**{"fees.py": "# Everyone pays.\nFEE = 30\n"})
        self.assertEqual(self.question()["evidence"], [])

    def test_comment_linter_is_only_a_lead(self):
        self.commit(**{"eslint.config.json": json.dumps({"rules": {"jsdoc/require-jsdoc": "error"}})})
        area = self.c.call("quality.guardrails", dict(project="p"))["areas"]["context"]
        q = next(q for q in area["questions"] if q["id"] == "context.intent")
        self.assertEqual((q["state"], q["leads"]), ("unknown", [dict(property="comments", tools=["eslint"])]))


class Boundaries(Case):
    def test_only_the_owner_and_only_known_fields(self):
        self.assertEqual(set(INTAKE), set(intake.FIELDS))
        with self.code("invalid_intake"):
            self.call("status", project="p", extra=1)
        with patch.object(self.c, "role", "worker"), self.code("denied"):
            self.status()

    def test_rounds_belong_to_their_project(self):
        self.tasks(0, 1)
        self.tried("s1")
        self.c.call("project.adopt", dict(id="q", repos={"src": str(self.src)}, policy={}))
        self.assertEqual(self.call("status", project="q")["state"], "not_started")


class CommandLine(unittest.TestCase):
    def test_new_project_starts_empty_and_reading_changes_nothing(self):
        f = Factory()
        self.addCleanup(f.close)
        f("setup")
        f("project.create", id="fresh")
        view = f("intake.status", project="fresh")
        self.assertEqual((view["state"], view["files"], [r["do"] for r in view["next"]]), ("not_started", {}, ["tasks"]))
        self.assertEqual(f("list", kind="intake"), [])


if __name__ == "__main__":
    unittest.main()
