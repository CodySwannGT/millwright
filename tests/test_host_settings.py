"""Settings that only the code host can show, as evidence in the readiness report. Offline, synthetic hosts."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_guardrail_watch as watching
from test_guardrail_answers import ROOT, answers, core, corrections

sys.path.insert(0, str(ROOT / "engine"))
try:
    import github_app
    import guardrail_look
    import host_settings
finally:
    sys.path.pop(0)

DAY = 86400
GATE, NAMED = "shipping.gate", dict(kind="host", repo="src", setting="merge.checks")
CHECKS = dict(NAMED, value=["build"])  # Without a look, the value that was seen is part of the citation.


def classic(*names, level="everyone"):
    return dict(name="main", protected=True, protection=dict(enabled=True, required_status_checks=dict(
        enforcement_level=level, contexts=list(names), checks=[dict(context=n, app_id=1) for n in names])))


def rule(*names):
    return dict(type="required_status_checks", parameters=dict(required_status_checks=[dict(context=n) for n in names]))


def approvals(count):
    return dict(type="pull_request", parameters=dict(required_approving_review_count=count))


OPEN = dict(name="main", protected=False, protection=dict(enabled=False, required_status_checks=dict(
    enforcement_level="off", contexts=[], checks=[])))


class Host(watching.Watch):
    """The tests of the base class run there. Here it only lends its clock, its agent and its project."""
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.asked = Path(folder.name).resolve(), []
        self.branch, self.rules, self.problem = classic("build"), [], None
        fake = patch.object(github_app, "api", self.api)
        fake.start()
        self.addCleanup(fake.stop)
        self.connect()

    def api(self, c, app, method, path, permissions, body=None):
        self.assertEqual((method, permissions, body), ("GET", {"contents": "read"}, None))
        self.asked.append(path)
        if self.problem:
            raise core.Error(self.problem)
        return self.branch if path == "/branches/main" else self.rules

    def connect(self, **extra):
        self.c.put("github_app", "code", dict(dict(project="p", repo="src", branch="main", enabled=True, actions=["checks"],
                                                   github=dict(permissions=dict(contents="read", checks="read"))), **extra))

    def look(self, name="look"):
        given = self.c.call("guardrail.look", dict(project="p", output=str(self.root / name), all=True))
        return json.loads((Path(given["output"]) / "questions.json").read_text())

    def values(self):
        return {name: row.get("value", "unreadable") for (_, name), row in
                host_settings.current(self.c, self.project()).items()}

    def read(self):
        self.clock[0] += 7200
        host_settings.refresh(self.c, self.project())
        return self.values()

    def gate(self):
        found = self.question(GATE)
        return found["state"], found["reason"], found["next"]


class Settings(Host):
    def test_an_agent_gets_the_settings_and_a_switched_off_check_changes_the_answer_without_a_commit(self):
        host = self.look()["host"]["src"]
        self.assertEqual({r["setting"]: r["value"] for r in host["settings"]}, {"merge.checks": ["build"], "merge.skip": "nobody"})
        self.assertEqual(sorted(n for names in host["unreadable"].values() for n in names),
                         ["dependencies.alerts", "merge.approvals", "secrets.push", "secrets.scan"])
        self.answer(GATE, "covered", evidence=[CHECKS])
        self.assertEqual(self.gate(), ("covered", "recorded", None))
        item, = [i for i in self.question(GATE)["evidence"] if i["kind"] == "host"]
        self.assertEqual((item["value"], item["grade"], item["status"]), (["build"], "declared", "holds"))
        self.assertNotIn("mark", item)
        self.branch = OPEN
        self.clock[0] += DAY - 60
        host_settings.schedule(self.c)
        self.assertEqual(self.gate(), ("covered", "recorded", None))
        self.clock[0] += 120
        host_settings.schedule(self.c)
        self.assertEqual(self.gate(), ("unknown", "evidence_changed", "recheck"))

    def test_what_the_connection_may_not_see_is_unreadable_and_never_off(self):
        for problem in host_settings.REFUSED:
            self.problem = problem
            self.assertEqual(set(self.read().values()), {"unreadable"}, problem)
        host = self.look()["host"]["src"]
        self.assertEqual(host["settings"], [])
        self.assertEqual(sum(map(len, host["unreadable"].values())), len(host_settings.SETTINGS))
        with self.assertRaises(core.Error) as caught:
            self.answer(GATE, "covered", evidence=[CHECKS])
        self.assertEqual(caught.exception.code, "setting_unreadable")
        self.assertEqual(self.question(GATE)["state"], "unknown")

    def test_losing_the_right_to_read_ends_the_evidence_at_once_and_a_bad_moment_does_not(self):
        self.read()
        self.answer(GATE, "covered", evidence=[CHECKS])
        self.problem = "github_unavailable"
        self.read()
        self.assertEqual(self.gate(), ("covered", "recorded", None))
        self.clock[0] += host_settings.GOOD
        self.read()
        self.assertEqual(self.gate(), ("unknown", "evidence_expired", "recheck"))
        self.assertIn("It was read too long ago", self.look()["host"]["src"]["unreadable"])
        with self.assertRaises(core.Error) as caught:
            self.answer(GATE, "covered", evidence=[CHECKS])
        self.assertEqual(caught.exception.code, "setting_unreadable")
        self.problem = None
        self.read()
        self.assertEqual(self.gate(), ("covered", "recorded", None))
        self.problem = "http_403"
        self.read()
        self.assertEqual(self.gate(), ("unknown", "evidence_unavailable", "recheck"))

    def test_without_a_connection_nothing_is_asked_and_the_report_says_why(self):
        self.read()
        for number, change in enumerate((dict(enabled=False), dict(project="other"), dict(repo="other"),
                                         dict(github=dict(permissions=dict(issues="read"))))):
            self.connect(**change)
            self.asked.clear()
            self.assertEqual((set(self.read().values()), self.asked), ({"unreadable"}, []))
            self.assertIn("The factory is not connected to the host of this repository",
                          self.look(f"look{number}")["host"]["src"]["unreadable"])

    def test_a_setting_that_is_switched_on_reopens_an_answer_that_did_not_know_it(self):
        self.branch = OPEN
        self.read()
        self.answer(GATE, "missing", importance="high")
        self.assertEqual(self.gate(), ("missing", "recorded", "offer"))
        self.rules = [rule("build")]
        self.read()
        self.assertEqual(self.gate(), ("missing", "new_signal", "recheck"))
        self.assertEqual(self.question(GATE)["leads"], [dict(property="merge.checks", repositories=["src"])])
        self.answer(GATE, "missing", importance="high")
        self.assertEqual(self.gate(), ("missing", "recorded", "offer"))

    def send(self, given, *rows):
        path = self.root / "report.json"
        path.write_text(json.dumps(dict(look=given["look"], answers=list(rows))))
        return self.c.call("guardrail.record", dict(project="p", report=str(path)))

    def test_what_changes_while_somebody_looks_is_no_part_of_their_answer(self):
        """A look by hand can take a day, and the daily reading comes in between."""
        given = self.look()
        self.branch = OPEN
        self.read()
        self.assertEqual([r["code"] for r in self.send(given, self.row(GATE, "covered", evidence=[NAMED]))["refused"]], ["stale_source"])
        self.assertEqual(self.question(GATE)["state"], "unknown")
        given = self.look("second")
        self.branch = classic("build")
        self.read()
        self.assertEqual(self.send(given, self.row(GATE, "missing", importance="high"))["refused"], [])
        self.assertEqual(self.gate(), ("missing", "new_signal", "recheck"))
        # A reading that says the same again changes nothing.
        given = self.look("third")
        self.read()
        self.assertEqual(self.send(given, self.row(GATE, "covered", evidence=[NAMED]))["refused"], [])
        self.assertEqual(self.gate(), ("covered", "recorded", None))

    def test_a_look_reads_the_settings_again_however_short_ago_it_was(self):
        value = lambda name: {r["setting"]: r["value"] for r in self.look(name)["host"]["src"]["settings"]}.get("merge.checks")
        self.assertEqual(value("one"), ["build"])
        self.branch = OPEN
        self.clock[0] += 60
        self.assertEqual(value("two"), [])
        # A bad moment is tried again, too.
        self.problem, self.branch = "github_unavailable", classic("lint")
        self.assertEqual(value("three"), [])
        self.problem = None
        self.assertEqual(value("four"), ["lint"])

    def test_when_the_host_does_not_answer_one_question_is_enough(self):
        names = ["a", "b", "c"]
        for name in names:
            self.c.put("github_app", name, dict(self.c.need("github_app", "code"), repo=name))
        project = dict(self.project(), mirrors=dict.fromkeys(names, "x"))
        for self.problem, asked in (("github_unavailable", 1), ("http_429", 1), ("http_502", 1), ("http_404", 3), (None, 6)):
            self.asked.clear()
            host_settings.refresh(self.c, project)
            self.assertEqual(len(self.asked), asked, self.problem)

    def test_a_setting_that_was_read_too_long_ago_was_not_seen(self):
        self.read()
        self.problem = "github_unavailable"
        self.clock[0] += host_settings.GOOD
        given = self.look()
        self.assertEqual(given["host"]["src"]["settings"], [])
        self.assertEqual(self.question(GATE)["leads"], [])
        self.assertEqual(self.send(given, self.row(GATE, "missing", importance="high"))["refused"], [])
        self.assertEqual(self.gate(), ("missing", "recorded", "offer"))
        self.problem = None
        self.read()
        self.assertEqual(self.gate(), ("missing", "new_signal", "recheck"))

    def test_what_nobody_was_shown_cannot_be_cited(self):
        self.problem = "http_403"
        given = self.look()
        self.problem = None
        self.read()
        self.assertEqual([r["code"] for r in self.send(given, self.row(GATE, "covered", evidence=[NAMED]))["refused"]], ["stale_source"])

    def test_a_look_that_an_older_version_began_is_read_as_before(self):
        given = self.look()
        held = self.c.need(guardrail_look.KIND, "p")
        del held["host"]
        self.c.put(guardrail_look.KIND, "p", held)
        self.assertEqual(self.send(given, self.row(GATE, "covered", evidence=[NAMED]))["refused"], [])

    def test_everything_that_must_pass_before_a_merge_counts(self):
        unseen = "unreadable"
        for rules, checks, skip in (
                ([dict(type="workflows", parameters=dict(workflows=[dict(path=".github/workflows/ci.yml", repository_id=1)]))], ["workflow .github/workflows/ci.yml"], unseen),
                ([dict(type="code_scanning", parameters=dict(code_scanning_tools=[dict(tool="CodeQL", alerts_threshold="errors")]))], ["code scanning by CodeQL"], unseen),
                ([dict(type="required_deployments", parameters=dict(required_deployment_environments=["staging"]))], ["deployment to staging"], unseen),
                ([dict(type="code_quality", parameters=dict(severity="errors")), rule("build")], ["build", "code quality"], unseen),
                ([dict(type="deletion"), dict(type="non_fast_forward"), dict(type="merge_queue", parameters=dict(merge_method="SQUASH"))], [], "everybody"),
                # A kind of rule from after this version may be a check. Nobody is told that there is none.
                ([dict(type="something_new")], unseen, unseen), ([dict(type="something_new"), rule("build")], ["build"], unseen)):
            self.branch, self.rules = dict(OPEN, protected=True), rules
            found = self.read()
            self.assertEqual((found["merge.checks"], found["merge.skip"]), (checks, skip), rules)
        self.branch, self.rules = classic("build"), [dict(type="something_new")]
        self.assertEqual({k: v for k, v in self.read().items() if k != "merge.approvals" and k.startswith("merge")}, {"merge.checks": ["build"], "merge.skip": unseen})

    def test_each_way_to_protect_a_branch(self):
        cases = (
            (OPEN, [], [], "everybody", 0),
            (classic("build", "lint", level="non_admins"), [], ["build", "lint"], "administrators", "unreadable"),
            (classic("build", level="off"), [], [], "everybody", "unreadable"),
            # Who may go around a rule is shown only to those who can change it.
            (dict(OPEN, protected=True), [rule("scan"), approvals(2), approvals(1)], ["scan"], "unreadable", 2),
            (dict(OPEN, protected=True), [approvals(1)], [], "everybody", 1),
            (classic("build"), [rule("scan"), approvals(1)], ["build", "scan"], "unreadable", 1),
            (classic("build"), [approvals(0)], ["build"], "nobody", "unreadable"),
            (dict(name="main", protected=True), [], [], "everybody", "unreadable"),
        )
        for self.branch, self.rules, checks, skip, others in cases:
            found = self.read()
            self.assertEqual((found["merge.checks"], found["merge.skip"], found["merge.approvals"]), (checks, skip, others),
                             (self.branch, self.rules))

    def test_an_answer_nobody_understands_keeps_the_last_reading(self):
        before = self.read()
        for branch, rules in (([], []), (dict(classic("x"), protected="yes"), []), (classic("x"), [dict(type="required_status_checks")]),
                              (classic("x"), [dict(type="pull_request", parameters=[])])):
            self.branch, self.rules = branch, rules
            now = self.read()
            if self.c.get("host_settings", host_settings.key("p", "src"))["problem"] == "github_target_changed":
                self.assertEqual(set(now.values()), {"unreadable"})
                self.branch, self.rules = classic("build"), []
                self.assertEqual(self.read(), before)
            else:
                self.assertEqual(now, before)

    def test_a_private_looking_check_name_is_not_repeated(self):
        name = "deploy " + "AK" + "IA" + "B" * 16
        self.branch = classic(name)
        self.assertNotIn(name, json.dumps(self.look()["host"]))

    def test_it_reads_once_a_day_only_for_a_project_that_somebody_examines(self):
        host_settings.schedule(self.c)
        self.assertEqual(self.asked, [])
        self.look()
        host_settings.schedule(self.c)
        self.assertEqual(len(self.asked), 2)
        self.asked.clear()
        self.look("again")
        self.assertEqual(len(self.asked), 2)
        self.clock[0] += DAY
        host_settings.schedule(self.c)
        host_settings.schedule(self.c)
        self.assertEqual(len(self.asked), 4)
        self.problem = "github_unavailable"
        self.clock[0] += DAY
        host_settings.schedule(self.c)
        host_settings.schedule(self.c)
        self.assertEqual(len(self.asked), 5)
        self.problem = None
        self.connect(actions=["fetch"])
        host_settings.schedule(self.c)
        self.assertEqual(len(self.asked), 7)

    def test_one_pass_reads_one_repository_and_the_factory_does_it_by_itself(self):
        self.look()
        p = self.project()
        self.c.put("project", "p", dict(p, mirrors=dict(p["mirrors"], web=p["mirrors"]["src"])))
        self.c.put("github_app", "web", dict(self.c.need("github_app", "code"), id="web", repo="web"))
        self.asked.clear()
        self.clock[0] += DAY
        host_settings.schedule(self.c)
        self.assertEqual(len(self.asked), 2)
        self.c.call("tick", {})
        self.assertEqual(len(self.asked), 4)

    def test_an_agent_that_works_alone_gets_a_fresh_reading_and_may_cite_it(self):
        self.grant()
        self.autonomous()
        self.tick()
        given = self.finish([self.row(GATE, "covered", evidence=[NAMED])])
        self.assertEqual(given["host"]["src"]["settings"][0]["value"], ["build"])
        self.assertIn("`unreadable` names settings", given["guide"])
        self.assertEqual(self.gate(), ("covered", "recorded", None))

    def test_only_a_listed_setting_can_be_cited(self):
        self.read()
        for change, code in ((dict(setting="merge.everything"), "invalid_evidence"), (dict(repo="other"), "invalid_evidence"),
                             (dict(repo=["src"]), "invalid_evidence"), (dict(value=["lint"]), "stale_source"),
                             (dict(mark="x"), "invalid_evidence"), (dict(setting="secrets.scan"), "setting_unreadable")):
            with self.assertRaises(core.Error) as caught:
                self.answer(GATE, "covered", evidence=[dict(CHECKS, **change)])
            self.assertEqual(caught.exception.code, code, change)
        with self.assertRaises(core.Error) as caught:
            self.answer(GATE, "covered", evidence=[NAMED])
        self.assertEqual((caught.exception.code, caught.exception.message), ("invalid_evidence", "host takes repo, setting, value."))
        runs = dict(when=["merge"], stops=True, skippable=False)
        self.answer(GATE, "covered", evidence=[dict(CHECKS, runs=runs), dict(CHECKS, setting="merge.skip", value="nobody")])
        self.assertEqual(self.question(GATE)["when"], ["merge"])
        given, reply = self.look(), []
        for odd in (dict(NAMED, repo=["src"]), dict(NAMED, setting=None), dict(NAMED, setting="merge.everything")):
            reply += [(r["code"]) for r in self.send(given, self.row(GATE, "covered", evidence=[odd]))["refused"]]
        self.assertEqual(reply, ["invalid_evidence"] * 3)

    def test_two_settings_of_one_repository_are_two_findings(self):
        """A person's answer stands against what they knew. Another setting is news, and the same one read again is not."""
        self.read()
        one, other = (answers.host_settings.cite(host_settings.current(self.c, self.project()), i) for i in (CHECKS, dict(CHECKS, setting="merge.skip", value="nobody")))
        names = [corrections.identity(i) for i in (one, dict(one, at=one["at"] + 5), dict(one, mark="x"), dict(other, mark=one["mark"]))]
        self.assertEqual((names[0], len(set(names))), (names[1], 3))
        # An older version tells them apart as well. It looks at these fields and knows no `setting`.
        for item in (one, other, dict(kind="run", ref="https://ci.example.com/7", caught="nothing", at=1, until=2)):
            self.assertEqual(corrections.identity(item), core.digest([item.get(k) for k in (
                "kind", "repo", "path", "mark", "id", "ref", "caught", "from", "note")]))

    def test_an_older_version_reads_the_same_record_as_a_dated_result(self):
        self.read()
        self.answer(GATE, "covered", evidence=[CHECKS])
        saved, = self.c.get("guardrail_answer", answers.key("p", GATE))["evidence"]
        self.assertEqual((saved["caught"], saved["until"] - saved["at"], "value" in saved), ("nothing", host_settings.GOOD, False))
        old = answers._observe(dict(saved, kind="run"), {}, ({}, set()), set(), {}, set(), {})
        self.assertEqual((old["status"], old["grade"]), ("holds", "declared"))
        self.clock[0] += host_settings.GOOD
        self.assertEqual(answers._observe(dict(saved, kind="run"), {}, ({}, set()), set(), {}, set(), {})["status"], "expired")


def load_tests(loader, tests, pattern):
    # Without the tests of the borrowed base class. They run in their own module.
    return unittest.TestSuite(Settings(name) for name in vars(Settings) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
