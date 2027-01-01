import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from helper import ROOT
sys.path.insert(0, str(ROOT / "engine"))
from core import Context
import delivery
from test_control import patch, repo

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
c = core.Context(home, "service", True)
if (gates / "busy").exists():
    waits = work.check_waits
    def full(*a, **k):
        with patch.object(work, "room", return_value=False): return waits(*a, **k)
    work.check_waits = full
with patch("agents.qualified"), patch("metric_events.host_sample", return_value={"host.load": 0}), patch.object(delivery_scope, "execute", execute):
    try: answer = c.call("run", dict(ticket=ticket))["state"]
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

    def begin(self, n):
        name, id = f"f{n}", f"t{n}"
        if not self.look("ticket", id):
            self.c.lock()
            self.c.call("ticket.submit", dict(
                id=id, project="one", title=f"Change {name}", authorized=True, scope=["site/" + name], acceptance=[name],
                verification={name: dict(path="site/" + name, equals="two\n")}, edits=[dict(site=patch(name, "one\n", "two\n"))] * 4))
            self.c.commit()
            self.c.unlock()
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

    def test_without_room_they_go_one_at_a_time(self):
        (self.gates / "busy").touch()
        self.begin(1)
        self.at(1)
        self.begin(2)
        self.until(lambda: any(x.get("waiting") for x in self.every("attempt")))
        time.sleep(.5)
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
        t, p, _, manifest, history, _ = delivery.preflight(c, c.need("candidate", c.need("ticket", "t2")["candidate"]))
        self.assertTrue(manifest["previous"].startswith("on:"))
        self.assertEqual(len(history), 2)
        after = list(map(tuple, c.db.execute("select kind, id, data from records order by rowid"))), c.db.execute("select max(seq), count(*) from events").fetchone()[:]
        self.assertEqual(before, after)
        c.close()


if __name__ == "__main__":
    unittest.main()
