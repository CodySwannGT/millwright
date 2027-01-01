"""A check that finds no room here runs on another machine that is allowed to check. What it means is decided here."""
import hashlib
import json
import os
import resource
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch as mock

from test_control import patch, repo
import test_reach as shared
from test_reach import IMAGE, ROOT
from core import Error, now
import agents
import delivery
import delivery_checks
import reach
import work

PAGE = '''from pathlib import Path
def text():
    return Path(__file__).with_name("f1").read_text()
'''
SUITE = '''import time, unittest
import page
class Page(unittest.TestCase):
    def test_f1(self):
        text = page.text()
        if text == "slow\\n": time.sleep(60)
        if text == "skip\\n": self.skipTest("later")
        if text == "loud\\n": print("x" * (1 << 21))
        print("key AKIA" + "A" * 16)
        self.assertEqual(text, "two\\n")
'''


class Checking(shared.Sending):
    FILES = {"f1": "one\n", "f2": "one\n", "f3": "one\n", "page.py": PAGE, "test_page.py": SUITE}

    def setUp(self):
        super().setUp()
        self.settings(checks=dict(slots=2, memory=600))
        self.full(False)
        self.policy(workers=["far"])
        self.place = self.c.call("worker.reach", dict(id="far", checks=2))
        self.room = self.enterContext(mock.object(work, "room", return_value=False))

    def policy(self, **more):
        p = self.c.need("project", "one")
        rule = dict(id="unit", cwd="site", argv=["python3", "-m", "unittest"], cases=["test_f1"])
        self.c.call("project.policy", dict(project="one", expected=p["rev"], policy=dict(dict(checks=[rule], required=["unit"]), **more)))

    def candidate(self, text="two", project="one", id=None):
        id = id or f"{project}-1"
        self.room.return_value = True
        self.ticket(project, id=id, profile="offline", verification={"f1": ["unit"] if project == "one" else dict(path="site/f1", equals="two\n")},
                    edits=[dict(site=patch("f1", "one\n", text + "\n"))])
        cid = self.c.call("run", dict(ticket=id, until="commit"))["candidate"]
        self.room.return_value = False
        return cid

    def slots(self, n):
        for kind, name in (("system", "instance"), ("worker", "local")):
            self.c.put(kind, name, dict(self.c.need(kind, name), slots=n))

    def other(self, project="two", id="other", **more):
        """A check that runs already."""
        self.c.put("proof", id, dict(dict(state="running", passed=False, project=project, start=now(), updated=now()), **more))

    def where(self, id="one-1"):
        return work.check_where(self.c, self.c.need("ticket", id))

    def rest(self, id="far", project="one"):
        """What the factory remembers about checks of this project that failed on that machine."""
        return self.c.need("reach", id).get("resting", {}).get(project, {})

    def wake(self):
        self.c.put("reach", "far", dict(self.row(), resting={"one": dict(self.rest(), away=0)}))

    def nothing_left(self):
        super().nothing_left()
        self.assertEqual([x.name for x in (self.far / "sessions").iterdir() if x.suffix != ".lock"], [])


class Out(Checking):
    def test_a_check_without_room_here_runs_there_and_the_change_lands(self):
        cid = self.candidate()
        self.other()
        done = self.c.call("check.run", dict(candidate=cid))
        self.assertEqual((done["state"], done["passed"], done["place"]), ("passed", True, "far"),
                         self.c.read(done["tests"][0]["log_ref"]).decode()[:3000] if done.get("tests") else done)
        test = done["tests"][0]
        self.assertEqual((test["place"], test["passed_cases"], test["rc"]), ("far", ["test_page.Page.test_f1"], 0))
        log = self.c.read(test["log_ref"]).decode()
        self.assertIn("[redacted]", log)
        self.assertNotIn("AKIA", log)
        self.nothing_left()
        t = self.c.need("ticket", "one-1")
        self.assertEqual(self.c.call("run", dict(ticket="one-1", **{"continue": self.c.need("attempt", t["attempt"])["fence"]}))["state"],
                         "completed")

    def test_the_verdict_is_the_one_the_tests_give(self):
        for text, state, reason in (("three", "failed", None), ("skip", "skipped", None), ("loud", "failed", "excess_output")):
            with self.subTest(text):
                cid = self.candidate(text, id=f"one-{text}")
                self.other()
                done = self.c.call("check.run", dict(candidate=cid))
                self.assertEqual((done["state"], done.get("reason"), done["place"], self.rest()), (state, reason, "far", {}), done)
                self.nothing_left()
                self.c.put("proof", "other", dict(self.c.need("proof", "other"), state="passed"))
                work.finish(self.c, self.c.need("attempt", self.c.need("ticket", f"one-{text}")["attempt"]), "suspended", "seen")

    def test_a_hanging_test_is_unavailable_as_it_is_here(self):
        self.policy(workers=["far"], timeout=2)
        cid = self.candidate("slow")
        self.other()
        done = self.c.call("check.run", dict(candidate=cid))
        self.assertEqual((done["state"], done["reason"], self.rest()), ("unavailable", "executor_unavailable", {}))
        self.nothing_left()

    def test_with_room_here_it_stays(self):
        self.candidate()
        self.assertEqual(self.where(), "local")  # The first one always does.
        self.other()
        self.assertEqual(self.where(), "far")
        self.room.return_value = True
        self.assertEqual(self.where(), "far")  # There is room, but the only slot is taken.
        self.slots(2)
        self.assertEqual(self.where(), "local")
        # Checks elsewhere need no room and no slot here.
        self.other(place="far")
        self.room.return_value = False
        self.assertEqual(self.where(), "local")

    def test_checking_is_a_permission_of_its_own(self):
        cid = self.candidate()
        self.other()
        self.c.call("worker.reach", dict(id="far", checks=0))
        self.assertIsNone(self.where())
        with self.assertRaises(Error) as raised:
            self.c.call("check.run", dict(candidate=cid))
        self.assertEqual(raised.exception.code, "ci_capacity")
        self.c.call("worker.reach", dict(id="far", checks=1))
        self.assertEqual(self.where(), "far")
        p, t = self.c.need("project", "one"), self.c.need("ticket", "one-1")
        running = [x for x in self.c.all("proof") if x["state"] == "running"]
        for policy in (dict(workers=["near"]), dict(workers=[]), dict(product=True, environment=dict(mode="disabled")), dict(execution=dict(providers=["docker"])),
                       dict(environment=dict(mode="required")), dict(prd_checks={"a": []})):
            with self.subTest(policy):
                self.assertIsNone(reach.checker(self.c, dict(p, policy=dict(p["policy"], **policy)), t, running))
        self.assertIsNone(reach.checker(self.c, p, dict(t, execution=dict(requires=["offline"])), running))
        self.c.call("worker.reach", dict(id="far", enabled=False))
        self.assertIsNone(self.where())
        self.c.call("worker.reach", dict(id="far"))
        self.assertEqual(self.where(), "far")
        self.other(id="there", place="far")
        self.assertIsNone(self.where())  # Its only slot is taken.

    def test_new_work_starts_as_long_as_some_machine_could_check_it(self):
        self.ticket(profile="offline", verification={"f1": ["unit"]}, edits=[dict(site=patch("f1", "one\n", "two\n"))])
        self.other()
        blocked = lambda: work.blockers(self.c, self.c.need("ticket", "one-1"))
        self.assertNotIn("ci_backpressure", blocked())
        for n in range(2):
            self.other(project=f"p{n}", id=f"far-{n}", place="far")
        self.assertIn("ci_backpressure", blocked())  # Now both are full.
        self.c.put("proof", "far-0", dict(self.c.need("proof", "far-0"), state="passed"))
        self.assertNotIn("ci_backpressure", blocked())
        self.c.call("worker.reach", dict(id="far", checks=0))
        self.assertIn("ci_backpressure", blocked())
        self.c.put("proof", "other", dict(self.c.need("proof", "other"), state="passed"))
        self.assertNotIn("ci_backpressure", blocked())  # What runs elsewhere does not brake this machine.

    def test_one_project_still_checks_one_at_a_time_wherever_that_is(self):
        self.candidate()
        self.other()
        for project in ("one", None):
            self.other(project=project, id="mine", place="far")
            self.assertIsNone(self.where(), project)

    def test_a_machine_that_fails_says_nothing_about_the_change(self):
        cid = self.candidate()
        self.other()
        broken = self.far / "broken"
        broken.touch()
        done = self.c.call("check.run", dict(candidate=cid))
        self.assertEqual((done["state"], done["reason"], done["passed"]), ("unavailable", "worker_lost", False))
        self.assertGreater(self.rest()["away"], now())
        self.assertIn("the container did not start", self.rest()["detail"])  # Somebody has to repair it.
        self.assertIsNone(self.where())
        # Perhaps only the image of this project is missing. So everything else goes on there.
        self.assertEqual((self.row()["away"], self.row()["failed"], self.rest(project="two")), (0, 0, {}))
        self.c.put("proof", "other", dict(self.c.need("proof", "other"), project="three"))
        two = dict(self.c.need("ticket", "one-1"), project="two")
        p = self.c.need("project", "two")
        self.c.put("project", "two", dict(p, policy=dict(p["policy"], workers=["far"])))
        self.assertEqual(work.check_where(self.c, two), "far")
        broken.unlink()
        self.wake()
        self.c.put("reach", "far", dict(self.row(), away=now() + 999, failed=3))  # A login that has run out is no matter for a check.
        self.assertTrue(self.c.call("check.run", dict(candidate=cid))["passed"])
        self.assertEqual((self.rest()["failed"], self.rest()["detail"], self.row()["failed"]), (0, None, 3))

    def test_the_factory_takes_the_next_machine_by_itself(self):
        self.ticket(profile="offline", verification={"f1": ["unit"]}, edits=[dict(site=patch("f1", "one\n", "two\n"))])
        self.c.put("reach", "a-bad-one", dict(self.row(), host="bad"))
        self.policy(workers=["far", "a-bad-one"])
        self.slots(2)
        self.other()
        real, asked = reach._command, []

        def command(row):
            asked.append(row["host"])
            return [sys.executable, "-c", "raise SystemExit(75)"] if row["host"] == "bad" else self.command()
        with mock.object(reach, "_command", side_effect=command):
            done = self.c.call("run", dict(ticket="one-1"))
        self.assertEqual((done["state"], asked, work.counted(done)), ("completed", ["bad", "far"], 1))
        self.assertEqual(self.c.need("proof", done["candidate"])["place"], "far")
        self.assertGreater(self.rest("a-bad-one")["away"], now())

    def test_its_results_count_only_as_long_as_it_may_check(self):
        cid = self.candidate()
        self.other()
        check = lambda: self.c.call("check.run", dict(candidate=cid))
        self.assertEqual(check()["place"], "far")
        self.assertTrue(check()["cached"])
        self.c.call("worker.reach", dict(id="far", slots=1))  # Still the same permission.
        self.assertTrue(check()["cached"])
        for withdraw in (dict(checks=0), dict(enabled=False)):
            with self.subTest(withdraw):
                self.c.call("worker.reach", dict(id="far", **withdraw))
                for again in (None, dict(id="far", checks=2)):  # A new permission does not cover what was before it.
                    if again:
                        self.c.call("worker.reach", again)
                    with self.assertRaises(Error) as raised:
                        self.c.call("git.land", dict(candidate=cid))
                    self.assertEqual(raised.exception.code, "proof_required")
                done = check()
                self.assertEqual((done["cached"], done["place"], done["passed"]), (False, "far", True))
        self.c.call("worker.reach", dict(id="far", host="another"))
        self.assertFalse(check()["cached"])
        self.c.call("git.land", dict(candidate=cid))

    def both(self):
        """A change to two repositories of one project, checked on the other machine."""
        for name in ("site", "api"):
            repo(self.root / f"both-{name}", self.FILES)
        rule = dict(id="unit", cwd="site", argv=["python3", "-m", "unittest"], cases=["test_f1"])
        self.c.call("project.adopt", dict(id="both", repos={n: str(self.root / f"both-{n}") for n in ("site", "api")}, policy=dict(
            workers=["far"], checks=[rule], required=["unit"], landing_order=["site", "api"])))
        self.room.return_value = True
        self.ticket("both", profile="offline", scope=["site/f1", "api/f1"], verification={"f1": ["unit"]},
                    edits=[{n: patch("f1", "one\n", "two\n") for n in ("site", "api")}])
        cid = self.c.call("run", dict(ticket="both-1", until="commit"))["candidate"]
        self.room.return_value = False
        self.other()
        done = self.c.call("check.run", dict(candidate=cid))
        self.assertEqual((done["place"], done["state"]), ("far", "passed"), done)
        step, = done["intermediate"]  # Only the first repository has moved. That is tried there as well.
        self.assertEqual((step["components"], step["checks"][0]["place"]), (["site"], "far"))
        return cid

    def land(self, cid, stop=None):
        """Land it. With `stop` the process ends at the first move: right before or right after it."""
        real = delivery.git

        def git(*args, **more):
            if stop and "update-ref" in args:
                if stop == "after":
                    real(*args, **more)
                raise KeyboardInterrupt
            return real(*args, **more)
        with mock.object(delivery, "git", side_effect=git):
            return self.c.call("git.land", dict(candidate=cid))

    def moved(self, cid):
        cand = self.c.need("candidate", cid)
        now = delivery.heads(self.c.need("project", cand["project"]))
        return [n for n in sorted(cand["changed"]) if now[n] == cand["pins"][n]]

    def test_a_landing_that_has_begun_is_finished_without_the_permission(self):
        cid = self.both()
        with self.assertRaises(KeyboardInterrupt):
            self.land(cid, "after")
        self.assertEqual(self.moved(cid), ["site"])
        self.c.call("worker.reach", dict(id="far", checks=0))
        self.assertEqual(self.land(cid)["state"], "landed")
        self.assertEqual(self.moved(cid), ["api", "site"])

    def test_a_landing_that_has_moved_nothing_needs_the_permission(self):
        cid = self.both()
        with self.assertRaises(KeyboardInterrupt):
            self.land(cid, "before")
        self.assertEqual((self.moved(cid), self.c.need("pr", cid)["state"]), ([], "landing"))
        self.c.call("worker.reach", dict(id="far", checks=0))
        with self.assertRaises(Error) as raised:
            self.land(cid)
        self.assertEqual((raised.exception.code, self.moved(cid)), ("proof_required", []))

    def test_only_the_proof_that_began_a_landing_can_finish_it(self):
        cid = self.both()
        with self.assertRaises(KeyboardInterrupt):
            self.land(cid, "after")
        self.c.call("check.run", dict(candidate=cid, fresh=True))  # Another proof, by the same machine.
        self.c.call("worker.reach", dict(id="far", checks=0))
        with self.assertRaises(Error) as raised:
            self.land(cid)
        self.assertEqual(raised.exception.code, "proof_required")

    def test_the_steps_in_between_count_like_every_other_result(self):
        cid = self.both()
        proof = self.c.need("proof", cid)
        for x in proof["tests"]:
            del x["place"], x["grant"]
        self.c.put("proof", cid, proof)
        self.c.call("worker.reach", dict(id="far", checks=0))
        with self.assertRaises(Error) as raised:
            self.land(cid)
        self.assertEqual(raised.exception.code, "proof_required")

    def test_a_reused_result_keeps_its_machine_and_loses_it_with_the_permission(self):
        rule = dict(id="unit", cwd="site", argv=["python3", "-m", "unittest"], cases=["test_f1"], components=["site"])
        self.policy(workers=["far"], checks=[rule])
        cid = self.candidate()
        self.other()
        check = lambda: self.c.call("check.run", dict(candidate=cid))

        def again():
            self.c.put("proof", cid, dict(self.c.need("proof", cid), state="unavailable", passed=False))
            done = check()
            self.assertTrue(done["passed"], done)
            return done.get("place"), [(x.get("place"), x["cached"]) for x in done["tests"]]
        self.assertEqual(check()["place"], "far")
        self.c.put("proof", "other", dict(self.c.need("proof", "other"), state="passed"))
        self.c.put("reach", "far", dict(self.row(), resting={"one": dict(failed=1, away=0)}))
        self.assertEqual(again(), (None, [("far", True)]))  # This run is here. What it reuses was checked there.
        self.other()
        self.assertEqual(again(), ("far", [("far", True)]))
        self.assertEqual(self.rest()["failed"], 1)  # Nobody asked that machine anything, either time.
        self.c.call("worker.reach", dict(id="far", checks=0))
        self.c.call("worker.reach", dict(id="far", checks=2))
        self.other()
        self.assertEqual(again(), ("far", [("far", False)]))

    def test_an_answer_to_something_else_is_no_answer(self):
        cid = self.candidate()
        answer = dict(version=1, artifact="0" * 64, rc=0, timeout=False, size=0)
        seen = []
        for n, change in enumerate((dict(), dict(artifact=None, size=1), dict(artifact=None, rc="0"), dict(artifact=None, rc=-9), dict(artifact=None, version=2), None)):
            self.other()
            text = "no json" if change is None else json.dumps(dict(answer, **change))
            # It answers with the right archive only where the archive is not what is wrong.
            script = ("import sys, json; head = json.loads(sys.stdin.buffer.readline()); text = sys.argv[1]\n"
                      "print(text.replace('null', json.dumps(head['artifact'])))")
            self.wake()
            with self.subTest(change), mock.object(reach, "_command", return_value=[sys.executable, "-c", script, text]):
                done = self.c.call("check.run", dict(candidate=cid, fresh=True))
                seen.append((done["state"], done["reason"]))
        self.assertEqual(seen, [("unavailable", "worker_lost")] * 6)

    def test_the_permission_has_to_be_given_and_the_machine_has_to_agree(self):
        self.c.put("reach", "far", dict(self.row(), enabled=False))
        new = self.c.call("worker.reach", dict(id="new", host="new"))
        self.assertEqual((new["checks"], new["slots"]), (0, 2))  # It offers two, and nobody allowed any.
        self.assertEqual(self.c.call("worker.reach", dict(id="new", checks=2))["checks"], 2)
        self.assertEqual(self.c.call("worker.reach", dict(id="new", slots=1))["checks"], 2)
        for bad in (3, -1, True, "1"):
            with self.subTest(bad), self.assertRaises(Error) as raised:
                self.c.call("worker.reach", dict(id="new", checks=bad))
            self.assertEqual(raised.exception.code, "capacity")
        self.settings()
        self.assertEqual(self.c.call("worker.reach", dict(id="new"))["checks"], 0)  # The machine no longer agrees.
        self.settings(providers={}, checks=dict(slots=1, memory=600))
        self.assertEqual(self.c.call("worker.reach", dict(id="only", host="x", checks=1))["providers"], [])


class Host(shared.Machine):
    def setUp(self):
        super().setUp()
        self.settings(slots=1, checks=dict(slots=1, memory=600))

    def job(self, command=("-c", "cat /input.tar; echo; echo loud >&2; exit 3"), source=b"the source", **changes):
        head = dict(version=1, op="check", image=IMAGE, command=list(command), memory=512, scratch=64, executable=False, swap=True,
                    seconds=20, source=len(source), artifact=hashlib.sha256(source).hexdigest())
        return json.dumps(dict(head, **changes)).encode() + b"\n" + source

    def start(self, job, **more):
        p = subprocess.Popen(self.command(), env=self.environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **more)
        for stream in (p.stdin, p.stdout, p.stderr):
            self.addCleanup(stream.close)
        p.stdin.write(job)
        p.stdin.flush()
        return p

    def answer(self, job, **more):
        p = self.start(job, **more)
        out, err = p.stdout.read(), p.stderr.read()
        return p.wait(timeout=30), out, err.decode()

    def began(self):
        until = time.monotonic() + 20
        while not any((self.far / "names").glob("*")):
            self.assertLess(time.monotonic(), until)
            time.sleep(.02)

    def gone(self):
        self.assertEqual([x.name for x in (self.far / "sessions").iterdir() if x.suffix != ".lock"], [])
        self.assertEqual(list((self.far / "names").iterdir()), [])

    def test_the_answer_has_the_exit_code_and_both_streams(self):
        code, out, err = self.answer(self.job())
        self.assertEqual(code, 0, err)
        line, _, output = out.partition(b"\n")
        answer = json.loads(line)
        self.assertEqual((answer["rc"], answer["timeout"], answer["size"]), (3, False, len(output)))
        self.assertEqual(output, b"the source\nloud\n")
        self.gone()

    def test_its_limits_are_the_ones_of_the_factory(self):
        text = (ROOT / "scripts/worker_host.py").read_text()
        space = {}
        exec(text[text.index("CHECK = ["):text.index("SESSION = ")].rpartition("\n#")[0], space)
        own = [x for x in delivery_checks.RUNTIME if not x.startswith(("--memory=", "--tmpfs="))]
        self.assertEqual(sorted(space["CHECK"]), sorted(own))

    def test_what_it_refuses(self):
        for job, code in ((self.job(artifact="0" * 64), 2), (self.job(image="python:3"), 2), (self.job(command=[]), 2),
                          (self.job(seconds=301), 2), (self.job(seconds=True), 2), (self.job(memory=4000), 2), (self.job(executable=1), 2),
                          (self.job(memory=601), 75)):
            with self.subTest(job[:200]):
                self.assertEqual(self.answer(job)[:2], (code, b""))
        (self.far / "missing").touch()
        self.assertEqual(self.answer(self.job())[0], 75)
        (self.far / "missing").unlink()
        self.settings()
        code, _, err = self.answer(self.job())
        self.assertEqual((code, err.strip()), (75, "no checks here"))
        self.assertNotIn("run ", (self.far / "calls").read_text())

    def test_a_machine_that_cannot_store_the_source_gives_no_result(self):
        full = lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))  # As if the disk were full.
        code, out, err = self.answer(self.job(source=b"x" * 9000), preexec_fn=full)
        self.assertEqual((code, out), (75, b""), err)
        self.assertNotIn(str(self.far), err)
        self.gone()

    def test_a_check_ends_with_its_time_or_with_the_connection(self):
        slow = ("-c", "echo began; sleep 60")
        code, out, _ = self.answer(self.job(slow, seconds=1.5))
        self.assertEqual((code, json.loads(out.partition(b"\n")[0])["timeout"]), (0, True))
        self.gone()
        for end in (lambda p: p.stdin.close(), lambda p: p.send_signal(signal.SIGHUP)):
            p = self.start(self.job(slow))
            self.began()
            # Checks and sessions have slots of their own. A second check finds none.
            self.assertEqual(self.answer(self.job())[0], 75)
            end(p)
            self.assertEqual((p.wait(timeout=20), p.stdout.read()), (75, b""))
            self.gone()

    def test_a_killed_client_is_no_result(self):
        p = self.start(self.job(("-c", "sleep 60")))
        self.began()
        client, = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()
        os.kill(int(client), signal.SIGKILL)
        self.assertEqual((p.wait(timeout=20), p.stdout.read(), p.stderr.read()), (75, b"", b"the container's client was killed\n"))
        self.gone()


if __name__ == "__main__":
    unittest.main()
