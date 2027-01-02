"""How a project's own checks really ran. Synthetic histories, no network and no GitHub access."""
from datetime import datetime, timezone
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_guardrail_answers as shared
import test_guardrail_watch as watched
from test_guardrail_answers import ROOT, WORKFLOW, core

sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "scripts")]
try:
    import check_history as history
    import ci_history
    import github_app
    import guardrail_look
finally:
    del sys.path[:2]

DAY = 86400
AT = 1_790_000_000
SOURCE = dict(repo="shop/web", id=7, branch="main")


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ran(name, start, minutes, result="SUCCESS", workflow="CI", event="pull_request", created=None):
    return dict(__typename="CheckRun", name=name, conclusion=result, startedAt=iso(start),
                completedAt=iso(start + int(60 * minutes)) if result else None,
                checkSuite=dict(createdAt=iso(created or start), workflowRun=dict(event=event,
                                                                                workflow=dict(name=workflow))))


def rollup(rows):
    return dict(statusCheckRollup=dict(contexts=dict(totalCount=len(rows), nodes=rows)))


class World:
    """A repository on GitHub. By default its checks are quick, pass and are heeded."""

    def __init__(self, at=AT, weeks=8, changes=5):
        self.at, self.weeks, self.changes = at, weeks, changes
        self.branch, self.author = (lambda week, n: f"topic-{week}-{n}"), (lambda week, n: f"dev{n}")
        self.checks = lambda week, start: [ran("test", start, 10), ran("lint", start, 1)]
        self.main = lambda week, start: [ran("test", start, 10, event="push")]
        self.nightly, self.queue, self.asked, self.jobs, self.merged = [], 5, [], None, 7200
        self.earlier, self.private = lambda start: [], None

    def ask(self, query, variables):
        self.asked.append((query, variables))
        since = int(datetime.fromisoformat(variables["since"]).timestamp())
        week = round((self.at - since) / history.WEEK) - 1
        starts = [since + (n + 1) * DAY for n in range(self.changes)] if week < self.weeks else []
        return dict(
            repository=dict(databaseId=7, isPrivate=self.private, ref=dict(target=dict(history=dict(nodes=[
                dict(committedDate=iso(s), author=dict(user=dict(login="dev0")), **rollup(self.main(week, s)))
                for s in starts])))),
            search=dict(issueCount=len(starts), nodes=[
                dict(mergedAt=iso(s + self.merged), headRefName=self.branch(week, n), author=dict(login=self.author(week, n)),
                     commits=dict(nodes=[*(dict(commit=rollup(rows)) for rows in self.earlier(s)),
                                         dict(commit=rollup(self.checks(week, s)))])) for n, s in enumerate(starts)]))

    def rest(self, path):
        if "event=schedule" in path:
            return dict(workflow_runs=self.nightly)
        if "/jobs?" in path:
            return dict(jobs=self.jobs or [dict(name="test", workflow_name="CI", conclusion="success", run_attempt=1,
                                   created_at=iso(self.at - 900), started_at=iso(self.at - 900 + self.queue),
                                   completed_at=iso(self.at - 60))])
        return dict(workflow_runs=[dict(id=n, run_attempt=1, head_branch=self.branch(0, n), actor=dict(login=self.author(0, n)))
                                   for n in range(1, 13)])

    def read(self, **extra):
        return history.read(SOURCE, self.ask, **{**dict(rest=self.rest, at=self.at), **extra})


def noticed(result):
    return {(row["what"], row["check"]) for row in result["noticed"]}


class MachineTime(unittest.TestCase):
    """What machines worked for a change. Waiting less can take more of it, and in a private repository that can cost money."""

    def total(self, world):
        found = world.read()
        self.assertEqual({w["machine_minutes"] for w in found["weeks"] if w["read"]}, {found["machine_minutes"]})
        return found["machine_minutes"]

    def test_each_job_counts_in_full_minutes_and_so_does_what_runs_after_the_merge(self):
        world = World()
        self.assertEqual(self.total(world), 10 + 1 + 10)
        world.checks = lambda week, start: [ran("test", start, 2.1), ran("lint", start, .2), ran("skipped", start, 0, "SKIPPED"), ran("stopped", start, 4, "CANCELLED")]
        self.assertEqual(self.total(world), 3 + 1 + 0 + 4 + 10)
        world.main = lambda week, start: []
        self.assertEqual(self.total(world), 8)

    def test_a_check_that_moves_behind_the_merge_saves_nothing(self):
        world = World()
        world.checks = lambda week, start: [ran("lint", start, 1)]
        world.main = lambda week, start: [ran("test", start, 20, event="push")]
        self.assertEqual(self.total(world), 21)

    def test_it_is_counted_for_each_push(self):
        world = World()
        world.earlier = lambda start: [[ran("test", start - 900 * n, 10), ran("lint", start - 900 * n, 1)] for n in (3, 2, 1)]
        self.assertEqual(self.total(world), 21, "Somebody who pushes four times does not make the checks dearer.")

    def test_what_nobody_says_is_not_known_and_never_nothing(self):
        world = World()
        world.checks = lambda week, start: [dict(__typename="StatusContext", context="build", state="SUCCESS", createdAt=iso(start + 600))]
        found = world.read()
        self.assertEqual((found["state"], found["machine_minutes"]), ("read", None))
        self.assertEqual({w["machine_minutes"] for w in found["weeks"]}, {None})

    def test_nightly_runs_belong_to_no_change(self):
        world = World()
        world.checks = lambda week, start: [ran("test", start, 10), ran("nightly", start, 90, event="schedule")]
        self.assertEqual(self.total(world), 20)

    def test_more_of_it_stands_out_only_where_it_can_cost_money(self):
        for private, expected in ((True, [dict(what="more_machine_time", check=None, from_minutes=21, to_minutes=50)]), (False, []), (None, [])):
            with self.subTest(private=private):
                world = World()
                world.private = private
                # Four parts beside each other: nobody waits longer.
                world.checks = lambda week, start: [ran(f"part {n}", start, 10) for n in range(4)] if week < 3 else [ran("test", start, 10), ran("lint", start, 1)]
                found = world.read()
                self.assertEqual((found["noticed"], found["private"], found["machine_minutes"]), (expected, private, 50))


class Summary(unittest.TestCase):
    def test_a_healthy_history_raises_nothing(self):
        found = World().read()
        self.assertEqual((found["noticed"], found["not_read"], found["enough"]), ([], [], True))
        self.assertEqual((found["wait_minutes"], found["machine_wait"]), (10, dict(jobs=12, minutes=.1)))
        test, lint = found["checks"]
        self.assertEqual((test["check"], test["ran"], test["failed"], test["share_of_wait"]), ("CI / test", 40, 0, 1))
        self.assertEqual((lint["minutes"], lint["minutes_by_week"]), (1, [1] * 8))
        self.assertEqual([w["read"] for w in found["weeks"]], [5] * 8)
        self.assertLess(found["weeks"][0]["start"], found["weeks"][-1]["start"])

    def test_a_check_that_grew_until_it_was_most_of_the_wait_stands_out(self):
        world = World()
        # Week 0 is the newest. The short check also grew, but nobody waits for it.
        world.checks = lambda week, s: [ran("test", s, 20 + 15 * (7 - week)), ran("lint", s, 1 + (7 - week) / 2)]
        found = world.read()
        # Machines were free, so buying more would not have helped.
        self.assertEqual(noticed(found), {("slower", None), ("slower", "CI / test"), ("not_waiting_for_machines", None)})
        row = next(row for row in found["noticed"] if row["check"])
        self.assertEqual((row["from_minutes"], row["to_minutes"]), (27.5, 117.5))
        world.queue = 3600
        self.assertIn(("waiting_for_machines", None), noticed(world.read()))

    def test_a_little_slower_is_not_news(self):
        world = World()
        for minutes in (lambda week: 20 + (7 - week), lambda week: .2 + (7 - week) / 10):
            world.checks = lambda week, s: [ran("test", s, minutes(week))]
            self.assertEqual(world.read()["noticed"], [])

    def test_changes_merged_while_a_check_fails_every_time_stand_out(self):
        world = World()
        world.checks = lambda week, s: [ran("test", s, 10), ran("scan", s, 2, "FAILURE")]
        found = world.read()
        self.assertEqual(noticed(found), {("merged_while_failing", "CI / scan")})
        self.assertEqual((found["noticed"][0]["times"], found["noticed"][0]["of"]), (40, 40))
        # Merged before it was done is something else, and so is a failure that a second run on the commit settled.
        world.checks = lambda week, s: [ran("test", s, 10), ran("scan", s, 200, "FAILURE"), ran("slow", s, 1, None),
                                        ran("twice", s, 2, "FAILURE"), ran("twice", s, 2)]
        found = world.read()
        self.assertEqual(noticed(found), set())
        rows = {row["check"]: row for row in found["checks"]}
        self.assertEqual([rows["CI / " + name].get("merged_before_the_result") for name in ("scan", "slow", "test")],
                         [40, 40, None])
        self.assertEqual(rows["CI / twice"]["ran_twice_on_one_commit"], 40)

    def test_nightly_and_main_checks_that_keep_failing_stand_out(self):
        world = World()
        world.nightly = [dict(name="Nightly", conclusion="failure", created_at=iso(AT - n * DAY)) for n in range(14)]
        world.main = lambda week, s: [ran("deploy", s, 3, "FAILURE" if week < 2 else "SUCCESS", event="push")]
        found = world.read()
        self.assertEqual({(r["what"], r["check"], r["where"], r["times"], r["ever_passed"]) for r in found["noticed"]},
                         {("keeps_failing", "Nightly", "schedule", 14, False),
                          ("keeps_failing", "CI / deploy", "main", 10, True)})
        # One night that passed ends it. A check that is gone does not fail any more.
        world.nightly[0]["conclusion"] = "success"
        world.main = lambda week, s: [ran("old", s, 3, "FAILURE", event="push")] if week > 2 else []
        self.assertEqual(world.read()["noticed"], [])

    def test_a_short_history_says_so_and_shows_no_trend(self):
        world = World(weeks=2)
        world.checks = lambda week, s: [ran("test", s, 100 if week == 0 else 5)]
        found = world.read()
        self.assertEqual((found["enough"], found["noticed"]), (False, []))
        empty = World(weeks=0).read()
        self.assertEqual((empty["enough"], empty["wait_minutes"], empty["checks"]), (False, None, []))

    def waiting(self, *checks, **world):
        """What changes wait for when these checks run: name, start and length in minutes."""
        place = World()
        vars(place).update(world)
        place.checks = lambda week, s: [ran(name, s + int(60 * start), minutes, created=s) for name, start, minutes in checks]
        found = place.read()["waiting_for"]
        return found, {row["check"].removeprefix("CI / "): row for row in found["checks"]}

    def test_a_check_beside_a_longer_one_saves_nothing(self):
        found, rows = self.waiting(("test", 0, 20), ("browser", 0, 19), ("lint", 0, 1))
        self.assertEqual((found["commits"], found["wait_minutes"], found["nothing_ran_minutes"]), (10, 20, 0))
        # Without the longest one, a change still waits 19 minutes. Only both together help.
        self.assertEqual({k: (r["saves_minutes"], r["runs_past_half"], r["minutes"]) for k, r in rows.items()},
                         {"test": (1, 1, 20), "browser": (0, 1, 19)})

    def test_what_runs_one_after_another_saves_all_of_its_time(self):
        found, rows = self.waiting(("build", 0, 5), ("test", 5, 10), ("quick", 17, 1))
        self.assertEqual({k: (r["saves_minutes"], r["runs_past_half"]) for k, r in rows.items()},
                         {"build": (5, 0), "test": (10, 1), "quick": (1, 1)})
        self.assertEqual((list(rows), found["wait_minutes"], found["nothing_ran_minutes"]), (["test", "build", "quick"], 18, 2))

    def test_parts_of_one_run_count_together(self):
        found, rows = self.waiting(*((f"test ({n}/4)", 0, 20 - n) for n in range(1, 5)), ("lint", 0, 4), ("e2e", 0, 3))
        row, = rows.values()
        self.assertEqual((row["check"], row["parts"], row["saves_minutes"], row["minutes"]), ("CI / test (…)", 4, 15, 19))
        for name, kind in (("Tests, part 2 of 6", "Tests, part …"), ("unit (node 22.1, 3/10)", "unit (node …, …)"), ("e2e", "e2e"),
                           ("test (windows-latest, 20)", "test (windows-latest, …)"), ("Python 3.15t", "Python …t"), ("sha256", "sha256")):
            self.assertEqual(history._kind(name), kind)
        # One machine that is slower than the other is a check of its own.
        _, rows = self.waiting(("test (windows, 20)", 0, 9), ("test (linux, 20)", 0, 3))
        self.assertEqual([(r["check"], r["parts"], r["saves_minutes"]) for r in rows.values()], [("CI / test (windows, 20)", 1, 6)])

    def test_nobody_waits_for_what_still_runs_after_the_merge(self):
        found, rows = self.waiting(("test", 0, 10), ("long", 0, 60), ("after", 40, 10), merged=30 * 60)
        self.assertEqual((found["wait_minutes"], found["after_checks_minutes"]), (30, 20))
        self.assertEqual({k: (r["saves_minutes"], r["minutes"]) for k, r in rows.items()}, {"long": (20, 30)})
        found, rows = self.waiting(("test", 0, 10), merged=10 * 3600)
        self.assertEqual((found["wait_minutes"], found["after_checks_minutes"]), (10, 590))

    def test_only_the_last_commit_says_how_long_the_merge_took(self):
        # Two commits before it, hours earlier. Each was waited for, and only after the last one somebody could merge.
        found, _ = self.waiting(("test", 0, 10), merged=30 * 60, earlier=lambda start: [
            [ran("test", start - hours * 3600, 30)] for hours in (20, 10)])
        self.assertEqual((found["commits"], found["wait_minutes"], found["after_checks_minutes"]), (30, 23.3, 20))

    def test_only_what_is_usual_now_counts(self):
        world = World()
        # It was slow once, and one change in five waits a day for somebody's yes.
        world.checks = lambda week, s: [ran("test", s, 10 if week < 2 else 50),
                                        *([ran("approval", s, 110)] if (s // DAY) % 5 == 0 else [])]
        found = world.read()["waiting_for"]
        self.assertEqual((found["commits"], found["wait_minutes"]), (8, 10))
        self.assertEqual([r["check"] for r in found["checks"]], ["CI / test"])
        self.assertIsNone(World(changes=0).read()["waiting_for"])

    def test_steps_done_again_in_one_run_are_listed_without_names_of_people(self):
        world = World()
        def step(name, seconds, conclusion="success"):
            return dict(name=name, conclusion=conclusion, started_at=iso(AT - 800), completed_at=iso(AT - 800 + seconds))
        def job(name, *steps):
            return dict(name=name, workflow_name="CI", conclusion="success", run_attempt=1, created_at=iso(AT - 900),
                        started_at=iso(AT - 895), completed_at=iso(AT - 60), steps=list(steps))
        common = [step("Set up job", 30), step("Install", 90), step("Post Install", 20), step("Check out", 2), step("Maybe", 60, "skipped")]
        world.jobs = [job("unit", *common, step("Run", 300), step("Once", 100)), job("browser", *common, step("Run", 200)), job("lint", *common)]
        self.assertEqual(world.read()["repeated_steps"], [dict(step="Run", jobs=2, minutes_each=4.2), dict(step="Install", jobs=3, minutes_each=1.5)])
        # A step can be named after the branch or the person it ran for.
        world.branch = lambda week, n: "topic-secret"
        for job_ in world.jobs:
            job_["steps"].append(step("Deploy topic-secret for a@example.com", 60))
        self.assertIn(dict(step="Deploy … for …", jobs=3, minutes_each=1), world.read()["repeated_steps"])
        self.assertNotIn("repeated_steps", world.read(rest=None))

    def test_a_check_started_again_later_is_not_a_wait(self):
        world = World()
        world.checks = lambda week, s: [ran("test", s, 10), ran("report", s + 480, 5), ran("label", s + 6000, 1)]
        self.assertEqual(world.read()["wait_minutes"], 13)

    def test_names_of_branches_people_and_changes_stay_out(self):
        world = World()
        world.branch = lambda week, n: "test" if week == n == 0 else f"fix/login-{week}-{n}"
        world.checks = lambda week, s: [ran("test", s, 10), ran("mail sam@shop.test about #41", s, 1),
                                        ran(f"preview {world.branch(week, 1)} for dev1", s, 1)] if s == (
            AT - history.WEEK * (week + 1) + 2 * DAY) else [ran("test", s, 10)]
        found = json.dumps(world.read(), ensure_ascii=False)
        for name in ("fix/login", "dev1", "sam@", "#41", "topic"):
            self.assertNotIn(name, found)
        self.assertIn('"CI / test"', found)
        self.assertIn('"CI / preview … for …"', found)

    def test_what_could_not_be_read_is_never_a_quiet_week(self):
        def failing(week, code):
            world = World()

            def ask(query, variables):
                if len(world.asked) == week:
                    raise core.Error(code)
                return world.ask(query, variables)
            return ask
        for week, code in ((0, "no_access"), (2, "unavailable")):
            with self.assertRaisesRegex(core.Error, code):
                history.read(SOURCE, failing(week, code), at=AT)
        late = history.read(SOURCE, failing(5, "unavailable"), World().rest, AT)
        self.assertEqual((len(late["weeks"]), late["not_read"]), (5, ["older_weeks"]))
        # Without access to Actions the checks are still there.
        partial = World().read(rest=None)
        self.assertEqual((partial["not_read"], partial["machine_wait"]), (["scheduled_runs", "machine_wait"], None))
        self.assertEqual(len(partial["checks"]), 2)
        moved = World()
        with self.assertRaisesRegex(core.Error, "repository_changed"):
            history.read(dict(SOURCE, id=8), moved.ask, moved.rest, AT)
        for reply, code in ((dict(errors=[dict(type="FORBIDDEN")], data=dict(search=None)), "no_access"),
                            (dict(errors=[dict(message="timeout")]), "unavailable"), (dict(data=None), "unavailable"),
                            ([], "unavailable")):
            with self.assertRaisesRegex(core.Error, code):
                history.answer(reply)

    def test_a_commit_with_too_many_checks_says_that_some_are_missing(self):
        world = World()
        whole = world.ask

        def ask(query, variables):
            data = whole(query, variables)
            for node in data["search"]["nodes"]:
                node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["totalCount"] = 300
            return data
        self.assertEqual(history.read(SOURCE, ask, world.rest, AT)["not_read"], ["some_checks"])


class Command(unittest.TestCase):
    def run_it(self, *args, world=None, project=None):
        world, sent = world or World(at=core.now()), []

        def rpc(op, *, target=None, **given):
            sent.append((op, target, given))
            return dict(instance="here", result=project or dict(
                id="p", mirrors=dict(web="/x", notes="/y"), dependencies=dict(sources=dict(web=SOURCE))))
        out = io.StringIO()
        with patch.object(ci_history, "rpc", rpc), patch.object(sys, "argv", ["x", *args]), \
                patch.object(ci_history, "access", lambda source: (world.ask, world.rest)), \
                contextlib.redirect_stdout(out):
            code = ci_history.main()
        return code, json.loads(out.getvalue()), sent

    def test_it_previews_first_and_records_what_it_showed(self):
        code, shown, sent = self.run_it("--project", "p")
        self.assertEqual((code, [op for op, *_ in sent]), (0, ["record"]))
        rows = shown["result"]["repositories"]
        self.assertEqual((rows["web"]["state"], rows["notes"]["reason"]), ("read", "not_on_github"))
        _, shown, sent = self.run_it("--project", "p", "--record")
        self.assertEqual(sent[1], ("guardrail.history", "here",
                                   dict(project="p", repositories=shown["result"]["repositories"])))
        self.assertEqual(self.run_it("--project", "../p")[:2], (2, dict(schema=1, ok=False, reason="invalid_project")))

    def test_a_refusal_and_a_failure_are_told_apart(self):
        for reply, code in ((dict(message="Not Found", status="404"), "no_access"),
                            (dict(message="Oops", status="502"), "unavailable"), (None, "unavailable")):
            done = subprocess.CompletedProcess([], 1, json.dumps(reply).encode() if reply else b"", b"")
            with patch.object(subprocess, "run", return_value=done), self.assertRaisesRegex(core.Error, code):
                ci_history.access(SOURCE)[1]("/actions/runs")


class Report(watched.Watch):
    """The history reaches the report and the examining agent, and an answer has to rest on it."""

    def setUp(self):
        super().setUp()
        p = self.project()
        self.c.put("project", "p", dict(p, dependencies=dict(p.get("dependencies", {}), sources=dict(src=SOURCE))))

    def given(self, world=None, **changes):
        world = world or World(at=self.clock[0])
        return dict(src=dict(world.read(), **changes))

    def record(self, **extra):
        return self.c.call("guardrail.history", dict(dict(project="p", repositories=self.given()), **extra))

    def slow(self):
        world = World(at=self.clock[0])
        world.checks = lambda week, s: [ran("test", s, 20 + 15 * (7 - week))]
        return self.given(world)

    def folder(self, **extra):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "look"
        look = self.c.call("guardrail.look", dict(dict(project="p", output=str(root), all=True), **extra))
        return root, look["look"], json.loads((root / history.FILE).read_text())

    def test_the_report_finds_slow_checks_without_being_told(self):
        before = self.view()["check_history"]["src"]
        self.assertEqual((before["state"], before["why"]), ("unreadable", history.WHY["never_read"]))
        self.record(repositories=self.slow())
        found = self.view()["check_history"]["src"]
        self.assertEqual(found["waiting_for"]["checks"][0]["check"], "CI / test")
        self.assertEqual(found["state"], "read")
        self.assertIn(("slower", "CI / test"), noticed(found))

    def test_source_alone_never_answers_how_the_checks_did(self):
        for name in sorted(history.RESULTS):
            self.answer(name, "covered", evidence=[self.cite()])
            self.assertEqual(self.question(name)["state"], "unknown")
            self.answer(name, "missing")
            self.assertEqual(self.question(name)["state"], "unknown")
            self.answer(name, "partial", evidence=[self.ran()])
            self.assertEqual(self.question(name)["state"], "partial")
            self.answer(name, "not_needed")
            self.assertEqual(self.question(name)["state"], "not_needed")

    def test_the_history_is_no_evidence_for_anything_else(self):
        self.record(repositories=self.slow())
        ref = self.folder()[2]["ref"]
        for name in ("shipping.undo", "running.alarms", "security.attack"):
            with self.subTest(name), self.assertRaisesRegex(core.Error, "nothing else") as caught:
                self.answer(name, "covered", evidence=[self.ran(ref=ref, caught="nothing")])
            self.assertEqual(caught.exception.code, "invalid_evidence")
        # A question that the project asks in place of one of the two is about the same thing.
        own = dict(ask="Do the checks end before lunch?", evidence=[self.ran(ref=ref, caught="nothing")])
        with self.assertRaises(core.Error):
            self.answer("shipping.by-lunch", "partial", **own)
        self.answer("shipping.by-lunch", "partial", replaces="shipping.keeps-up", **own)
        # An agent that works alone may cite what it was given, but not for everything.
        self.autonomous()
        self.grant()
        self.tick(DAY + 1)
        rows = [self.row("shipping.undo", "covered", evidence=[dict(kind="run", ref=ref)])]
        self.finish(rows)
        self.assertEqual(self.closed["examined"]["refusals"], ["invalid_evidence"])
        self.assertEqual(self.question("shipping.undo")["state"], "unknown")

    def test_options_without_a_result_are_refused_with_the_reason(self):
        for name in sorted(history.RESULTS):
            for state in ("partial", "missing"):
                with self.subTest(name, state=state), self.assertRaisesRegex(core.Error, "only a result") as caught:
                    self.answer(name, state, evidence=[self.cite()], options=[
                        dict(id="split", title="Split the tests", tradeoffs="More machines", spending="none")])
                self.assertEqual(caught.exception.code, "result_required")

    def test_an_agent_that_works_alone_can_cite_the_history_it_was_given(self):
        self.record(repositories=self.slow())
        self.autonomous()
        self.grant()
        self.assertEqual(len(self.tick()), 1)
        row = self.row("shipping.keeps-up", "partial", evidence=[dict(kind="run", ref="@")])
        made_up = self.row("shipping.acted-on", "covered", evidence=[dict(kind="run", ref="check-history:made-up")])

        def check(path):
            page = json.loads((path / history.FILE).read_text())
            self.assertIn(("slower", "CI / test"), noticed(page["repositories"]["src"]))
            row["evidence"][0]["ref"] = page["ref"]
            report = json.loads((path / "report.json").read_text())
            (path / "report.json").write_text(json.dumps(dict(report, answers=[row, made_up])))
        self.finish([row], check=check)
        found = self.question("shipping.keeps-up")
        self.assertEqual((found["state"], found["evidence"][0]["status"]), ("partial", "holds"))
        self.assertEqual(self.closed["examined"]["refusals"], ["not_seen_here"])
        self.clock[0] += 31 * DAY
        self.assertEqual(self.question("shipping.keeps-up")["next"], "recheck")
        self.assertEqual(self.view()["check_history"]["src"]["why"], history.WHY["old"])

    def test_a_history_that_cannot_be_read_is_given_as_that(self):
        root, _, page = self.folder()
        self.assertEqual(page["repositories"]["src"]["why"], history.WHY["never_read"])
        self.assertNotIn("ref", page)
        guide = (root / "README.md").read_text()
        self.assertTrue(all(name in guide for name in (history.FILE, *history.RESULTS)))
        self.record(repositories=dict(src=history.unreadable("no_access", at=self.clock[0])))
        self.assertEqual(self.folder()[2]["repositories"]["src"]["why"], history.WHY["no_access"])

    def test_only_news_makes_an_agent_look_again(self):
        self.autonomous()
        self.grant()
        self.tick()
        self.finish(self.rows())
        self.assertEqual(self.view()["examination"]["due"], 0)
        self.record()
        self.assertEqual(self.view()["examination"]["due"], len(history.RESULTS))
        self.assertEqual(len(self.tick(DAY + 1)), 1)
        self.finish([self.row(q, "unknown") for q in history.RESULTS])
        self.record()
        self.assertEqual(self.view()["examination"]["due"], 0)
        self.record(repositories=self.slow())
        self.assertEqual(self.view()["examination"]["due"], len(history.RESULTS))

    def test_one_failed_read_does_not_replace_a_good_one(self):
        self.record(repositories=self.slow())
        self.record(repositories=dict(src=history.unreadable("unavailable", at=self.clock[0])))
        self.assertEqual(self.view()["check_history"]["src"]["state"], "read")
        self.clock[0] += 31 * DAY
        self.record(repositories=dict(src=history.unreadable("no_access", at=self.clock[0])))
        self.assertEqual(self.view()["check_history"]["src"]["why"], history.WHY["no_access"])

    def test_only_a_plain_summary_of_this_project_is_taken(self):
        good = self.given()
        for bad in ({}, dict(other=good["src"]), dict(src=dict(good["src"], at=self.clock[0] + 999)),
                    dict(src=dict(good["src"], noticed=[dict(what="great")])), dict(src=dict(state="read")),
                    dict(src=dict(good["src"], checks=[dict(check="x" * 200)])),
                    dict(src=dict(good["src"], checks=[dict(check="ghp_" + "a1B2" * 9)])),
                    dict(src=dict(state="unreadable", at=self.clock[0], reason="because"))):
            with self.assertRaisesRegex(core.Error, "invalid_check_history"):
                self.record(repositories=bad)
        self.assertEqual(self.c.all(history.KIND), [])


class Access(watched.Watch):
    """The factory reads with the GitHub access a project already has, and asks for no more."""

    def setUp(self):
        super().setUp()
        p = self.project()
        self.c.put("project", "p", dict(p, dependencies=dict(p.get("dependencies", {}), sources=dict(src=SOURCE))))
        self.world, self.wanted = World(at=self.clock[0]), []
        self.app()
        self.enterContext(patch.object(github_app, "graphql", self.graphql))
        self.enterContext(patch.object(github_app, "api", self.api))

    def app(self, actions=("checks",), granted=dict(checks="read")):
        self.c.put("github_app", "source", dict(project="p", repo="src", enabled=True, actions=list(actions),
                                                github=dict(permissions=granted)),
                   self.c.get("github_app", "source", {}).get("rev", 0))

    def graphql(self, c, app, query, variables, permissions):
        self.wanted.append(permissions)
        return dict(data=self.world.ask(query, variables))

    def api(self, c, app, method, path, permissions):
        self.assertEqual((method, permissions), ("GET", dict(actions="read")))
        return self.world.rest(path)

    def test_the_factory_reads_a_new_project_by_itself_before_the_first_look(self):
        self.world.checks = lambda week, s: [ran("test", s, 20 + 15 * (7 - week))]
        self.autonomous()
        self.grant()
        self.tick()
        self.finish(self.rows(), check=lambda path: self.assertIn("slower", (path / history.FILE).read_text()))
        self.assertIn(("slower", "CI / test"), noticed(self.view()["check_history"]["src"]))
        self.assertEqual(self.wanted, [dict.fromkeys(("checks", "contents", "pull_requests", "statuses"), "read")] * 8)
        # Once a day is enough.
        history.refresh(self.c, self.project())
        self.assertEqual(len(self.wanted), 8)

    def test_it_uses_only_what_was_granted(self):
        found = self.c.call("guardrail.history", dict(project="p"))["src"]
        self.assertEqual((found["state"], found["not_read"]), ("read", ["scheduled_runs", "machine_wait"]))
        self.assertNotIn("workflowRun", self.world.asked[0][0])
        self.app(granted=dict(checks="read", actions="read"))
        self.assertEqual(self.c.call("guardrail.history", dict(project="p"))["src"]["not_read"], [])
        # An app that may not read checks is not asked. What it read before still counts.
        self.app(actions=("fetch",))
        self.assertEqual(self.c.call("guardrail.history", dict(project="p"))["src"]["state"], "read")
        self.assertEqual(len(self.wanted), 16)

    def test_no_agent_starts_when_the_approval_ends_while_the_history_is_read(self):
        def stopped(c, app, query, variables, permissions):
            if not self.wanted:
                self.c.call("guardrail.watch", dict(project="p", stop=True))
            return self.graphql(c, app, query, variables, permissions)
        self.autonomous()
        self.grant()
        self.tick()
        started = []
        with patch.object(github_app, "graphql", stopped), self.assertRaisesRegex(core.Error, "look_not_approved"):
            self.finish(self.rows(), check=started.append)
        self.assertEqual((len(self.wanted), started), (8, []))

    def test_a_refusal_does_not_stop_the_examination(self):
        def refuse(*args):
            raise core.Error("http_403")
        self.autonomous()
        self.grant()
        self.tick()
        with patch.object(github_app, "graphql", refuse):
            self.finish(self.rows())
        self.assertEqual(self.closed["state"], "completed")
        self.assertEqual(self.view()["check_history"]["src"]["why"], history.WHY["no_access"])


def load_tests(loader, tests, pattern):
    """Report and Access borrow the setup of Watch, not its tests."""
    own = unittest.TestSuite()
    for case in (MachineTime, Summary, Command, Report, Access):
        own.addTests(case(name) for name in vars(case) if name.startswith("test_"))
    return own


if __name__ == "__main__":
    unittest.main()
