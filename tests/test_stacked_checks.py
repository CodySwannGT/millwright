import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from helper import ROOT
sys.path.insert(0, str(ROOT / "engine"))
from core import Context, Error, now
import cut_off
import delivery
from review_protocol import OPERATION
from test_checks_out import Checking
from test_control import patch, repo
import work

# One process for each ticket, as the service does it. A check waits until the test lets it go on, and may be told to fail.
RUN = """
import json, sys, time
from pathlib import Path
from unittest.mock import patch
sys.dont_write_bytecode = True
home, engine, ticket = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
sys.path.insert(0, engine)
import core, delivery_scope, work
gates = home.parent / "gates"
work.TURN = .05
real = delivery_scope.execute
def execute(c, run, *rest):
    name = run["ticket"]
    with (gates / "checked").open("a") as f: f.write(name + "\\n")
    (gates / ("at-" + name)).touch()
    while not (gates / ("go-" + name)).exists(): time.sleep(.02)
    (gates / ("at-" + name)).unlink()
    if (gates / ("fail-" + name)).exists(): raise core.Error("executor_failed", "told to")
    return real(c, run, *rest)
import agents
save = agents.snapshot
def snapshot(*a):
    if (gates / "full-disk").exists(): raise OSError(28, "No space left on device")
    return save(*a)
agents.snapshot = snapshot
c = core.Context(home, "service", True)
if (gates / "busy").exists():
    waits = work.check_waits
    def full(*a, **k):
        with patch.object(work, "room", return_value=False): return waits(*a, **k)
    work.check_waits = full
with patch("agents.qualified"), patch("metric_events.host_sample", return_value={"host.load": 0}), patch.object(delivery_scope, "execute", execute):
    try: answer = c.call("recover", {}) and "recovered" if ticket == "recover" else c.call("run", dict(ticket=ticket))["state"]
    except core.Error as e: answer = e.code
    c.commit()
print(json.dumps(answer))
"""


class Stacked(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.gates = self.root / "gates"
        self.gates.mkdir()
        self.c = c = Context(self.root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        repo(self.root / "one", {f"f{n}": "one\n" for n in range(1, 5)})
        c.call("project.adopt", dict(id="one", repos={"site": str(self.root / "one")}, policy=dict(static_only=True)))
        self.slots(3)
        c.unlock()
        self.runs = {}

    def slots(self, n):
        for kind, name in (("system", "instance"), ("worker", "local")):
            self.c.put(kind, name, dict(self.c.need(kind, name), slots=n, **({"autonomous": True} if kind == "system" else {})))
        self.c.commit()

    def submit(self, n, name, new="two\n"):
        self.c.lock()
        self.c.call("ticket.submit", dict(
            id=f"t{n}", project="one", title=f"Change {name}", authorized=True, scope=["site/" + name], acceptance=[name],
            verification={name: dict(path="site/" + name, equals=new)}, edits=[dict(site=patch(name, "one\n", new))] * 4))
        self.c.commit()
        self.c.unlock()

    def waits(self, n):
        self.until(lambda: any(x["ticket"] == f"t{n}" and x.get("waiting") for x in self.every("attempt")))
        time.sleep(.5)

    def begin(self, n):
        id = n if n == "recover" else f"t{n}"
        if n != "recover" and not self.look("ticket", id):
            self.submit(n, f"f{n}")
        p = subprocess.Popen([sys.executable, "-B", "-c", RUN, str(self.root / "home"), str(ROOT / "engine"), id], text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ, DOCKER_HOST="unix:///nonexistent"))
        self.addCleanup(self.end, p)
        self.runs[n] = p

    def end(self, p):
        p.kill()
        p.communicate()

    def look(self, kind, id):
        c = Context(self.root / "home", "look", snapshot=True)
        try:
            return c.get(kind, id)
        finally:
            c.close()

    def every(self, kind):
        c = Context(self.root / "home", "look", snapshot=True)
        try:
            return c.all(kind)
        finally:
            c.close()

    def until(self, what, seconds=30):
        end = time.monotonic() + seconds
        while not what():
            self.assertLess(time.monotonic(), end, {n: (self.look("ticket", f"t{n}") or {}).get("state") for n in self.runs})
            time.sleep(.05)

    def at(self, n):
        self.until(lambda: (self.gates / f"at-t{n}").exists())

    def go(self, n, fail=False):
        mark = self.gates / f"fail-t{n}"
        mark.touch() if fail else mark.unlink(missing_ok=True)
        (self.gates / f"go-t{n}").touch()

    def result(self, n):
        out, err = self.runs[n].communicate(timeout=40)
        self.assertEqual(self.runs[n].returncode, 0, err)
        return json.loads(out)

    def checked(self):
        return (self.gates / "checked").read_text().split()

    def landed(self):
        mirror = self.look("project", "one")["mirrors"]["site"]
        show = lambda *a: subprocess.run(["git", "-C", mirror, *a], capture_output=True, text=True, check=True).stdout.strip()
        return [show("show", f"main:f{n}") for n in range(1, 5)], int(show("rev-list", "--count", "main"))

    def candidate(self, n):
        return self.look("candidate", self.look("ticket", f"t{n}")["candidate"])

    def test_the_second_check_runs_beside_the_first_and_counts_once_that_has_landed(self):
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        self.assertEqual(self.candidate(2)["on"], self.candidate(1)["id"])
        self.go(2)
        self.until(lambda: self.look("ticket", "t2")["state"] == "integrating")
        time.sleep(.3)
        self.assertEqual(self.landed(), (["one"] * 4, 1))  # It passed first and still waits for the one below.
        self.go(1)
        self.assertEqual((self.result(1), self.result(2)), ("completed", "completed"))
        self.assertEqual(self.checked(), ["t1", "t2"])  # Nothing was checked twice.
        self.assertEqual(self.landed(), (["two", "two", "one", "one"], 3))
        proof, release = self.look("proof", self.candidate(2)["id"]), self.look("deployment", "one")["active"]
        self.assertEqual(proof["foreseen"]["on"], self.candidate(1)["id"])
        self.assertEqual(self.look("release", release)["manifest"]["candidate"], self.candidate(2)["id"])

    def test_three_build_on_each_other_and_land_in_order(self):
        for n in (1, 2, 3):
            self.begin(n)
            self.at(n)
        self.assertEqual([self.candidate(n).get("on") for n in (1, 2, 3)], [None, self.candidate(1)["id"], self.candidate(2)["id"]])
        for n in (3, 2, 1):
            self.go(n)
        self.assertEqual([self.result(n) for n in (1, 2, 3)], ["completed"] * 3)
        self.assertEqual(self.checked(), ["t1", "t2", "t3"])
        self.assertEqual(self.landed(), (["two", "two", "two", "one"], 4))
        c = Context(self.root / "home", "look", True)
        self.addCleanup(c.close)
        c.call("audit.verify", {})
        releases = {x["manifest"]["candidate"]: x for x in c.all("release")}
        for n in (2, 3):  # What is kept names the release that is really there, in the check as in the release.
            lower, upper = (releases[self.candidate(x)["id"]] for x in (n - 1, n))
            self.assertEqual(upper["manifest"]["previous"], lower["id"])
            self.assertEqual(c.need("proof", self.candidate(n)["id"])["manifest"]["previous"], lower["id"])
        self.assertFalse([x["id"] for x in c.all("release") if x["id"].startswith("on:")])

    def test_when_the_lower_one_fails_the_upper_one_is_checked_again_without_it(self):
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        self.go(2)
        self.until(lambda: self.look("ticket", "t2")["state"] == "integrating")
        self.go(1, fail=True)
        self.assertEqual((self.result(1), self.result(2)), ("repair", "stale_base"))
        t = self.look("ticket", "t2")
        self.assertEqual((t["state"], t["on"], t["tries"] - t.get("spared", 0)), ("ready", None, 1))
        self.assertEqual(self.landed(), (["one"] * 4, 1))
        self.begin(2)
        self.assertEqual(self.result(2), "completed")
        self.assertEqual(self.checked(), ["t1", "t2", "t2"])
        self.assertEqual(self.landed(), (["one", "two", "one", "one"], 2))

    def test_one_that_was_cut_off_on_top_of_another_goes_on_by_itself(self):
        for lower_fails in (False, True):
            with self.subTest(lower_fails=lower_fails):
                self.doCleanups()
                self.setUp()
                self.begin(1)
                self.at(1)
                self.begin(2)
                self.at(2)
                self.assertEqual(self.candidate(2)["on"], self.candidate(1)["id"])
                self.end(self.runs[2])
                (self.gates / "at-t2").unlink()
                self.c.lock()
                x = self.c.need("attempt", self.c.need("ticket", "t2")["attempt"])
                self.c.put("attempt", x["id"], dict(x, reserved_until=now() - 1, waits=[], waiting=None))  # The machine slept past its end.
                self.c.commit()
                self.c.call("recover", {})
                t = self.c.need("ticket", "t2")
                self.assertEqual((t["state"], t["cause"], t["on"]), ("suspended", "stale_attempt", None))
                cut_off.resume(self.c)
                self.c.commit()
                self.c.unlock()
                t = self.look("ticket", "t2")
                self.assertEqual((t["state"], t["drafted"]), ("ready", t["checkpoint"]))  # Finished work needs no agent again.
                self.begin(2)
                self.at(2)
                self.go(2)
                self.go(1, fail=lower_fails)
                self.assertEqual(self.result(1), "repair" if lower_fails else "completed")
                if lower_fails:
                    self.assertEqual(self.result(2), "stale_base")
                    self.begin(2)
                self.assertEqual(self.result(2), "completed")
                self.assertEqual(self.landed(), (["one", "two", "one", "one"], 2) if lower_fails else (["two", "two", "one", "one"], 3))

    def test_a_failure_on_top_counts_only_once_the_lower_one_has_landed(self):
        for lower, state in ((False, "repair"), (True, "ready")):
            with self.subTest(lower_fails=lower):
                self.doCleanups()
                self.setUp()
                self.begin(1)
                self.at(1)
                self.begin(2)
                self.at(2)
                self.go(2, fail=True)
                self.until(lambda: self.look("proof", self.candidate(2)["id"])["state"] == "failed")
                time.sleep(.3)
                self.assertEqual(self.look("ticket", "t2")["state"], "verifying")  # Nobody is to blame yet.
                self.go(1, fail=lower)
                self.result(1)
                self.result(2)
                self.assertEqual(self.look("ticket", "t2")["state"], state)

    def test_when_the_process_below_dies_nothing_lands_on_top(self):
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        self.go(2)
        self.until(lambda: self.look("ticket", "t2")["state"] == "integrating")
        self.runs[1].kill()
        self.runs[1].wait()
        self.assertEqual(self.result(2), "stale_base")
        self.assertEqual(self.landed(), (["one"] * 4, 1))

    def test_when_every_process_dies_the_work_goes_on_at_once(self):
        """Nobody waits for a check that nobody runs any more."""
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        for p in self.runs.values():
            p.kill()
            p.wait()
        for n in (1, 2):
            self.go(n)
        self.begin("recover")
        self.assertEqual(self.result("recover"), "recovered")
        self.assertEqual([self.look("ticket", f"t{n}")["state"] for n in (1, 2)], ["completed"] * 2)
        self.assertEqual(self.checked(), ["t1", "t2"] * 2)  # Each was cut off once.
        self.assertEqual(self.landed(), (["two", "two", "one", "one"], 3))

    def test_a_check_that_still_runs_is_left_alone_when_another_one_is_lost(self):
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        self.runs[2].kill()
        self.runs[2].wait()
        self.go(2)
        self.begin("recover")
        self.until(lambda: self.look("ticket", "t2")["state"] == "integrating")
        self.go(1)
        self.assertEqual((self.result(1), self.result("recover")), ("completed", "recovered"))
        self.assertEqual(self.checked(), ["t1", "t2", "t2"])
        self.assertEqual(self.landed(), (["two", "two", "one", "one"], 3))

    def test_without_room_they_go_one_at_a_time(self):
        (self.gates / "busy").touch()
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.waits(2)
        self.assertEqual(self.checked(), ["t1"])
        for n in (1, 2):
            self.go(n)
        self.assertEqual((self.result(1), self.result(2)), ("completed", "stale_base"))  # As before: it moves, and is checked then.
        self.begin(2)
        self.assertEqual(self.result(2), "completed")
        self.assertEqual(self.checked(), ["t1", "t2"])
        self.assertIsNone(self.candidate(2).get("on"))

    def test_the_assumption_leaves_nothing_behind(self):
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        c = Context(self.root / "home", "look", True)
        before = list(map(tuple, c.db.execute("select kind, id, data from records order by rowid"))), c.db.execute("select max(seq), count(*) from events").fetchone()[:]
        t, p, _, manifest, history, _ = delivery.preflight(c, self.candidate(2), review=True)
        self.assertTrue(manifest["previous"].startswith("on:"))
        self.assertEqual(len(history), 2)
        after = list(map(tuple, c.db.execute("select kind, id, data from records order by rowid"))), c.db.execute("select max(seq), count(*) from events").fetchone()[:]
        self.assertEqual(before, after)
        c.close()

    def test_a_draft_that_cannot_be_saved_waits_as_before(self):
        (self.gates / "full-disk").touch()
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.waits(2)
        self.assertEqual((self.checked(), self.look("ticket", "t2")["state"]), (["t1"], "verifying"))
        (self.gates / "full-disk").unlink()
        self.at(2)
        self.assertEqual(self.candidate(2)["on"], self.candidate(1)["id"])

    def test_the_lower_one_is_on_its_way_only_while_nothing_else_has_landed(self):
        import delivery_stack
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        c, one, two = Context(self.root / "home", "look", True), self.candidate(1), self.candidate(2)
        self.addCleanup(c.close)
        mirror, base, pin = c.need("project", "one")["mirrors"]["site"], one["bases"]["site"], one["pins"]["site"]
        git = lambda *a: subprocess.run(["git", "-C", mirror, *a], capture_output=True, text=True, check=True).stdout.strip()
        other = git("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit-tree", base + "^{tree}", "-p", base, "-m", "Another change")
        # Its own commit is there a moment before its release is.
        for what, there, stands in (("nothing new", base, True), ("its own commit", pin, True), ("another commit", other, False)):
            with self.subTest(what):
                git("update-ref", "refs/heads/main", there)
                self.assertEqual((delivery_stack.standing(c, one["id"]), delivery_stack.waits(c, two)), (stands, stands))
        git("update-ref", "refs/heads/main", base)

    def test_one_started_by_hand_builds_on_nothing(self):
        self.begin(1)
        self.at(1)
        c = self.c
        c.lock()
        a = dict(id="hand", ticket="t9", automatic=False)
        c.put("attempt", "hand", a)
        on = self.look("ticket", "t1")["candidate"]
        import delivery_stack
        self.assertIsNone(delivery_stack.base(c, dict(on=on), "hand"))
        c.put("attempt", "hand", dict(a, automatic=True))
        self.assertEqual(delivery_stack.base(c, dict(on=on), "hand"), on)
        c.db.rollback()

    def test_what_cannot_be_checked_twice_at_once_is_not_stacked(self):
        import delivery_stack
        self.begin(1)
        self.at(1)
        c = Context(self.root / "home", "look", True)
        self.addCleanup(c.close)
        top = self.candidate(1)["id"]
        self.assertTrue(delivery_stack.apart(c, top))
        proof, p = c.need("proof", top), c.need("project", "one")
        for what, kind, value in (
            ("an address outside", "proof", dict(proof, plan=dict(proof["plan"], remote=[dict(id="x")]))),
            ("a shared staging", "proof", dict(proof, plan=dict(proof["plan"], environment=dict(adapter="orchard")))),
            ("nothing known", "proof", dict(proof, plan=None)),
            ("a review by others", "project", dict(p, policy=dict(p["policy"], required=[OPERATION], code_review=dict(
                providers=["sample"], effort="medium")))),
        ):
            with self.subTest(what), mock.patch.object(c, "need", side_effect=lambda k, i, real=c.need: value if k == kind else real(k, i)):
                self.assertFalse(delivery_stack.apart(c, top))

    def test_the_seal_of_a_check_follows_its_key(self):
        """A project with its own environment seals what the check saw, and the seal names the key."""
        import delivery_readiness
        import delivery_stack
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        self.go(2)
        self.until(lambda: self.look("ticket", "t2")["state"] == "integrating")
        c, two = Context(self.root / "home", "look", True), self.candidate(2)
        self.addCleanup(c.close)
        sealed = []
        with mock.patch.object(delivery_readiness, "seal", lambda c, run: sealed.append(run["key"])):
            self.assertFalse(delivery_stack.settle(c, two))  # The other one has not landed.
            self.assertEqual(sealed, [])
            # Its commit may be there a moment before its release is. That is not enough, by hand either.
            ref = lambda pin: subprocess.run(["git", "-C", c.need("project", "one")["mirrors"]["site"], "update-ref", "refs/heads/main", pin], check=True)
            ref(two["bases"]["site"])
            with self.assertRaises(Error):
                c.call("git.land", dict(candidate=two["id"]))
            self.assertEqual(delivery.heads(c.need("project", "one")), two["bases"])
            ref(self.candidate(1)["bases"]["site"])
            c.unlock()
            self.runs[2].kill()
            self.go(1)
            self.assertEqual(self.result(1), "completed")
            c.lock()
            before = c.need("proof", two["id"])
            self.assertTrue(delivery_stack.settle(c, two))
        after = c.need("proof", two["id"])
        self.assertEqual(sealed, [after["key"]])
        self.assertEqual(after["foreseen"], dict(key=before["key"], on=two["on"]))
        self.assertEqual(after["manifest"]["previous"], self.look("deployment", "one")["active"])
        self.assertEqual(c.need("verification", after["run"])["key"], after["key"])
        self.assertTrue(delivery_stack.settle(c, two))  # Once more changes nothing.
        self.assertEqual(c.need("proof", two["id"]), after)

    def test_a_result_does_not_count_for_anything_else_than_what_was_checked(self):
        import delivery_stack
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.at(2)
        self.go(2)
        self.until(lambda: self.look("ticket", "t2")["state"] == "integrating")
        self.runs[2].kill()
        self.go(1)
        self.assertEqual(self.result(1), "completed")
        c, two = Context(self.root / "home", "look", True), self.candidate(2)
        self.addCleanup(c.close)
        before, active = c.need("proof", two["id"]), c.need("deployment", "one")
        first = c.need("release", active["active"])["manifest"]["previous"]
        t, _, spec, manifest, history, _ = delivery.preflight(c, two, review=True)
        key = lambda **other: delivery_stack.foreseen(c, two, t, spec, dict(manifest, **other), history)
        self.assertEqual(key(), before["key"])
        c.put("release", "another", dict(c.need("release", active["active"]), manifest=dict(candidate="another")))
        self.assertIsNone(key(previous="another"))  # Something else is there, so this is not what the check assumed.
        self.assertIsNone(key(previous=None))
        c.db.rollback()
        for what, value in (
            ("taken back and put there again", dict(active, sequence=active["sequence"] + 2)),
            ("taken back", dict(active, active=first, sequence=active["sequence"] + 1)),
        ):
            with self.subTest(what):
                c.db.execute("savepoint changed")
                try:
                    c.put("deployment", "one", value)
                    self.assertFalse(delivery_stack.settle(c, two))
                    self.assertEqual(c.need("proof", two["id"]), before)
                    with self.assertRaisesRegex(Error, "proof_required"):  # Not by hand either.
                        c.call("git.land", dict(candidate=two["id"]))
                finally:
                    c.db.execute("rollback to changed")
        self.assertTrue(delivery_stack.settle(c, two))


class Elsewhere(Checking):
    def test_on_top_it_may_run_here_or_on_another_machine(self):
        """Where a check on top of another one of its project may start."""
        lower = self.candidate()
        self.room.return_value = True
        self.ticket("one", 2, profile="offline", edits=[dict(site=patch("f2", "one\n", "two\n"))])
        self.slots(2)
        self.c.call("run", dict(ticket="one-2", until="commit"))
        t = self.c.need("ticket", "one-2")
        self.other("one", lower)
        where = lambda **on: work.check_where(self.c, t, **on)
        self.assertEqual((where(), where(on=lower)), (None, "local"))
        self.room.return_value = False
        self.assertEqual((where(), where(on=lower)), (None, "far"))
        for n in range(2):
            self.other("two", f"more-{n}", place="far")
        self.assertIsNone(where(on=lower))
        self.other("one", "third", place="far")  # Of the same project, but nothing this one builds on.
        self.room.return_value = True
        self.assertIsNone(where(on=lower))


if __name__ == "__main__":
    unittest.main()
