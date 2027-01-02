"""A project's check that can never pass is named at once, and costs a ticket one try at most."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_faults as shared
from test_control import git, patch as diff, repo

import agents
import blind_checks
import delivery_checks
import ticket_voice
import work

READ = "page = open('web/page').read()\n"
LOOK = ["python3", "-ISc", READ + "report_case('the page is new', page == 'new\\n')"]
GOOD = dict(id="look", argv=LOOK, cases=["the page is new"])
MUTE = dict(id="look", argv=LOOK)
SCRIPT = dict(id="script", argv=["sh", "check.sh"], cases=["the page is new"])
SUITE = dict(id="suite", argv=["python3", "-m", "unittest"], minimum=1)


def launch(artifact, policy, command, cwd=".", **_):
    """As in the container, only without one. What a Python program reports is real. Any other program just ends well."""
    if command[0] != "python3" or not command[1].startswith("-"):
        return 0, "ok 1 - the page is new\n"
    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder).resolve()
        subprocess.run(["tar", "xf", artifact, "-C", folder], check=True)
        command = [part.replace("/tmp/app", str(folder)).replace("/input.tar", str(artifact)) for part in command[1:]]
        done = subprocess.run([sys.executable, *command], cwd=folder / cwd, capture_output=True, text=True,
                              env=dict(os.environ, TMPDIR=str(folder.parent)))
    return done.returncode, done.stdout + done.stderr


class Blind(shared.Case):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(delivery_checks, "launch", launch))
        self.enterContext(patch.object(delivery_checks, "remove", lambda *_: None))
        real, self.sessions = agents.launch, []
        self.enterContext(patch.object(agents, "launch", lambda c, t, *a: self.sessions.append(t["id"]) or real(c, t, *a)))

    def adopt(self, *checks, **more):
        repo(self.root / "shop", {"page": "old\n"})
        return self.c.call("project.adopt", dict(
            id="shop", repos={"web": str(self.root / "shop")}, policy=dict(checks=list(checks), **more)))

    def policy(self, *checks, **more):
        return self.c.call("project.policy", dict(project="shop", expected=self.c.need("project", "shop")["rev"],
                                                  policy=dict(checks=list(checks), **more)))

    def run_it(self):
        self.ticket("shop")
        self.c.call("run", dict(ticket="shop-1"))
        return self.t("shop")

    def health(self):
        report = self.c.call("health", {})
        self.assertNotIn("never_pass", str(report["alerts"]))  # An alert would hold up updates of the whole factory.
        return [(row["project"], row["check"], row["reason"]) for row in report.get("never_pass", [])]

    def readiness(self):
        return self.c.call("mission.status", dict(project="shop")).get("never_pass")

    def page(self):
        return git(self.root / "home/repos/shop/web.git", "show", "main:page")

    def test_whoever_sets_such_a_check_hears_it_at_once(self):
        found = self.adopt(MUTE, SCRIPT)["never_pass"]
        self.assertEqual(self.readiness(), found)
        self.assertEqual([(row["check"], row["reason"]) for row in found], [("look", "no_cases"), ("script", "unreadable")])
        self.assertEqual(self.health(), [("shop", "look", "no_cases"), ("shop", "script", "unreadable")])
        self.assertEqual([row["check"] for row in self.policy(GOOD, SCRIPT)["never_pass"]], ["script"])
        self.assertNotIn("never_pass", self.c.need("project", "shop"))
        self.assertNotIn("never_pass", self.policy(GOOD, dict(MUTE, id="other", minimum=1)))
        self.assertEqual((self.health(), self.readiness()), ([], None))

    def test_what_is_said_about_a_check_is_true(self):
        """Each of them runs here on a right page, and passes exactly when nothing is said against it."""
        sources = self.root / "sources.tar"
        test = b"import shop, unittest\nclass A(unittest.TestCase):\n    def test_a(self): self.assertEqual(shop.opens(), 9)\n"
        sources.write_bytes(delivery_checks.tar({"web/page": (0o644, b"new\n"), "test_x.py": (0o644, test),
                                                 "shop.py": (0o644, b"def opens():\n    return 9\n")}))
        can = GOOD, dict(MUTE, minimum=1), SUITE, dict(SUITE, argv=[*SUITE["argv"], "-v"])
        never = (MUTE, dict(MUTE, minimum=0), SCRIPT, dict(SCRIPT, minimum=1), dict(SUITE, minimum=0),
                 dict(SUITE, argv=[*SUITE["argv"], "test_x"]), dict(GOOD, argv=["python3", "check.py"]), dict(GOOD, argv=["npm", "test"]))
        for check in can + never:
            with self.subTest(check):
                found = delivery_checks.test_command(sources, {}, check)
                self.assertEqual(found["rc"], 0, found["log"])
                self.assertEqual((found["state"], len(blind_checks.of(dict(checks=[check])))),
                                 ("passed", 0) if check in can else ("inconclusive", 1))

    def test_a_ticket_spends_one_try_and_goes_on_by_itself_once_the_check_is_right(self):
        self.adopt(MUTE, SCRIPT)
        t = self.run_it()
        self.assertEqual((t["state"], t["cause"], bool(t["checkpoint"]), t["tries"]), ("suspended", blind_checks.CAUSE, True, 1))
        self.assertEqual(self.page(), "old")
        said = self.c.call("explain", dict(ticket="shop-1"))
        self.assertEqual(said["reasons"], ["suspended"])
        for part in ("project.policy", "look can never pass, because it does not say", "script can never pass, because its command"):
            self.assertIn(part, said["next"])
        with patch.object(ticket_voice, "SETTLED", 0):
            self.assertIn("`look`, `script`", ticket_voice._text(self.c, t, [], [])[0])
        # As long as one of them is left, nothing starts.
        self.policy(GOOD, SCRIPT)
        blind_checks.resume(self.c)
        self.assertEqual(self.t("shop")["state"], "suspended")
        # One that had nothing to do with this ticket does not hold it up.
        self.policy(GOOD, SCRIPT, dict(SCRIPT, id="later"))
        self.assertNotIn("later", self.c.call("explain", dict(ticket="shop-1"))["next"])
        self.policy(GOOD, dict(SCRIPT, id="later"))
        self.assertEqual(self.c.call("explain", dict(ticket="shop-1"))["next"], "the next pass")
        blind_checks.resume(self.c)
        t = self.t("shop")
        self.assertEqual((t["state"], work.counted(t)), ("ready", 0))
        self.policy(GOOD)
        self.c.call("run", dict(ticket="shop-1"))
        self.assertEqual((self.t("shop")["state"], self.page()), ("completed", "new"))
        self.assertEqual(self.sessions, ["shop-1"])  # The finished change needed no agent again.

    def test_the_service_goes_on_without_being_asked(self):
        self.adopt(MUTE)
        self.run_it()
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.c.call("tick", {})
        self.assertEqual(self.t("shop")["state"], "suspended")
        self.policy(GOOD)
        self.c.call("tick", {})
        self.assertEqual((self.t("shop")["state"], self.page()), ("completed", "new"))

    def test_a_ticket_bound_to_such_a_check_says_the_same(self):
        self.adopt(MUTE, review=dict(bindings=dict(page=["look"])))
        t = self.run_it()
        self.assertEqual(self.c.need("proof", t["candidate"])["reason"], "incomplete_coverage")
        self.assertEqual((t["state"], t["cause"]), ("suspended", blind_checks.CAUSE))

    def test_an_agent_goes_on_when_its_change_is_the_reason_as_well(self):
        wrong = dict(id="other", argv=[*LOOK[:2], READ + "report_case('longer', len(page) > 9)"], cases=["longer"])
        silent = dict(wrong, cases=["longer", "another case"], argv=[*LOOK[:2], READ + "report_case('longer', len(page) > 1)"])
        for other in (wrong, silent):
            with self.subTest(other["argv"][-1]):
                self.doCleanups()
                self.setUp()
                self.adopt(MUTE, other)
                self.assertEqual(self.run_it()["state"], "repair")

    def test_any_other_reason_is_about_the_change(self):
        proof = dict(tests=[dict(rule="look", state="inconclusive"), dict(rule="suite", state="passed")])
        for reason, alone in ((None, True), ("incomplete_coverage", True), ("out_of_scope", False), ("failed", False)):
            with self.subTest(reason=reason):
                self.assertEqual(blind_checks.only(dict(proof, reason=reason), dict(checks=[MUTE, SUITE])), alone)

    def test_a_trial_of_an_objective_ends_as_it_always_did(self):
        """Nothing goes on with it by itself: the next trial is chosen anew."""
        self.adopt(MUTE)
        self.ticket("shop")
        with patch.object(blind_checks, "only", side_effect=AssertionError("asked about a trial")), \
                patch.object(work, "settled", lambda c, t, slot: t.update(experiment="e1")):
            self.c.call("run", dict(ticket="shop-1"))
        self.assertEqual(self.t("shop")["state"], "repair")

    def test_an_agent_repairs_what_such_a_check_does_find(self):
        """It names no case, so it cannot pass. It can still fail, and that is about the change."""
        self.adopt(dict(MUTE, argv=[*LOOK[:2], LOOK[2].replace("'new", "'newer")]))
        t = self.run_it()
        self.assertEqual([x["state"] for x in self.c.need("proof", t["candidate"])["tests"]], ["failed"])
        self.assertEqual((t["state"], t["cause"]), ("repair", "failed"))

    def test_an_agent_looks_again_when_the_ticket_or_a_rule_changed_meanwhile(self):
        def other_text():
            self.c.put("ticket", "shop-1", dict(self.t("shop"), version=self.t("shop").get("version", 0) + 1))

        def other_rule():
            last = self.c.need("attempt", self.t("shop")["last_attempt"])
            self.c.put("attempt", last["id"], dict(last, intent={"opening hours": 1}))

        for what in (other_text, other_rule):
            with self.subTest(what.__name__):
                self.doCleanups()
                self.setUp()
                self.adopt(MUTE)
                self.run_it()
                self.policy(GOOD)
                what()
                blind_checks.resume(self.c)
                self.assertEqual((self.t("shop")["state"], work.drafted(self.t("shop"))), ("ready", False))

    def test_an_agent_starts_again_when_the_change_cannot_be_read_any_more(self):
        self.adopt(MUTE)
        with patch.object(work, "left", lambda *_: None):
            self.assertEqual(self.run_it()["cause"], blind_checks.CAUSE)
        self.policy(GOOD)
        blind_checks.resume(self.c)
        self.assertEqual((self.t("shop")["state"], work.drafted(self.t("shop"))), ("ready", False))
        self.c.call("run", dict(ticket="shop-1"))
        self.assertEqual((self.t("shop")["state"], self.sessions), ("completed", ["shop-1"] * 2))

    def test_a_ticket_that_stopped_for_another_reason_stays(self):
        self.adopt(MUTE)
        self.run_it()
        self.policy(GOOD)
        t = self.t("shop")
        self.c.put("ticket", t["id"], dict(t, cause="unexpected_error"))
        blind_checks.resume(self.c)
        self.assertEqual(self.t("shop")["state"], "suspended")

    def test_a_ticket_that_somebody_ended_stays_ended(self):
        self.adopt(MUTE)
        self.run_it()
        self.policy(GOOD)
        self.c.call("ticket.cancel", dict(ticket="shop-1", expected=self.t("shop")["rev"], reason=blind_checks.CAUSE))
        before = self.t("shop")
        blind_checks.resume(self.c)
        self.assertEqual(self.t("shop"), before)


def load_tests(*_):
    return unittest.TestSuite(Blind(name) for name in vars(Blind) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
