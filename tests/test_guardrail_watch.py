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
    import agents
    import guardrail_look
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

    def finish(self, rows=(), state="completed"):
        """Stand in for the container: hand out the folder, take back this report, close the ticket."""
        task, = [t for t in self.c.all("ticket") if standing.examines(t) and t["state"] == "submitted"]
        given = {}

        def launch(c, t, workspace, slot):
            path = Path(workspace["paths"]["look"])
            given.update(json.loads((path / "questions.json").read_text()), guide=(path / "README.md").read_text())
            (path / "report.json").write_text(json.dumps(dict(look=given["look"], answers=list(rows))))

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
            recorded=2, refused=1, unanswered=len(shared.QUESTIONS) - 2, refusals=["run_not_seen"]))
        self.assertEqual(len(given["questions"]), len(shared.QUESTIONS))
        self.assertNotIn("git -C", given["guide"])
        self.assertEqual(self.question("security.attack")["state"], "covered")
        self.assertEqual(self.question("running.alarms")["revision"], 0)
        self.assertEqual(self.view()["examination"]["approved"]["left"], 2)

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


SCRIPT = """import json, pathlib, sys
data = json.load(sys.stdin)
here = pathlib.Path("look")
assert data["role"] == "foreman" and list(pathlib.Path().iterdir()) == [here]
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
