"""Examinations that start by themselves: only with approval, only when something waits, never past the limits."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helper import Factory
import test_guardrail_answers as shared
from test_guardrail_answers import DAY, ROOT, WORKFLOW, core
from test_runtime import IMAGE

sys.path.insert(0, str(ROOT / "engine"))
try:
    import agent_limit
    import agents
    import guardrail_look
    import guardrails
    import intake
    import standing
    import work
finally:
    sys.path.pop(0)


class Watch(shared.Case):
    def setUp(self):
        super().setUp()
        self.start()
        self.commit(**{"scan.yml": WORKFLOW})
        self.clock = [core.now() + 10]
        fake = patch("time.time", lambda: self.clock[0])
        fake.start()
        self.addCleanup(fake.stop)
        self.c.call("ontology.index", dict(project="p"))
        self.profile()

    def profile(self, **extra):
        self.c.call("profile.put", dict(dict(id="reader", provider="external", roles=["foreman"], projects=["p"],
                                             image=IMAGE, authorized=True, argv=["true"],
                                             expires=self.clock[0] + 300 * DAY), **extra))

    def grant(self, **extra):
        return self.c.call("guardrail.watch", dict(dict(project="p", profile="reader", revision=1, limit=3, seconds=600,
                                                        until=self.clock[0] + 100 * DAY), **extra))

    def autonomous(self, **extra):
        system = self.c.need("system", "instance")
        self.c.put("system", "instance", dict(system, **{"autonomous": True, "paused": False, **extra}))

    def tick(self, later=guardrail_look.CHECK):
        self.clock[0] += later
        guardrail_look.schedule(self.c)
        return [t for t in self.c.all("ticket") if standing.examines(t) and t["state"] == "submitted"]

    def finish(self, rows=(), check=None, meanwhile=None):
        """Stand in for the container: hand out the folder, take back this report, close the ticket."""
        task, = [t for t in self.c.all("ticket") if standing.examines(t) and t["state"] == "submitted"]
        given = {}

        def launch(c, t, workspace, slot):
            path = Path(workspace["paths"]["look"])
            given.update(json.loads((path / "questions.json").read_text()), guide=(path / "README.md").read_text())
            (path / "report.json").write_text(json.dumps(dict(look=given["look"], answers=list(rows))))
            for action in (check and (lambda: check(path)), meanwhile):
                if action:
                    action()

        def finish(c, slot, state, why, **fields):
            return work.transition(c, c.need("ticket", task["id"]), state, why, **fields)

        with patch.object(agents, "launch", launch), patch.object(work, "finish", finish):
            self.closed = guardrail_look.examine(self.c, task, dict(id="slot"))
        return given

    def row(self, question, state="missing", **extra):
        return dict(dict(question=question, state=state, why="Looked everywhere"), **extra)

    def rows(self, state="unknown"):
        return [self.row(q, state) for q in shared.QUESTIONS]

    def test_nothing_starts_without_an_approval_an_autonomous_factory_and_a_valid_profile(self):
        self.autonomous()
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.view()["examination"], dict(due=len(shared.QUESTIONS), last=None, starts_by_itself=False))
        self.grant()
        self.autonomous(autonomous=False)
        self.assertEqual(self.tick(), [])
        self.autonomous(paused=True)
        self.assertEqual(self.tick(), [])
        self.autonomous()
        self.assertTrue(self.view()["examination"]["starts_by_itself"])
        self.profile(expected=1)
        self.assertFalse(self.view()["examination"]["starts_by_itself"])
        self.assertEqual(self.tick(), [])

    def test_a_starting_question_added_by_an_update_costs_one_look_and_leaves_the_rest_alone(self):
        self.autonomous()
        self.grant()
        with patch.dict(shared.QUESTIONS):
            del shared.QUESTIONS["secrets.cared-for"]
            self.tick()
            self.finish(self.rows("not_needed"))
            self.assertEqual(self.view()["examination"]["due"], 0)
        self.assertEqual(self.view()["examination"]["due"], 1)
        self.assertEqual(len(self.tick(DAY + 1)), 1)
        given = self.finish([self.row("secrets.cared-for", "unknown", ask_client="When was a key last replaced?")])
        self.assertEqual([q["id"] for q in given["questions"]], ["secrets.cared-for"])
        self.assertEqual((self.view()["examination"]["due"], self.steps("ask")), (0, ["secrets.cared-for"]))

    def test_only_an_unmetered_profile_for_this_project_can_be_approved(self):
        paid = dict(provider="claude", metered=True, enforced_cash=5, hard_cap_reference="plan", credential="key")
        wrong = dict(roles=["implementation"]), dict(projects=["other"]), paid
        for number, extra in enumerate(wrong):
            self.profile(id=f"bad{number}", **extra)
            with self.assertRaises(core.Error) as caught:
                self.grant(profile=f"bad{number}")
            self.assertEqual(caught.exception.code, "profile_denied")
        past = self.clock[0] - 1
        for extra in (dict(limit=0), dict(limit=101), dict(seconds=7201), dict(until=past), dict(limit=True)):
            with self.assertRaises(core.Error) as caught:
                self.grant(**extra)
            self.assertEqual(caught.exception.code, "invalid_watch")

    def test_a_new_project_is_examined_and_the_answers_are_recorded(self):
        self.autonomous()
        self.grant()
        task, = self.tick()
        self.assertEqual((task["budget"], task["scope"], task["max_attempts"], task["authorized"]),
                         (dict(cash=0, seconds=600), ["look/report.json"], 1, True))
        self.assertEqual(len(self.tick()), 1)
        given = self.finish([
            self.row("security.attack", "covered", evidence=[dict(kind="source", repo="src", path="scan.yml", line=2)]),
            self.row("running.alarms", "covered", evidence=[self.ran()]),
            self.row("load.speed")])
        self.assertEqual(self.closed["examined"], dict(
            recorded=2, refused=1, unanswered=len(shared.QUESTIONS) - 2, refusals=["not_seen_here"]))
        self.assertEqual(len(given["questions"]), len(shared.QUESTIONS))
        self.assertNotIn("git -C", given["guide"])
        self.assertEqual(self.question("security.attack")["state"], "covered")
        self.assertEqual(self.question("running.alarms")["revision"], 0)
        self.assertEqual(self.view()["examination"]["approved"]["left"], 2)

    def test_an_update_of_the_factory_does_not_end_the_examinations(self):
        """New rules for clues make the old index useless. Nobody should have to notice and build it again."""
        import guardrail_inventory

        current = guardrail_inventory.parser()
        for before in ("another version", None):  # None is an index from before this was noted.
            with self.subTest(before), patch.object(guardrail_inventory, "parser", return_value="another version"):
                self.c.call("ontology.index", dict(project="p"))
            row = self.c.need("index", "p")
            self.c.put("index", "p", {k: v for k, v in row.items() if before or k != "parser"})
            self.assertEqual(guardrails._scope(self.c, self.c.need("project", "p"))[0], "stale")
            self.autonomous(autonomous=False)  # No container tests stand behind this worker.
            self.c.call("tick", {})
            row = self.c.need("index", "p")
            self.assertEqual((row["parser"], guardrails._scope(self.c, self.c.need("project", "p"))[0]), (current, "current"))
            self.c.call("tick", {})
            self.assertEqual(self.c.need("index", "p")["rev"], row["rev"])
        self.autonomous()
        self.grant()
        self.assertEqual(len(self.tick()), 1)

    def test_it_looks_again_only_when_something_changed_and_at_most_once_a_day(self):
        self.autonomous()
        self.grant()
        self.tick()
        self.finish(self.rows())
        self.assertEqual(self.view()["examination"]["due"], 0)
        self.assertEqual(self.tick(5 * DAY), [])
        self.commit(**{"new.yml": "steps:\n  - run: something else\n"})
        self.assertEqual(len(self.tick()), 1)
        self.finish(self.rows())
        self.commit(**{"newer.yml": "steps:\n  - run: another thing\n"})
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.tick(DAY)), 1)

    def test_a_correction_is_looked_into_without_waiting_a_day(self):
        self.autonomous()
        self.grant()
        self.tick()
        self.finish(self.rows("missing"))
        self.assertEqual(self.tick(), [])
        self.c.call("guardrail.correct", dict(project="p", question="running.alarms", state="covered", expected=1,
                                              said="We use something else. You missed it.", look_for=["pagerly"]))
        self.assertEqual(len(self.tick()), 1)
        asked, = self.finish([self.row("running.alarms")])["questions"]
        self.assertEqual((asked["id"], asked["look_for"]), ("running.alarms", ["pagerly"]))
        self.assertEqual(self.question("running.alarms")["state"], "covered")
        self.assertEqual(self.tick(), [])

    def test_one_correction_never_uses_up_the_limit(self):
        self.autonomous()
        self.grant(limit=10)
        self.tick()
        self.finish(self.rows("missing"))
        self.c.call("guardrail.correct", dict(project="p", question="running.alarms", state="covered", expected=1,
                                              said="We use something else. You missed it."))
        self.tick()
        self.finish([self.row("running.alarms", "covered", evidence=[self.ran()])])
        self.assertEqual(self.closed["examined"]["refused"], 1)
        self.assertEqual([self.tick(), self.tick()], [[], []])
        # The next day one more agent may try, then the question is left alone.
        self.assertEqual(len(self.tick(DAY)), 1)
        self.finish([self.row("running.alarms", "covered", evidence=[self.ran()])])
        self.assertEqual([self.tick(), self.tick(DAY), self.tick(9 * DAY)], [[], [], []])
        self.assertEqual(self.view()["examination"]["approved"]["left"], 7)
        self.assertEqual(self.question("running.alarms")["said"]["standing"], "unchecked")
        # Newer source is a reason to look again, but no longer an urgent one.
        self.commit(**{"new.yml": "steps:\n  - run: something else\n"})
        self.assertEqual(len(self.tick()), 1)
        self.finish([self.row("load.speed")])
        self.commit(**{"newer.yml": "steps:\n  - run: another thing\n"})
        self.assertEqual(self.tick(), [])

    def test_one_bad_report_does_not_end_the_looks_and_the_report_says_what_happened(self):
        self.autonomous()
        self.grant(limit=10)
        everything = len(shared.QUESTIONS)
        self.tick()
        self.finish([dict(row, why="x" * 601) for row in self.rows()])
        shown = self.view()["examination"]
        self.assertEqual(shown["due"], everything)
        self.assertEqual(shown["problem"],
                         f"{everything} questions got no answer that could be recorded, invalid_answer")
        self.assertEqual((self.tick(), len(self.tick(DAY))), ([], 1))
        self.finish([self.row("load.speed")])
        self.assertEqual([self.tick(DAY), self.tick(9 * DAY)], [[], []])
        shown = self.view()["examination"]
        self.assertEqual((shown["due"], shown["approved"]["left"]), (0, 8))
        self.assertIn(f"{everything - 1} questions got no answer", shown["problem"])
        self.commit(**{"new.yml": "steps:\n  - run: something else\n"})
        self.assertEqual(len(self.tick()), 1)

    def test_a_failed_look_between_two_bad_reports_is_no_fresh_start(self):
        self.autonomous()
        self.grant(limit=20)
        self.tick()
        self.finish([self.row("load.speed")])
        task, = self.tick(DAY)

        def launch(c, t, workspace, slot):
            raise core.Error("agent_timeout")

        with patch.object(agents, "launch", launch), self.assertRaises(core.Error):
            guardrail_look.examine(self.c, task, dict(id="slot"))
        work.transition(self.c, self.c.need("ticket", task["id"]), "suspended", "agent_timeout")
        self.assertEqual(len(self.tick(DAY)), 1)
        self.finish([self.row("load.speed")])
        self.assertEqual([self.tick(DAY), self.tick(9 * DAY)], [[], []])
        self.assertEqual(self.view()["examination"]["approved"]["left"], 17)

    def test_sending_a_corrected_report_again_is_still_the_same_look(self):
        with tempfile.TemporaryDirectory() as folder:
            hand = Path(folder).resolve() / "look"
            look = self.c.call("guardrail.look", dict(project="p", output=str(hand)))["look"]
            for _ in range(2):
                (hand / "report.json").write_text(json.dumps(dict(look=look, answers=[self.row("load.speed")])))
                self.c.call("guardrail.record", dict(project="p", report=str(hand / "report.json")))
        self.assertEqual(self.view()["examination"]["due"], len(shared.QUESTIONS) - 1)

    def test_sending_a_report_again_says_nothing_about_what_changed_since(self):
        """Nobody was shown the change, so it still needs a look."""
        def person():
            self.c.call("guardrail.correct", dict(
                project="p", question="load.speed", state="missing", said="That run was for another site",
                expected=self.question("load.speed")["revision"]))

        def proof_ran_out():
            self.clock[0] += 40 * DAY

        # The first part may have been recorded by 1.40.49, which kept no marks.
        cases = [(change, again, legacy, between) for change in (person, proof_ran_out)
                 for again in ("load.speed", "running.alarms") for legacy in (False, True) for between in (False, True)]
        for change, again, legacy, between in cases:
            with self.subTest(change.__name__, again=again, legacy=legacy, between=between), \
                    tempfile.TemporaryDirectory() as folder:
                for kind in ("guardrail_answer", "guardrail_look"):
                    self.c.db.execute("DELETE FROM records WHERE kind=?", (kind,))
                proof = self.ran(until=self.clock[0] + 30 * DAY)
                rows = {"load.speed": self.row("load.speed", "covered", evidence=[proof]),
                        "running.alarms": self.row("running.alarms"), "security.code": self.row("security.code")}
                hand = Path(folder).resolve() / "look"
                look = self.c.call("guardrail.look", dict(project="p", output=str(hand)))["look"]

                def send(question):
                    (hand / "report.json").write_text(json.dumps(dict(look=look, answers=[rows[question]])))
                    return self.c.call("guardrail.record", dict(project="p", report=str(hand / "report.json")))

                send("load.speed")
                if legacy:
                    self.kept_by_149()
                if between:
                    send("security.code")
                before = self.view()["examination"]["due"]
                change()
                self.assertEqual(self.question("load.speed")["next"], "look" if change is person else "recheck")
                self.assertEqual(self.view()["examination"]["due"], before + 1)
                self.assertEqual(send(again)["already"], ["load.speed"] if again == "load.speed" else [])
                self.assertEqual(self.view()["examination"]["due"], before + (again == "load.speed"))
                self.assertIn("load.speed", self.due())

    def kept_by_149(self):
        """Leave the look as 1.40.49 keeps it: which source, what it asked and what it recorded."""
        data = json.loads(self.c.db.execute("SELECT data FROM records WHERE kind='guardrail_look'").fetchone()[0])
        for key in set(data) - {"project", "look", "pins", "done", "asked", "expected", "id", "rev", "updated"}:
            self.c.db.execute("UPDATE records SET data=json_remove(data, ?) WHERE kind='guardrail_look'", ("$." + key,))
        self.assertFalse({"seen", "tried", "shown", "last", "at", "recorded"} & set(self.c.need("guardrail_look", "p")))

    def due(self):
        project = self.c.need("project", "p")
        view = guardrails.coverage(self.c, project)
        seen = guardrail_look._seen(self.c.need("guardrail_look", "p"), shared.answers._pins(project))
        marks = {k: guardrail_look._mark(q) for k, q in guardrail_look._questions(view).items()}
        return {q for row in view[1] if row["do"] in guardrail_look.DUE for q in row["questions"]
                if seen.get(q) != marks[q]}

    def test_a_look_begun_before_the_update_can_still_be_handed_in(self):
        with tempfile.TemporaryDirectory() as folder:
            hand = Path(folder).resolve() / "look"
            look = self.c.call("guardrail.look", dict(project="p", output=str(hand)))["look"]
            held = self.c.need("guardrail_look", "p")
            self.c.put("guardrail_look", "p", {k: held[k] for k in (
                "project", "look", "pins", "done", "asked", "expected")})
            for key in ("at", "last", "seen", "tried"):
                self.c.db.execute("UPDATE records SET data=json_remove(data, ?) WHERE kind='guardrail_look'",
                                  ("$." + key,))
            self.assertNotIn("seen", self.c.need("guardrail_look", "p"))
            self.view()
            (hand / "report.json").write_text(json.dumps(dict(look=look, answers=[self.row("load.speed")])))
            self.assertEqual(len(self.c.call("guardrail.record", dict(
                project="p", report=str(hand / "report.json")))["recorded"]), 1)
        self.assertEqual(self.view()["examination"]["due"], len(shared.QUESTIONS) - 1)

    def test_a_correction_made_while_an_agent_looks_gets_its_own_look(self):
        self.autonomous()
        self.grant()
        self.tick()

        def correct():
            self.c.call("guardrail.correct", dict(project="p", question="running.alarms", state="covered",
                                                  said="We use something else. You missed it."))

        self.finish(self.rows("missing"), meanwhile=correct)
        self.assertEqual(self.closed["examined"]["refusals"], ["stale_revision"])
        self.assertEqual(len(self.tick()), 1)

    def test_proof_somebody_else_saw_is_kept_and_none_can_be_made_up(self):
        self.autonomous()
        line = dict(kind="source", repo="src", path="scan.yml", line=2)
        self.answer("security.attack", "covered", evidence=[self.cite(), self.ran()])
        self.assertTrue(self.question("security.attack")["seen_working"])
        # A newer version recorded more about it. After going back to this one, the result still counts.
        saved, = [r for r in self.c.all("guardrail_answer") if r["question"] == "security.attack"]
        self.c.put("guardrail_answer", saved["id"], dict(saved, evidence=[
            dict(e, runs=dict(when=["schedule"])) for e in saved["evidence"]]))
        self.commit(**{"scan.yml": "steps:\n  - run: zap-baseline.py -t https://new.example.com\n"})
        self.grant()
        self.tick()
        ref = self.ran()["ref"]
        vendor = dict(kind="statement", note="We test it.", at=self.clock[0] - 60, until=self.clock[0] + DAY)
        vendor["from"] = "vendor"
        given = self.finish([self.row("security.attack", "covered", evidence=[
            line, dict(kind="run", ref=ref, runs=dict(when=["schedule"], every_days=7))]),
                             self.row("load.speed", "covered", evidence=[dict(kind="run", ref=ref)]),
                             self.row("load.capacity", "covered", evidence=[vendor])])
        self.assertIn('{"kind": "run", "ref": "..."}', given["guide"])
        self.assertEqual((self.closed["examined"]["recorded"], self.closed["examined"]["refusals"]),
                         (1, ["not_seen_here"]))
        found = self.question("security.attack")
        self.assertEqual((found["state"], found["seen_working"], found["when"]), ("covered", True, ["schedule"]))

    def test_limits_on_changing_a_project_do_not_stop_a_look(self):
        self.autonomous()
        project = self.project()
        # Changes here are limited to one folder, have to come from the client's issue tracker and are held against
        # a recorded decision. The tracker has not been read for a while.
        checks = [dict(check, argv=[*check["argv"], dict(decision="retention")])
                  for check in project["policy"]["checks"]]
        self.c.put("project", "p", dict(project, tracker="issues", policy=dict(
            project["policy"], allowed_scope=["src/docs/**"], checks=checks, required=[checks[0]["id"]])))
        self.grant()
        task, = self.tick()
        self.assertEqual(work.blockers(self.c, task, False), [])
        ordinary = {k: v for k, v in task.items() if k != "consultation"}
        self.assertLessEqual({"tracker_incomplete", "scope_denied", "unbound_intent:retention"},
                             set(work.blockers(self.c, ordinary, False)))

    def test_rules_for_delivering_to_a_branch_do_not_stop_a_look(self):
        # Nobody has approved yet how changes reach this project's branches. A look delivers nothing.
        self.autonomous()
        self.c.put("project", "p", dict(self.project(), lane_review=dict(
            blocked=True, policy="earlier", rules={}, boundary="earlier")))
        self.grant()
        task, = self.tick()
        self.assertEqual(work.blockers(self.c, task, False), [])
        self.assertLessEqual({"lane_review_required", "lane_policy_changed"},
                             set(work.blockers(self.c, dict(task, role="implementation"), False)))

    def test_a_look_that_can_never_run_is_not_counted_and_the_report_says_why(self):
        self.autonomous()
        self.grant()
        with patch.object(work, "blockers", return_value=["incomplete_inventory"]):
            self.assertEqual((self.tick(), self.tick()), ([], []))
        shown = self.view()["examination"]
        self.assertEqual((shown["problem"], shown["starts_by_itself"], shown["approved"]["left"]),
                         ("incomplete_inventory", False, 3))
        self.assertEqual(len(self.tick()), 1)
        self.assertIsNone(self.view()["examination"]["problem"])
        project = self.project()
        self.c.put("project", "p", dict(project, policy=dict(project["policy"], profiles=["another"])))
        with self.assertRaises(core.Error) as caught:
            self.grant(expected=self.c.need("guardrail_watch", "p")["rev"])
        self.assertEqual(caught.exception.code, "profile_denied")

    def test_no_ticket_is_left_behind(self):
        self.autonomous()
        self.grant(limit=1)
        task, = self.tick()
        work.transition(self.c, task, "suspended", "agent_timeout")
        self.tick()
        self.assertEqual(self.c.need("ticket", task["id"])["state"], "cancelled")
        self.assertEqual(self.view()["examination"]["problem"], "agent_timeout")
        self.grant(until=self.clock[0] + 2 * DAY, expected=self.c.need("guardrail_watch", "p")["rev"])
        task, = self.tick(DAY)
        self.tick(2 * DAY)
        self.assertEqual(self.c.need("ticket", task["id"])["state"], "cancelled")

    def test_a_failed_ticket_is_closed_even_when_the_next_look_is_blocked(self):
        self.autonomous()
        self.grant()
        task, = self.tick()
        work.transition(self.c, task, "suspended", "agent_timeout")
        with patch.object(work, "blockers", return_value=["incomplete_inventory"]):
            self.tick(DAY)
        self.assertEqual(self.c.need("ticket", task["id"])["state"], "cancelled")
        self.assertEqual(self.view()["examination"]["problem"], "incomplete_inventory")

    def test_an_approval_given_again_does_not_cover_work_from_the_one_before(self):
        self.autonomous()
        terms = dict(until=self.clock[0] + 50 * DAY)
        self.grant(**terms)
        task, = self.tick()
        slot = work.claim(self.c, dict(ticket=task["id"]))
        self.assertTrue(standing.look_approved(self.c, self.c.need("ticket", task["id"])))
        self.c.call("guardrail.watch", dict(project="p", stop=True))
        self.assertFalse(self.view()["examination"]["starts_by_itself"])
        self.assertNotIn("approved", self.view()["examination"])
        self.grant(**terms)
        running = self.c.need("ticket", task["id"])
        self.assertFalse(standing.look_approved(self.c, running))
        work.finish(self.c, slot, "suspended", "look_not_approved")
        self.tick()
        self.assertEqual(self.c.need("ticket", task["id"])["state"], "cancelled")

    def test_a_question_nobody_could_answer_stays_closed_after_a_smaller_look(self):
        self.autonomous()
        self.grant()
        self.tick()
        self.finish(self.rows())
        self.c.call("guardrail.correct", dict(project="p", question="running.alarms", state="covered", expected=1,
                                              said="We use something else. You missed it."))
        self.tick()
        self.finish([self.row("running.alarms")])
        self.assertEqual(self.view()["examination"]["due"], 0)
        self.assertEqual(self.tick(2 * DAY), [])

    def test_a_refresh_during_the_look_does_not_lose_the_report(self):
        self.autonomous()
        self.grant()
        task, = self.tick()
        work.claim(self.c, dict(ticket=task["id"]))
        self.commit(**{"notes.md": "Unrelated\n"})
        self.assertTrue(work.current(self.c, task["id"]))
        self.c.call("guardrail.watch", dict(project="p", stop=True))
        with self.assertRaises(core.Error):
            work.current(self.c, task["id"])

    def test_a_file_the_container_would_refuse_is_left_out(self):
        self.commit(**{"example_test.py": "key = 'AKIA" + "ABCDEFGHIJKLMNOP'\n"})
        self.autonomous()
        self.grant()
        self.tick()
        given = self.finish(self.rows(), check=lambda path: agents.tree({"look": str(path)}))
        self.assertEqual(given["left_out"]["src"]["names"], ["example_test.py"])

    def test_a_look_by_hand_comes_first(self):
        self.autonomous()
        self.grant()
        waiting, = self.tick()
        with tempfile.TemporaryDirectory() as folder:
            hand = Path(folder).resolve()
            given = self.c.call("guardrail.look", dict(project="p", output=str(hand / "one")))
            self.assertEqual(self.c.need("ticket", waiting["id"])["state"], "cancelled")
            self.assertEqual(self.view()["examination"]["approved"]["left"], 3)
            report = hand / "one" / "report.json"
            report.write_text(json.dumps(dict(look=given["look"], answers=self.rows("missing"))))
            self.c.call("guardrail.record", dict(project="p", report=str(report)))
            self.commit(**{"scan.yml": "steps:\n  - run: something else\n", "new.yml": "a: b\n"})
            self.answer("load.speed", "unknown", respondent_kind="agent")
            last = self.view()["examination"]["last"]
            running, = self.tick(DAY)
            work.claim(self.c, dict(ticket=running["id"]))
            with self.assertRaises(core.Error) as caught:
                self.c.call("guardrail.look", dict(project="p", output=str(hand / "two"), all=True))
            self.assertEqual((caught.exception.code, (hand / "two").exists()), ("look_running", False))
            self.assertEqual(self.view()["examination"]["last"], last)

    def test_a_look_by_hand_comes_first_even_when_nobody_cancelled_the_one_that_waits(self):
        """1.40.49 knows no looks that start by themselves, so it leaves one in the queue."""
        self.autonomous()
        for handed_in in (False, True):
            with self.subTest(handed_in=handed_in), tempfile.TemporaryDirectory() as folder:
                for kind in ("guardrail_answer", "guardrail_look", "guardrail_watch", "ticket"):
                    self.c.db.execute("DELETE FROM records WHERE kind=?", (kind,))
                self.grant()
                waiting, = self.tick()
                hand = Path(folder).resolve() / "look"
                report = hand / "report.json"
                with patch.object(guardrail_look, "_step_aside"):
                    look = self.c.call("guardrail.look", dict(project="p", output=str(hand)))["look"]
                report.write_text(json.dumps(dict(look=look, answers=[self.row("load.speed")])))
                if handed_in:
                    self.c.call("guardrail.record", dict(project="p", report=str(report)))
                self.kept_by_149()
                self.assertEqual(self.c.need("ticket", waiting["id"])["state"], "submitted")
                self.assertEqual(work.blockers(self.c, waiting, False), ["look_overtaken"])
                for start in (lambda: work.claim(self.c, dict(ticket=waiting["id"])),
                              lambda: work.claim(self.c, {}),
                              lambda: guardrail_look.examine(self.c, waiting, dict(id="slot"))):
                    with self.assertRaises(core.Error) as caught:
                        start()
                    self.assertIn(caught.exception.code, ("ineligible", "idle", "look_overtaken"))
                self.assertEqual(self.tick(), [])
                self.assertEqual(self.c.need("ticket", waiting["id"])["state"], "cancelled")
                self.assertEqual(self.view()["examination"]["approved"]["left"], 3)
                result = self.c.call("guardrail.record", dict(project="p", report=str(report)))
                self.assertEqual((len(result["recorded"]), result["already"]),
                                 (0, ["load.speed"]) if handed_in else (1, []))
                self.assertEqual(len(self.tick(DAY)), 1)

    def test_a_report_that_comes_in_late_replaces_the_look_that_waits(self):
        self.autonomous()
        self.grant()
        with tempfile.TemporaryDirectory() as folder:
            hand = Path(folder).resolve() / "look"
            look = self.c.call("guardrail.look", dict(project="p", output=str(hand)))["look"]
            waiting, = self.tick(DAY)
            (hand / "report.json").write_text(json.dumps(dict(look=look, answers=self.rows("missing"))))
            self.c.call("guardrail.record", dict(project="p", report=str(hand / "report.json")))
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.c.need("ticket", waiting["id"])["state"], "cancelled")
        self.assertEqual((self.view()["examination"]["approved"]["left"], self.view()["examination"]["problem"]),
                         (3, None))

    def test_a_look_is_not_work_that_forgot_to_update_a_page(self):
        self.autonomous()
        self.grant()
        self.tick()
        self.finish(self.rows())
        self.assertEqual(intake._unchecked(self.c, self.project(), 0), [])

    def test_the_limit_and_the_end_date_hold(self):
        self.autonomous()
        self.grant(limit=1)
        self.tick()
        self.finish(self.rows())
        self.commit(**{"new.yml": "steps:\n  - run: something else\n"})
        self.assertEqual(self.tick(2 * DAY), [])
        self.assertEqual(self.view()["examination"]["approved"]["left"], 0)
        self.grant(until=self.clock[0] + DAY, expected=self.c.need("guardrail_watch", "p")["rev"])
        self.assertEqual(self.tick(2 * DAY), [])

    def test_a_look_somebody_has_started_by_hand_is_left_alone(self):
        self.autonomous()
        self.grant()
        with tempfile.TemporaryDirectory() as folder:
            look = self.c.call("guardrail.look", dict(project="p", output=str(Path(folder).resolve() / "look")))["look"]
        self.assertEqual(self.tick(), [])
        self.assertEqual(self.c.need("guardrail_look", "p")["look"], look)
        self.assertEqual(len(self.tick(DAY)), 1)

    def test_a_look_from_the_version_before_is_left_alone_until_it_is_handed_in(self):
        """1.40.49 did not write down when a look began or whether a report came in."""
        self.autonomous()

        def correct():
            self.c.call("guardrail.correct", dict(
                project="p", question="load.speed", state="covered", said="You missed it",
                expected=self.question("load.speed")["revision"]))

        for handed_in, corrected, first in ((False, False, 0), (False, True, 0), (True, False, 0), (True, True, 1)):
            with self.subTest(handed_in=handed_in, corrected=corrected), tempfile.TemporaryDirectory() as folder:
                for kind in ("guardrail_answer", "guardrail_look", "guardrail_watch", "ticket"):
                    self.c.db.execute("DELETE FROM records WHERE kind=?", (kind,))
                hand = Path(folder).resolve() / "look"
                look = self.c.call("guardrail.look", dict(project="p", output=str(hand)))["look"]
                if handed_in:
                    (hand / "report.json").write_text(json.dumps(dict(look=look, answers=[self.row("load.speed")])))
                    self.c.call("guardrail.record", dict(project="p", report=str(hand / "report.json")))
                began = self.clock[0]
                self.kept_by_149()
                self.grant()
                self.assertEqual(self.view()["examination"]["last"], began if handed_in else None)
                if corrected:
                    correct()
                self.assertEqual(len(self.tick()), first)
                self.assertEqual(self.c.need("guardrail_look", "p")["look"], look)
                self.assertEqual(len(self.tick(DAY)), 1)

    def test_ending_the_approval_stops_work_that_is_waiting_or_running(self):
        self.autonomous()
        self.grant()
        task, = self.tick()
        self.c.call("guardrail.watch", dict(project="p", stop=True))
        self.assertEqual(self.c.need("ticket", task["id"])["state"], "cancelled")
        self.grant()
        self.tick()

        def launch(c, t, workspace, slot):
            path = Path(workspace["paths"]["look"])
            look = json.loads((path / "questions.json").read_text())["look"]
            (path / "report.json").write_text(json.dumps(dict(look=look, answers=self.rows("missing"))))
            c.delete("guardrail_watch", "p")

        task, = [t for t in self.c.all("ticket") if standing.examines(t) and t["state"] == "submitted"]
        with patch.object(agents, "launch", launch), self.assertRaises(core.Error) as caught:
            guardrail_look.examine(self.c, task, dict(id="slot"))
        self.assertEqual((caught.exception.code, self.c.all("guardrail_answer")), ("look_not_approved", []))

    def test_a_failed_examination_does_not_block_the_next_one(self):
        self.autonomous()
        self.grant()
        task, = self.tick()
        # It never got as far as the folder, so only the approval knows that it was tried.
        work.transition(self.c, task, "suspended", "agent_timeout")
        self.assertEqual((self.tick(), self.tick(DAY // 2)), ([], []))
        self.assertEqual(self.view()["examination"]["approved"]["left"], 2)
        again, = self.tick(DAY)
        self.assertNotEqual(again["id"], task["id"])
        self.assertEqual(self.c.need("ticket", task["id"])["state"], "cancelled")

    def test_no_look_starts_while_its_agent_is_at_its_limit(self):
        self.autonomous()
        self.grant()
        until = core.now() + 2 * guardrail_look.CHECK
        self.c.put("agent_limit", "reader", dict(revision=1, since=core.now(), times=0, until=until))
        self.assertEqual(self.tick(), [])
        shown = self.view()["examination"]
        self.assertEqual((shown["waits_until"], shown["problem"], shown["approved"]["left"]), (until, None, 3))
        self.assertEqual(self.c.all("ticket"), [])
        self.autonomous(paused=True)
        self.assertNotIn("waits_until", self.view()["examination"])
        self.autonomous()
        self.assertEqual(len(self.tick()), 1)
        self.assertNotIn("waits_until", self.view()["examination"])

    def limited(self, rows=()):
        """A look that began and then met the limit of its agent. Empty the list to let the agent work again."""
        self.autonomous()
        self.grant()
        task, = self.tick()
        spent = [True]

        def launch(c, t, workspace, slot):
            core.require(not spent, "quota", "used up")
            path = Path(workspace["paths"]["look"])
            look = json.loads((path / "questions.json").read_text())["look"]
            (path / "report.json").write_text(json.dumps(dict(look=look, answers=rows)))

        self.enterContext(patch.object(agents, "launch", launch))
        self.enterContext(patch.object(agents, "qualified", lambda *_: True))
        with self.assertRaises(core.Error) as caught:
            self.c.call("run", dict(ticket=task["id"]))
        self.assertEqual(caught.exception.code, "quota")
        self.c.lock()
        return task, spent

    def test_a_look_by_hand_comes_before_one_that_waits_for_its_agent(self):
        for known in (True, False):  # 1.40.49 leaves the one that waits in the queue.
            with self.subTest(known=known), tempfile.TemporaryDirectory() as folder:
                for kind in ("guardrail_answer", "guardrail_look", "guardrail_watch", "ticket", "agent_limit", "attempt"):
                    self.c.db.execute("DELETE FROM records WHERE kind=?", (kind,))
                task, _ = self.limited()
                with patch.object(guardrail_look, "_step_aside", guardrail_look._step_aside if known else lambda *_: None):
                    self.c.call("guardrail.look", dict(project="p", output=str(Path(folder).resolve() / "look")))
                self.assertEqual(self.tick(), [])
                self.assertEqual(self.c.need("ticket", task["id"])["state"], "cancelled")
                self.assertEqual(self.view()["examination"]["approved"]["left"], 3)

    def test_a_look_goes_on_by_itself_when_the_limit_of_its_agent_resets(self):
        rows = self.rows("missing")
        task, spent = self.limited(rows)
        t = self.c.need("ticket", task["id"])
        self.assertEqual((t["state"], work.counted(t), work.blockers(self.c, t)), ("ready", 0, ["agent_limit"]))
        # It keeps its place for as long as the limit lasts. Nothing else is queued and nothing counts as failed.
        for _ in range(3):
            self.tick(DAY)
            self.c.put("agent_limit", "reader", dict(self.c.need("agent_limit", "reader"), until=core.now() + 600))
        self.assertEqual([(t["id"], t["state"]) for t in self.c.all("ticket")], [(task["id"], "ready")])
        shown = self.view()["examination"]
        self.assertEqual((shown["problem"], shown["approved"]["left"], self.c.all("guardrail_answer")), (None, 2, []))
        self.clock[0] += 601
        spent.clear()
        self.assertEqual(self.c.call("run", dict(ticket=task["id"]))["state"], "completed")
        self.c.lock()
        self.assertEqual(len(self.c.all("guardrail_answer")), len(rows))
        self.assertEqual(self.tick(), [])


SCRIPT = """import json, pathlib, sys
data = json.load(sys.stdin)
here = pathlib.Path("look")
assert data["role"] == "foreman" and sorted(map(str, pathlib.Path().iterdir())) == ["_known.md", "look"]
assert "late-opening" in pathlib.Path("_known.md").read_text() and "`_known.md`" in (here / "README.md").read_text()
asked = json.loads((here / "questions.json").read_text())
assert "Only this folder" in (here / "README.md").read_text()
line = (here / "source/site/ci.yml").read_text().splitlines().index("  - run: probe the staging site") + 1
rows = [dict(question=q["id"], state="unknown", why="Cannot tell from the source") for q in asked["questions"]
        if q["id"] != "security.attack"]
rows.append(dict(question="security.attack", state="covered", why="Every merge probes staging",
                 evidence=[dict(kind="source", repo="site", path="ci.yml", line=line)]))
(here / "report.json").write_text(json.dumps(dict(look=asked["look"], answers=rows)))
print(json.dumps(dict(outcome="edited", model="local", usage=dict(input=0, output=0))))"""


class Container(unittest.TestCase):
    def test_an_approved_agent_examines_a_project_in_its_own_container(self):
        f = Factory()
        self.addCleanup(f.close)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        site = Path(folder.name).resolve() / "site"
        site.mkdir()
        (site / "ci.yml").write_text("steps:\n  - run: probe the staging site\n")
        for args in (("init", "-qb", "main"), ("add", "."), ("commit", "-qm", "Start")):
            subprocess.run(["git", "-c", "user.name=x", "-c", "user.email=x@example.com", *args], cwd=site, check=True)
        f("project.adopt", id="shop", repos=dict(site=str(site)), policy={})
        f("ontology.put", project="shop", id="late-opening", scope="shop", aliases=[], meaning="After six in the evening", source="Plan")
        self.assertTrue(f("commission")["qualified"])
        stamp = int(time.time())
        f("profile.put", id="reader", provider="external", roles=["foreman"], projects=["shop"], image=IMAGE,
          authorized=True, argv=["python3", "-ISc", SCRIPT], expires=stamp + 900)
        f("guardrail.watch", project="shop", profile="reader", revision=1, limit=1, seconds=120, until=stamp + 800)
        f("configure", expected=1, autonomous=True)
        f("tick")
        tasks = [t for t in f("list", kind="ticket") if t["title"] == "Find out what this project has covered"]
        self.assertEqual([t["state"] for t in tasks], ["completed"], tasks)
        view = f("quality.guardrails", project="shop")
        found = next(q for q in view["areas"]["security"]["questions"] if q["id"] == "security.attack")
        self.assertEqual((found["state"], found["respondent_kind"]), ("covered", "agent"))
        self.assertEqual((view["examination"]["due"], view["examination"]["approved"]["left"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
