"""Work that was cut off goes on by itself when that is safe, and says why when it is not. Agents run without their container."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_commission_inventory
from test_control import repo
import test_ticket_agent as shared
from test_ticket_agent import agents, core, work
from test_ticket_start import ticket_start

sys.path.insert(0, str(shared.Path(__file__).resolve().parents[1] / "engine"))
try:
    import cut_off
    import delivery
    import economy
    import ticket_prepare
    import ticket_voice
    import worker_io
finally:
    sys.path.pop(0)

# The first start never ends by itself. The next one does the work.
SLOW = """import json, pathlib, sys, time
seen = pathlib.Path(sys.argv[1])
first = not seen.exists()
with seen.open("a") as f:
    f.write("x")
if first:
    time.sleep(120)
page = pathlib.Path("site/hours.html")
page.write_text(page.read_text() + "Saturday 9-13\\n")
print(json.dumps(dict(outcome="edited")))"""
NATIVE = agents.native


class Case(shared.Case):
    def setUp(self):
        super().setUp()
        self.set()
        self.sync()
        self.agent()
        self.complete()
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True, paused=False))
        self.enterContext(patch.object(agents, "qualified", lambda *_: True))
        self.c.commit()

    def tick(self, later=0):
        self.offset += later
        self.sync()
        self.c.call("tick", {})
        self.c.lock()
        return self.of("1")

    def starts(self):
        return self.started.read_text().count("x") if self.started.exists() else 0

    def cut(self, **fields):
        """A ticket as `recover` leaves it: its time was over while an agent worked on it."""
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        self.c.put("attempt", slot["id"], dict(slot, driver=1, automatic=True, **fields))
        work.finish(self.c, self.c.need("attempt", slot["id"]), "suspended", "stale_attempt")
        return self.of("1")

    def again(self, t):
        """What becomes of it at the next look."""
        cut_off.resume(self.c)
        return self.c.need("ticket", t["id"])


class Brief(worker_io.selectors.SelectSelector):
    """Looks at the clock often, as after waking up. The machine sleeps at the first wait in which nothing comes."""
    pause, slept = .1, False

    def select(self, timeout=None):
        ready = super().select(min(timeout, self.pause))
        Brief.slept = Brief.slept or not ready
        return ready


class Told(worker_io.selectors.SelectSelector):
    """Time passes only here, a second at most for each wait in which nothing comes. The machine sleeps at the end of the first.

    So nothing depends on how busy the machine is that runs this. One of these clocks stands still during sleep."""
    day, awake, nap = 1000.0, 0.0, 0

    def select(self, timeout=None):
        if not (ready := super().select(0)):
            step = min(timeout, 1)
            Told.day, Told.awake, Told.nap = Told.day + step + Told.nap, Told.awake + step, 0
        return ready


class Going(Case):
    def test_a_killed_process_costs_one_start_and_nobodys_time(self):
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", SLOW, str(self.started)], None)))
        home, ident, ticket = self.c.home, self.c.instance, self.of("1")["id"]
        self.c.close()
        child = os.fork()
        if not child:
            try:
                os.setsid()
                c = core.Context(home, ident, True)
                work.run(c, dict(ticket=ticket))
            finally:
                os._exit(1)
        until = time.monotonic() + 30
        while not self.starts() and time.monotonic() < until:
            time.sleep(.05)
        os.killpg(child, signal.SIGKILL)
        os.waitpid(child, 0)
        self.c = core.Context(home, ident, True)
        slot, = self.c.all("attempt")
        self.assertEqual((slot["state"], slot["launching"], self.starts()), ("active", True, 1))
        self.assertLess(abs(time.monotonic_ns() - int((home / "pulse" / slot["id"]).read_text())), 60 * 10**9)
        t = self.tick()
        self.assertEqual((t["state"], self.starts(), t["tries"], work.counted(t)), ("completed", 2, 2, 2))
        first = self.c.need("attempt", slot["id"])
        self.assertEqual((first["reason"], first["launching"]), ("launch_reconcile", False))
        self.assertEqual(list((home / "pulse").iterdir()), [])

    def test_a_program_whose_time_was_over_ends_before_the_ticket_goes_on(self):
        self.enterContext(patch.object(agents, "native", lambda *_: ([sys.executable, "-ISc", SLOW, str(self.started)], None)))
        home, ident, ticket = self.c.home, self.c.instance, self.of("1")["id"]
        self.c.close()
        child = os.fork()
        if not child:
            try:
                os.setsid()
                work.run(core.Context(home, ident, True), dict(ticket=ticket))
            finally:
                os._exit(1)
        self.addCleanup(lambda: child and os.killpg(child, signal.SIGKILL))
        until = time.monotonic() + 30
        while not self.starts() and time.monotonic() < until:
            time.sleep(.05)
        self.c = core.Context(home, ident, True)
        slot, = self.c.all("attempt")
        t = self.tick(5000)  # The machine has just woken up. The program has not noticed yet.
        self.assertEqual((t["state"], t["cause"], cut_off.why(self.c, t), self.starts()), ("suspended", "stale_attempt", None, 1))
        self.assertIn("its earlier run has to end first", work.explain(self.c, t)["next"])
        self.offset += 400
        self.assertFalse(ticket_voice._stopped(self.c, t))  # Nobody has to look.
        self.assertEqual(self.tick()["state"], "suspended")
        os.killpg(child, signal.SIGKILL)
        os.waitpid(child, 0)
        child = None
        self.assertEqual((self.tick()["state"], self.starts()), ("completed", 2))
        self.assertEqual(list((home / "pulse").iterdir()), [])

    def test_it_does_not_wait_for_a_program_that_never_ends_or_is_not_its_own(self):
        t = self.cut()
        sign = self.c.home / "pulse" / t["last_attempt"]
        sign.parent.mkdir(exist_ok=True)
        for what, ago, later, state in (("it is still there", 0, 0, "suspended"), ("it hangs", 0, 3700, "ready"),
                                        ("another program has its number now", 60, 0, "ready")):
            with self.subTest(what):
                self.c.db.execute("SAVEPOINT one")
                sign.write_text(str(time.monotonic_ns() - ago * 10**9))
                self.offset += later
                self.c.recheck = float("inf")
                self.assertEqual(self.again(t)["state"], state)
                self.assertEqual(sign.exists(), state == "suspended")
                if state == "suspended":
                    self.assertLessEqual(self.c.recheck, cut_off.now() + cut_off.BEAT)  # Nothing else says when it has ended.
                    # Only work that was cut off goes on by itself. For any other, somebody is called at once.
                    self.assertEqual([cut_off.ending(self.c, dict(t, cause=cause)) for cause in (t["cause"], "checks_failed")], [True, False])
                self.offset -= later
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def test_an_older_draft_does_not_hide_that_the_newer_one_is_lost(self):
        real = worker_io.exchange

        def exchange(*a, **k):
            found = real(*a, **k)
            self.offset += 5000
            return found
        with patch.object(worker_io, "exchange", exchange):
            first = self.tick()
            self.assertEqual((first["state"], cut_off.why(self.c, first)), ("suspended", None))
            with patch.object(agents, "snapshot", side_effect=OSError(28, "No space left on device")):
                t = self.tick()
        self.assertEqual((t["state"], t["tries"], t["checkpoint"]), ("suspended", 2, first["checkpoint"]))
        self.assertIn("its draft could not be saved", work.explain(self.c, t)["next"])
        self.assertEqual((self.again(t)["state"], cut_off.why(self.c, t)), ("suspended", "draft_not_saved"))

    def test_a_laptop_that_slept_past_the_end(self):
        real, naps = worker_io.exchange, [5000]

        def exchange(*a, **k):
            found = real(*a, **k)
            self.offset += naps.pop() if naps else 0
            return found
        with patch.object(worker_io, "exchange", exchange):
            self.assertEqual(self.tick()["state"], "suspended")
            t = self.of("1")
            self.assertEqual((t["cause"], bool(t["checkpoint"]), cut_off.why(self.c, t)), ("stale_attempt", True, None))
            t = self.tick()
        self.assertEqual((t["state"], work.counted(t)), ("completed", 2))
        # Nobody worked while it slept, so the ticket and the day are not charged for it.
        slept = next(a for a in self.c.all("attempt") if a.get("reason") == "stale_attempt")
        self.assertLess(self.c.need("reservation", slept["id"])["debit"]["seconds"], 60)
        self.assertLess(work.worked(slept), 60)
        self.assertGreater(slept["ended"] - slept["started"], 4900)

    def test_an_agent_that_slept_is_cut_off_and_one_that_is_slow_is_not(self):
        quick = [sys.executable, "-c", "import time; time.sleep(30)"]
        # The last one had used up its time when the machine fell asleep. Its half a second is exact in both clocks.
        for jump, left, away, code in ((5000, 20, False, "stale_attempt"), (5000, 20, True, "worker_lost"),
                                       (0, 1, False, "agent_timeout"), (20, 15, False, "agent_timeout"), (5000, .5, False, "agent_timeout")):
            with self.subTest(code, jump=jump, left=left), patch.multiple(Told, day=1000.0, awake=0.0, nap=jump):
                budget = dict(expires=Told.day + left, remaining_seconds=left)
                with patch.object(worker_io.time, "time", lambda: Told.day), patch.object(worker_io.time, "monotonic", lambda: Told.awake), \
                        patch.object(worker_io.selectors, "DefaultSelector", Told), self.assertRaises(core.Error) as e:
                    worker_io.exchange(quick, None, dict(os.environ), ".", b"", budget, away=away)
                self.assertEqual(e.exception.code, code)

    def test_a_run_of_minutes_is_no_sleep_and_a_clock_set_back_gives_no_more_time(self):
        """Both clocks move at the first wait in which nothing comes: the time of day, and the one that stands still during sleep."""
        quick = [sys.executable, "-c", "import time; time.sleep(5)"]
        real, steady = time.time, time.monotonic
        for what, day, awake, until, left in (("it took its time", 40, 40, 35, 90), ("the clock was set back", -1000, 40, 35, 35)):
            with self.subTest(what), patch.object(Brief, "slept", False), \
                    patch.object(worker_io.selectors, "DefaultSelector", Brief):
                budget = dict(expires=real() + until, remaining_seconds=left)
                with patch.object(worker_io.time, "time", lambda: real() + day * Brief.slept), \
                        patch.object(worker_io.time, "monotonic", lambda: steady() + awake * Brief.slept), \
                        self.assertRaises(core.Error) as e:
                    worker_io.exchange(quick, None, dict(os.environ), ".", b"", budget)
                self.assertEqual(e.exception.code, "agent_timeout")

    def test_a_step_by_hand_leaves_no_sign_of_life_and_a_strangers_process_counts_as_running(self):
        t = self.of("1")
        self.assertEqual(work.run(self.c, dict(ticket=t["id"], until="commit"))["state"], "verifying")
        self.assertEqual(list((self.c.home / "pulse").iterdir()), [])
        with patch.object(os, "kill", side_effect=PermissionError):
            self.assertTrue(work.alive(1))

    def test_only_the_time_it_worked_is_charged(self):
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        booked, limit = self.c.need("reservation", slot["id"]), slot["reserved_until"] - slot["started"]
        mine, gone, sign = os.getpid(), 1 << 30, self.c.home / "pulse" / slot["id"]
        for what, driver, began, seen, charged in (
                ("it slept", mine, 200, None, 200),
                ("it really took longer", mine, 2000, None, 2000),
                ("the machine was off", gone, -1000, 1300, 310),  # Its clock starts anew, so the last sign is the later one.
                ("only the process was killed", gone, 400, -100, 400),
                ("nobody noticed for hours", gone, 7000, -6000, limit),
                ("it left no sign, as in an older version", gone, 200, None, limit)):
            with self.subTest(what):
                self.c.db.execute("SAVEPOINT one")
                second, clock = 10**9, time.monotonic_ns()
                self.c.put("attempt", slot["id"], dict(slot, driver=driver, automatic=True))
                self.c.put("reservation", booked["id"], dict(booked, started_ns=clock - began * second))
                if seen is not None:
                    sign.parent.mkdir(exist_ok=True)
                    sign.write_text(str(clock + seen * second))
                self.offset += 9000
                work.finish(self.c, self.c.need("attempt", slot["id"]), "suspended", "stale_attempt")
                self.assertAlmostEqual(self.c.need("reservation", slot["id"])["debit"]["seconds"], charged, delta=5)
                self.assertAlmostEqual(work.worked(self.c.need("attempt", slot["id"])), charged, delta=5)
                self.assertFalse(sign.exists())
                self.offset -= 9000
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def cut_while_checked(self):
        class Killed(BaseException):
            pass
        with patch.object(delivery, "verify", side_effect=Killed), self.assertRaises(Killed):
            self.tick()
        self.c.lock()
        self.assertEqual(self.of("1")["state"], "verifying")
        self.offset += 5000
        return self.c.all("attempt")[0]

    def test_a_change_that_was_being_checked_needs_no_agent_again(self):
        slot = self.cut_while_checked()
        with patch.object(agents, "launch", side_effect=AssertionError("no agent is needed")):
            t = self.tick()
        self.assertEqual((t["state"], t["tries"], work.counted(t)), ("completed", 2, 1))
        self.assertEqual(self.c.need("attempt", slot["id"])["reason"], "stale_attempt")

    def test_finished_work_needs_hardly_any_time(self):
        self.cut_while_checked()
        work.recover(self.c)
        t = self.of("1")
        rest = work.economy._available(self.c, t, work.economy._policy(self.c, "docs"))[0]["seconds"]
        for left, state in ((100, "ready"), (0, "suspended")):
            with self.subTest(left):
                self.c.db.execute("SAVEPOINT one")
                # The owner approved this one with its time, so it gets no more.
                self.c.put("ticket", t["id"], dict(t, budget=dict(cash=0, seconds=t["budget"]["seconds"] - rest + left, compute=10**6), authorized=True))
                self.assertEqual(self.again(t)["state"], state)
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def test_an_agent_looks_again_when_the_ticket_or_a_rule_has_changed_meanwhile(self):
        slot = self.cut_while_checked()
        for change in (dict(intent={"opening-hours": 3}), dict(version=slot["version"] + 1)):
            with self.subTest(change):
                self.c.db.execute("SAVEPOINT one")
                self.c.put("attempt", slot["id"], dict(slot, **change))
                work.recover(self.c)
                t = self.again(self.of("1"))
                self.assertEqual((t["state"], bool(t["checkpoint"]), t.get("drafted")), ("ready", True, None))
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        work.recover(self.c)
        self.assertTrue(self.again(self.of("1"))["drafted"])


# Changes the first page at once and then hangs. The next start reads what it is told and does the rest.
HALF = """import json, pathlib, sys, time
given, log, first, *fails = json.load(sys.stdin), pathlib.Path(sys.argv[1]), pathlib.Path("site/hours.html"), *sys.argv[2:]
with log.open("a") as f:
    f.write(json.dumps([given.get("unfinished"), first.read_text()]) + "\\n")
if "Saturday" not in first.read_text():
    first.write_text(first.read_text() + "Saturday 9-13\\n")
    if fails:
        sys.exit(fails[0])
    time.sleep(60)
pathlib.Path("site/sign.html").write_text("Also on Saturday\\n")
print(json.dumps(dict(outcome="edited")))"""


@contextmanager
def late():
    """The agent's time is over as soon as something of its work is saved, however busy this machine is."""
    real, ahead = worker_io.store, [0]

    def store(path, data):
        real(path, data)
        ahead[0] = 10**5
    clocks = SimpleNamespace(time=lambda: time.time() + ahead[0], monotonic=lambda: time.monotonic() + ahead[0])
    with patch.object(worker_io, "store", store), patch.object(worker_io, "time", clocks):
        yield


class Ended(Case):
    """An agent that does not get to the end. Its container is a folder here, and the script in it is the real one."""
    def setUp(self):
        super().setUp()
        self.boxes, self.agent_runs = self.c.home / "boxes", HALF
        self.boxes.mkdir()
        self.fails = []
        self.enterContext(patch.object(agents, "native", self.native))
        self.enterContext(patch.object(worker_io, "EVERY", 1))
        self.enterContext(patch.object(worker_io.checks, "remove", lambda *_, **__: None))
        t = self.of("1")
        both = ["The page shows Saturday", "The sign shows Saturday"]
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(
            scope=["site/hours.html", "site/sign.html"], acceptance=both, verification={
                both[0]: dict(path="site/hours.html", contains="Saturday 9-13"), both[1]: dict(path="site/sign.html", contains="Saturday")})))
        self.sync()
        self.c.commit()

    def native(self, c, p, spec, seed, limit=None, keeps=False):
        box = Path(tempfile.mkdtemp(dir=self.boxes))
        name = "mw-" + box.name
        script = worker_io.wrapper(name if keeps else "").replace("/tmp", str(box)).replace("/seed", seed)
        return ["/bin/sh", "-c", script, "millwright", sys.executable, "-ISc", self.agent_runs, str(self.started), *self.fails], name

    def told(self):
        return [json.loads(line) for line in self.started.read_text().splitlines()]

    def done(self, t, counted=2):
        self.assertEqual((t["state"], t["tries"], work.counted(t)), ("completed", 2, counted), t["cause"])
        # The second agent starts from the half of the first one, and is told that nobody has checked it.
        first, second = self.told()
        self.assertEqual(first, [None, "Friday 9-17\n"])
        self.assertEqual(second, [dict(note=cut_off.NOTE, files=["site/hours.html"]), "Friday 9-17\nSaturday 9-13\n"])
        self.assertEqual(list((self.c.home / "saved").iterdir()), [])

    def test_an_agent_that_hangs_leaves_its_half_and_the_next_one_finishes(self):
        with late():
            t = self.tick()
        self.assertEqual((t["state"], t["cause"], bool(t["checkpoint"]), cut_off.why(self.c, t)), ("suspended", "agent_timeout", True, None))
        self.assertEqual((work.explain(self.c, t)["next"], ticket_voice._stopped(self.c, t)), ("another try after a pause", False))
        self.done(self.tick(60))

    def test_an_agent_that_fails_leaves_what_it_had_done(self):
        self.fails = ["no idea"]
        t = self.tick()
        self.assertEqual((t["state"], t["cause"], bool(t["checkpoint"])), ("suspended", "agent_failed", True))
        self.done(self.tick(60))

    def test_an_agent_at_its_usage_limit_is_followed_by_one_that_knows_what_is_there(self):
        self.fails = ["usage limit reached"]
        t = self.tick()
        self.assertEqual((t["state"], t["cause"], bool(t["checkpoint"])), ("ready", "quota", True))
        self.done(self.tick(3600), counted=1)

    def test_a_process_that_is_killed_loses_only_the_last_moments(self):
        home, ident, ticket = self.c.home, self.c.instance, self.of("1")["id"]
        self.c.close()
        child = os.fork()
        if not child:
            try:
                os.setsid()
                work.run(core.Context(home, ident, True), dict(ticket=ticket))
            finally:
                os._exit(1)
        until = time.monotonic() + 30
        while not list((home / "saved").glob("*[!w]")) and time.monotonic() < until:
            time.sleep(.05)
        os.killpg(child, signal.SIGKILL)
        os.waitpid(child, 0)
        self.c = core.Context(home, ident, True)
        t = self.tick()
        self.assertEqual(self.c.all("attempt")[0]["reason"], "launch_reconcile")
        self.done(t)

    def test_what_breaks_a_rule_is_not_taken_over(self):
        t = self.of("1")
        for what, name in (("scope", "other.html"), ("unsafe_file", ".env"), ("invalid_output", None), ("profile_changed", "sign.html"), ("fine", "sign.html")):
            with self.subTest(what):
                self.c.db.execute("SAVEPOINT one")
                slot = work.claim(self.c, dict(ticket=t["id"]))
                space = self.c.call("git.prepare", dict(ticket=t["id"], attempt=slot["id"]))
                box = Path(tempfile.mkdtemp(dir=self.boxes))
                (box / "work/site").mkdir(parents=True)
                (box / "answer").write_text("")
                for file in ("hours.html", name or "sign.html"):
                    (box / "work/site" / file).write_text("new\n")
                (box / "work/_known.md").write_text("The factory's own page beside the work")
                data = subprocess.run(["tar", "-cf", "-", "answer", "work"], cwd=box, check=True, capture_output=True).stdout
                saved = cut_off.saved(self.c, slot["id"])
                worker_io.store(saved, data)
                worker_io.store(saved, data[:1500])  # What is only a part never takes the place of a whole one.
                self.assertEqual(saved.read_bytes(), data)
                if not name:
                    saved.write_bytes(data[:1500])
                if what == "profile_changed":  # The owner has just switched this agent off.
                    self.c.put("profile", "writer", dict(self.c.need("profile", "writer"), enabled=False))
                agents.take(self.c, self.c.need("ticket", t["id"]), slot)
                fine = what == "fine"
                self.assertEqual((Path(space["paths"]["site"]) / "hours.html").read_text(), "new\n" if fine else "Friday 9-17\n")
                self.assertEqual(self.c.need("attempt", slot["id"]).get("unfinished"), ["site/hours.html", "site/sign.html"] if fine else None)
                self.assertFalse(saved.exists())
                self.assertEqual(self.c.db.execute("SELECT count(*) FROM events WHERE kind='draft_refused'").fetchone()[0], int(not fine))
                work.finish(self.c, self.c.need("attempt", slot["id"]), "suspended", "agent_timeout")
                self.assertEqual(work.explain(self.c, self.of("1")).get("draft_refused"), None if fine else dict(attempt=slot["id"], code=what))
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def test_only_news_is_handed_over_and_the_end_is_the_newest(self):
        seed = Path(tempfile.mkdtemp(dir=self.boxes))
        (seed / "site").mkdir()
        (seed / "site/a").write_text("old")
        self.agent_runs = """import pathlib, sys, time
sys.stdin.read()
def write(text):  # At once, so that nobody sees half of it.
    pathlib.Path("../new").write_text(text)
    pathlib.Path("../new").replace("site/a")
for n in range(2):
    write(str(n))
    while not pathlib.Path(sys.argv[1] + str(n)).exists():
        time.sleep(.05)
time.sleep(3)
write("end")"""
        command, name = self.native(None, None, None, str(seed), None, True)
        got, keep = [], self.c.home / "saved/one"
        read = lambda data: worker_io.tarfile.open(fileobj=worker_io.io.BytesIO(bytes(data))).extractfile("work/site/a").read()

        def store(path, data):
            got.append((path, read(data)))
            Path(str(self.started) + str(len(got) - 1)).touch()
        with patch.object(worker_io, "store", store):
            raw, failure = worker_io.exchange(command, name, dict(os.environ), str(seed), b"{}", dict(expires=time.time() + 600, remaining_seconds=600), keep=keep)
        self.assertEqual((read(raw), failure), (b"end", None))
        # Once more is fine in the moment in which the agent ends.
        self.assertEqual([x for x in got if x != (keep, b"end")], [(keep, b"0"), (keep, b"1")])

    def archive(self, text):
        box = Path(tempfile.mkdtemp(dir=self.boxes))
        (box / "work/site").mkdir(parents=True)
        (box / "answer").write_text("")
        (box / "work/site/a").write_text(text)
        return subprocess.run(["tar", "-cf", "-", "answer", "work"], cwd=box, check=True, capture_output=True).stdout

    def heard(self, *parts):
        """What comes of it when the factory reads these parts, each of them at once."""
        for n, part in enumerate(parts):
            (self.boxes / f"part{n}").write_bytes(part)
        talk = "import pathlib, sys, time\nfor name in sys.argv[1:]:\n    sys.stdout.buffer.write(pathlib.Path(name).read_bytes())\n    sys.stdout.flush()\n    time.sleep(.5)"
        got, keep = [], self.c.home / "saved/one"
        with patch.object(worker_io, "store", lambda path, data: got.append((path, bytes(data)))):
            raw, failure = worker_io.exchange([sys.executable, "-ISc", talk, *(str(self.boxes / f"part{n}") for n in range(len(parts)))], "mw-x",
                                              dict(os.environ), str(self.boxes), b"", dict(expires=time.time() + 600, remaining_seconds=600), keep=keep)
        self.assertEqual({path for path, _ in got}, {keep})
        return [data for _, data in got], raw, failure

    def test_a_factory_that_listens_late_still_gets_the_last_word(self):
        """After a stall, for example while a laptop slept, several of them come in one piece. And a mark can come in two."""
        mark, one, two, end = b"\nmw-x\n", self.archive("1"), self.archive("2"), self.archive("end")
        whole = one + mark + two + mark + end
        self.assertLess(len(whole), 65536)
        self.assertEqual(self.heard(whole), ([one, two], end, None))
        self.assertEqual(self.heard(one + mark[:3], mark[3:] + two + mark + end[:700], end[700:]), ([one, two], end, None))
        long = self.archive("1" * 30000)  # Most of it was there before the read that brings the rest and two marks.
        self.assertEqual(self.heard(long[:30000], long[30000:] + mark + two + mark + end), ([long, two], end, None))

    def test_the_end_waits_for_what_is_just_being_handed_over(self):
        """Otherwise both go into the same stream at once, and neither can be read."""
        seed = Path(tempfile.mkdtemp(dir=self.boxes))
        (seed / "site").mkdir()
        (seed / "site/a").write_text("old")
        tools, real = self.boxes / "bin", subprocess.run(["which", "tar"], check=True, capture_output=True, text=True).stdout.strip()
        tools.mkdir()
        # The first handover takes long, and the agent ends in the middle of it.
        (tools / "tar").write_text(f"""#!/bin/sh
if mkdir {tools}/first 2>/dev/null; then
  {real} "$@" >{tools}/all
  head -c 700 {tools}/all
  : >{tools}/half
  sleep 2
  tail -c +701 {tools}/all
else
  exec {real} "$@"
fi
""")
        (tools / "tar").chmod(0o700)
        self.agent_runs = f"""import pathlib, sys, time
sys.stdin.read()
pathlib.Path("site/a").write_text("half")
while not pathlib.Path("{tools}/half").exists():
    time.sleep(.05)
pathlib.Path("site/a").write_text("end")"""
        command, name = self.native(None, None, None, str(seed), None, True)
        keep = self.c.home / "saved/one"
        raw, failure = worker_io.exchange(command, name, dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"), str(seed), b"{}",
                                          dict(expires=time.time() + 600, remaining_seconds=600), keep=keep)
        self.assertEqual((raw, failure, worker_io.whole(raw)), (self.without_times(raw, b"end"), None, True))
        self.without_times(keep.read_bytes(), b"half")

    def without_times(self, data, wanted):
        """Both are one whole archive with nothing before or behind it."""
        with worker_io.tarfile.open(fileobj=worker_io.io.BytesIO(data), mode="r:") as archive:
            self.assertEqual(archive.extractfile("work/site/a").read(), wanted)
            self.assertEqual(sorted(archive.getnames()), ["answer", "work", "work/site", "work/site/a"])
        return data

    def test_an_agent_that_only_gives_advice_has_the_last_word(self):
        """Nobody takes over half an answer. So nothing is handed over on the way, and what comes is the end."""
        t = self.of("1")
        self.c.put("profile", "writer", dict(self.c.need("profile", "writer"), roles=["implementation", "foreman"]))
        self.agent_runs = """import json, pathlib, sys, time
sys.stdin.read()
for n, text in enumerate(("early", "final")):
    time.sleep(3 * n)
    pathlib.Path("brief/advice.json").write_text(json.dumps(dict(recommendation=sys.argv[2] if n else None, summary=text, uncertainty="none")))
print(json.dumps(dict(outcome="edited")))"""
        self.fails = [t["id"]]
        self.assertEqual(work.consult(self.c, dict(project="docs", tickets=[t["id"]], profile="writer", consult="Which one first?",
                                                   budget=dict(cash=0, seconds=600)))["output"]["summary"], "final")

    def test_what_cannot_be_checked_is_not_saved_on_the_way(self):
        t, seen = self.of("1"), []

        def native(c, p, spec, seed, limit, keeps):
            seen.append(keeps)
            raise core.Error("agent_failed")
        writer = self.c.need("profile", "writer")
        # The program around the agent saves something only if it gets a mark for it.
        for keeps in (True, False):
            cmd, name = NATIVE(self.c, dict(provider="codex", image=writer["image"]), {}, "/seed", 1 << 20, keeps)
            self.assertIn(worker_io.wrapper(name if keeps else ""), cmd)
        for changes, agent, keeps in (({}, {}, True), (dict(mandatory=True), {}, False), ({}, dict(response_edits=True), False),
                                      (dict(role="foreman", authorized=True, profile="writer"), dict(roles=["foreman"]), False)):
            with self.subTest([changes, agent]), patch.object(agents, "native", native):
                self.c.db.execute("SAVEPOINT one")
                self.c.put("profile", "writer", dict(writer, **agent))
                self.c.put("ticket", t["id"], dict(t, **changes))
                slot = work.claim(self.c, dict(ticket=t["id"]))
                space = self.c.call("git.prepare", dict(ticket=t["id"], attempt=slot["id"]))
                with self.assertRaises(core.Error) as caught:
                    agents.launch(self.c, self.of("1"), space, self.c.need("attempt", slot["id"]))
                self.assertEqual((caught.exception.code, seen), ("agent_failed", [keeps]))
                seen.clear()
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def test_an_earlier_state_never_stands_in_for_a_result_that_was_refused(self):
        """First it keeps to its ticket, and that is saved. How it leaves everything breaks a rule."""
        self.agent_runs = """import json, pathlib, sys, time
sys.stdin.read()
page = pathlib.Path("site/hours.html")
page.write_text(page.read_text() + "Saturday 9-13\\n")
while not list(pathlib.Path(sys.argv[2]).glob("*[!w]")):
    time.sleep(.05)
pathlib.Path("site/other.html").write_text("outside of the ticket")
print(json.dumps(dict(outcome="edited")))
sys.exit(sys.argv[3] if sys.argv[3:] else 0)"""
        for ends, cause in (([], "scope"), (["no idea"], "agent_failed")):
            with self.subTest(cause):
                self.fails = [str(self.c.home / "saved"), *ends]
                t = self.tick(60)
                last = self.c.need("attempt", t["last_attempt"])
                self.assertEqual((t["state"], t["cause"], t.get("sent_back"), last.get("unfinished"), last["draft_refused"]),
                                 ("suspended", cause, None, None, "scope"))
                self.assertNotEqual(self.c.get("checkpoint", t.get("checkpoint") or "", {}).get("attempt"), last["id"])
                self.c.put("ticket", t["id"], dict(t, state="ready", cause="once more"))
                self.c.commit()

    def test_an_agent_that_takes_more_room_than_it_may_leaves_nothing(self):
        for code, taken in (("invalid_output", False), ("storage_budget", False), ("agent_timeout", True)):
            with self.subTest(code):
                def exchange(*_, keep, **__):
                    worker_io.store(keep, self.page())
                    raise core.Error(code)
                with patch.object(worker_io, "exchange", exchange):
                    t = self.tick(3600)
                last = self.c.need("attempt", t["last_attempt"])
                self.assertEqual((t["state"], t["cause"], last.get("unfinished"), last.get("draft_refused")),
                                 ("suspended", code, ["site/hours.html"] if taken else None, None))
                self.c.put("ticket", t["id"], dict(t, state="ready", cause="once more"))
                self.c.commit()

    def page(self):
        box = Path(tempfile.mkdtemp(dir=self.boxes))
        (box / "work/site").mkdir(parents=True)
        (box / "answer").write_text("")
        (box / "work/site/hours.html").write_text("new\n")
        return subprocess.run(["tar", "-cf", "-", "answer", "work"], cwd=box, check=True, capture_output=True).stdout

    def test_a_full_disk_stops_no_agent(self):
        keep = self.c.home / "saved/one"
        worker_io.store(keep, self.page())
        with patch.object(Path, "replace", side_effect=OSError(28, "No space left on device")):
            worker_io.store(keep, self.page())
        self.assertEqual(list(keep.parent.iterdir()), [])  # What was there is not what the agent has done.

    def test_a_draft_gives_way_to_what_somebody_else_has_changed_since(self):
        with late():
            t = self.tick()
        # A killed process leaves the same draft, and only the next look at the ticket knows that it is not finished.
        self.c.put("attempt", t["last_attempt"], dict(self.c.need("attempt", t["last_attempt"]), reason="launch_reconcile"))
        self.c.put("ticket", t["id"], dict(t, cause="launch_reconcile", sent_back=None))
        root = self.c.home / "source"
        (root / "hours.html").write_text("Friday 9-18\n")
        subprocess.run(["git", "-C", str(root), "-c", "user.name=a", "-c", "user.email=a@example.invalid", "commit", "-qam", "Longer"], check=True)
        self.c.call("project.refresh", dict(project="docs", expected=self.c.need("project", "docs")["rev"]))
        with late():
            self.tick(60)
        self.assertEqual(self.told()[1], [None, "Friday 9-18\n"])


class Trying(Case):
    """When another try begins, who makes it, and when there is none. Here only the clock of the factory moves."""
    def end(self, cause="agent_timeout", took=900, **fields):
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        self.c.put("attempt", slot["id"], dict(dict(slot, driver=os.getpid(), automatic=True, goes_on=True), **fields))
        booked = self.c.need("reservation", slot["id"])
        self.offset += took
        self.c.put("reservation", slot["id"], dict(booked, started_ns=booked["started_ns"] - took * 10**9))
        work.finish(self.c, self.c.need("attempt", slot["id"]), "suspended", cause)
        self.sync()
        return self.of("1")

    def test_a_ticket_on_which_every_agent_hangs_ends_and_says_why(self):
        for most, times, why in ((3600, [1800, 2700, 3600], "tries_used_up"), (2000, [1800], "no_time_left"), (2200, [1800, 2200], "no_time_left")):
            with self.subTest(most):
                self.c.db.execute("SAVEPOINT one")
                self.sync()
                self.c.put("ticket_start", "docs", dict(self.c.need("ticket_start", "docs"), limits=dict(ticket_start.LIMITS, ticket_seconds=most)))
                got = []
                while (t := self.again(self.end()))["state"] == "suspended" and cut_off.pauses(self.c, t) or t["state"] == "ready":
                    if t["state"] == "suspended":
                        self.offset += 1800
                        self.sync()
                        t = self.again(t)
                    self.assertEqual(t["state"], "ready")
                    got.append(t["budget"]["seconds"])
                    self.assertAlmostEqual(self.reserved()["limits"]["seconds"], min(900, got[-1] - 900 * len(got)), delta=40)
                self.assertEqual((len(got), cut_off.why(self.c, t)), (len(times), why))
                for seconds, wanted in zip(got, times):  # A busy machine takes some seconds of its own.
                    self.assertTrue(wanted <= seconds <= min(wanted + 40, most), got)
                self.offset += 400
                self.assertTrue(ticket_voice._stopped(self.c, t))
                self.assertEqual(ticket_voice._text(self.c, t, [], [])[0], ticket_voice.ENDED.format(cut_off.MEANING[why]))
                self.assertIn("an agent could not finish it and " + cut_off.MEANING[why], work.explain(self.c, t)["next"])
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def test_a_time_that_somebody_chose_stays_as_it_is(self):
        t = self.end()
        self.assertEqual((t["budget"], t["usual"]), (dict(cash=0, seconds=900), dict(seconds=900)))
        before = {k: v for k, v in t.items() if k != "usual"}  # As an older version leaves a ticket.
        for what, changes, state in (("nobody chose one", {}, "ready"), ("the ticket says so", dict(budget=dict(cash=0, seconds=950)), "suspended"),
                                     ("the owner approved it", dict(authorized=True), "suspended"),
                                     ("somebody chose just as much", dict(usual={}), "suspended"),
                                     ("it came from an issue list", dict(before, usual=...), "ready"),
                                     ("it came from an error report", dict(before, usual=..., external=None, episode="e"), "ready"),
                                     ("nobody knows who chose it", dict(before, usual=..., external=None), "suspended"),
                                     ("somebody chose the other number", dict(budget=dict(cash=0, seconds=900, compute=900)), "suspended")):
            with self.subTest(what):
                self.c.db.execute("SAVEPOINT one")
                self.c.put("ticket", t["id"], {k: v for k, v in dict(t, **changes).items() if v is not ...})
                now = self.again(t)
                self.assertEqual((now["state"], cut_off.why(self.c, now)), (state, None if state == "ready" else "no_time_left"))
                self.assertAlmostEqual(now["budget"]["seconds"], 1800 if state == "ready" else changes.get("budget", t["budget"])["seconds"],
                                       delta=40 * (state == "ready"))
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        # A time from before this version stays at the limit that it had. An update starts nothing that had stopped there.
        for state in ("suspended", "repair"):
            self.c.put("ticket", t["id"], dict(t, state=state, budget=dict(cash=0, seconds=1300)))
            with self.assertRaises(core.Error) as caught:
                self.again(t)
                work.claim(self.c, dict(ticket=t["id"]))
            self.assertEqual((caught.exception.code, self.of("1")["state"]), ("budget_exhausted" if state == "repair" else "ineligible", state))
        # Once somebody gives it a budget again, all of it is used without being changed.
        kept = dict(self.of("1"), state="suspended")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=kept["rev"], changes=dict(budget=dict(cash=0, seconds=1300))))
        self.assertEqual(self.of("1")["budget"], dict(cash=0, seconds=1300, compute=1300))
        slot = work.claim(self.c, dict(ticket=t["id"]))
        self.assertAlmostEqual(self.c.need("reservation", slot["id"])["limits"]["seconds"], 400, delta=40)

    def test_all_of_a_time_that_somebody_chooses_counts(self):
        """`compute` counts the same seconds again, and nobody has to know that."""
        asked = dict(project="docs", title="Clean the sign", authorized=True)
        for n, (given, kept, usual) in enumerate((
                (None, dict(cash=0, seconds=900), dict(seconds=900)), (dict(cash=0, seconds=900), ..., None),
                (dict(cash=0, seconds=901), dict(cash=0, seconds=901, compute=901), None), (dict(cash=0, seconds=1800, compute=1000), ..., None),
                (dict(cash=0), ..., None))):
            with self.subTest(given):
                t = self.c.call("ticket.submit", dict(asked, title=f"Clean sign {n}", **({"budget": given} if given else {})))
                self.assertEqual((t["budget"], t.get("usual")), (given if kept is ... else kept, usual))
        # A feature's own budget counts for all its parts as well.
        whole = self.c.call("ticket.submit", dict(asked, title="Clean all signs", budget=dict(cash=0, seconds=1800)))
        part = self.c.call("ticket.submit", dict(asked, title="Clean the first", parent=whole["id"], budget=dict(cash=0, seconds=1500)))
        left = lambda: economy._available(self.c, self.c.need("ticket", part["id"]), economy._policy(self.c, "docs"))[0]
        self.assertEqual((left()["seconds"], left()["compute"]), (1500, 1500))
        self.c.put("ticket", whole["id"], dict(whole, budget=dict(cash=0, seconds=1800)))  # As an older version leaves it.
        self.assertEqual((left()["seconds"], left()["compute"]), (1500, 900))
        for odd in ("much", dict(seconds="many")):
            self.assertEqual(economy.whole(odd), odd)  # Whatever it is, the check of the ticket refuses it.
        # Advice is one run, and its budget is compared word for word with what was agreed.
        with patch.object(self.c, "consultation", dict(tickets=[]), create=True):
            advice = work.submit(self.c, dict(asked, title="What next", role="foreman", budget=dict(cash=0, seconds=1800)))
        self.assertEqual(advice["budget"], dict(cash=0, seconds=1800))

    def test_whoever_names_only_the_money_chose_no_time(self):
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(budget=dict(cash=0))))
        t = self.again(self.end())
        self.assertEqual((t["state"], set(t["usual"])), ("ready", {"seconds", "compute"}))
        self.assertAlmostEqual(t["budget"]["seconds"], 1800, delta=40)
        t = self.again(self.end())  # And once more, from what the factory gave it.
        self.assertAlmostEqual(t["budget"]["seconds"], 2700, delta=80)

    def test_a_time_that_somebody_chooses_is_theirs_from_then_on(self):
        t = self.of("1")
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(budget=dict(cash=0, seconds=900))))
        self.assertEqual((self.again(t := self.end())["state"], cut_off.why(self.c, t)), ("suspended", "no_time_left"))

    def test_a_held_ticket_stays_where_it_is_however_long(self):
        """Its work is ready to go on, and the hold alone keeps it from starting."""
        t = self.end()
        self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=True))
        self.again(t)
        self.offset += 9 * 86400
        self.sync()
        self.agent(expires=core.now() + 10**6)
        for hold, blockers in ((True, ["held"]), (False, [])):
            t = self.of("1")
            self.c.call("ticket.hold", dict(ticket=t["id"], expected=t["rev"], hold=hold))
            self.assertEqual((self.again(t)["state"], work.blockers(self.c, self.of("1"))), ("ready", blockers))

    def test_what_may_have_landed_is_not_done_again_by_itself(self):
        t = self.end()
        self.c.put("ticket", t["id"], dict(t, candidate="landing"))
        self.c.put("pr", "landing", dict(project="docs", state="landing"))
        self.assertEqual((self.again(t)["state"], cut_off.why(self.c, self.of("1"))), ("suspended", "may_have_landed"))

    def test_an_agent_that_fails_at_once_is_not_asked_again_at_once(self):
        for pause in (60, 300, 1800):
            t = self.end("agent_failed", took=5)
            self.c.recheck = float("inf")
            self.assertEqual(self.again(t)["state"], "suspended")
            self.assertEqual(work.explain(self.c, t)["waits_until"], self.c.need("attempt", t["last_attempt"])["started"] + pause)
            self.assertEqual(self.c.recheck, cut_off.pauses(self.c, t))
            self.offset += pause // 3
            self.assertFalse(ticket_voice._stopped(self.c, t))  # Nobody has to look.
            self.assertEqual(self.again(t)["state"], "suspended")
            self.offset += pause
            self.sync()
            self.assertEqual(self.again(t)["state"], "ready")
        self.assertEqual(cut_off.why(self.c, self.end("agent_failed", took=5)), "tries_used_up")

    def test_another_agent_that_may_do_it_goes_first(self):
        self.agent("zoe")
        self.assertEqual(self.reserved()["profile"], "writer")
        self.again(self.end())
        again = self.reserved()
        self.assertEqual((again["profile"], again["alternatives"]["writer"]["not_finished"]), ("zoe", 1))
        self.assertNotIn("not_finished", again["alternatives"]["zoe"])
        # Both failed once, so the order is the usual one.
        self.again(self.end())
        self.assertEqual(self.reserved()["profile"], "writer")
        # What was done before the ticket changed says nothing about it now.
        t = self.of("1")
        self.c.put("ticket", t["id"], dict(t, version=t.get("version", 0) + 1))
        self.assertNotIn("not_finished", self.reserved()["alternatives"]["writer"])

    def test_an_update_starts_nothing_that_was_waiting_before_it(self):
        for cause in cut_off.ENDED:
            with self.subTest(cause):
                self.c.db.execute("SAVEPOINT one")
                self.sync()
                t = self.end(cause, goes_on=None)  # As an older version leaves it.
                self.offset += 3600
                self.sync()
                self.assertEqual((self.again(t)["state"], cut_off.why(self.c, t), cut_off.pauses(self.c, t)), ("suspended", None, None))
                self.assertEqual(ticket_voice._text(self.c, t, [], [])[0], ticket_voice.STOPPED.format(cause))
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")

    def test_who_works_step_by_step_decides_what_comes_next(self):
        t = self.end()
        last = self.c.need("attempt", t["last_attempt"])
        self.c.put("attempt", last["id"], dict(last, automatic=False))
        self.assertEqual((self.again(t)["state"], cut_off.why(self.c, t), cut_off.pauses(self.c, t)), ("suspended", None, None))

    def test_earlier_tries_are_not_counted_twice_in_the_day(self):
        """The day has room for what the ticket may still take, and not for all it asks for."""
        rule = self.c.need("ticket_start", "docs")
        self.c.put("ticket_start", "docs", dict(rule, limits=dict(ticket_start.LIMITS, day_seconds=1900)))
        t = self.again(self.end())
        self.assertEqual((t["state"], work.blockers(self.c, t)), ("ready", []))
        self.c.put("ticket_start", "docs", dict(rule, limits=dict(ticket_start.LIMITS, day_seconds=1700)))
        self.assertIn("start_day", work.blockers(self.c, t))

    def test_saved_work_of_a_run_that_is_over_is_removed(self):
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        (self.c.home / "saved").mkdir()
        for name in (slot["id"], "gone", "gone.new"):
            (self.c.home / "saved" / name).write_bytes(b"x")
        cut_off.resume(self.c)
        self.assertEqual([p.name for p in (self.c.home / "saved").iterdir()], [slot["id"]])
        work.finish(self.c, slot, "cancelled", "nobody wants it")  # Also where nothing goes on by itself.
        self.assertEqual(list((self.c.home / "saved").iterdir()), [])


class Overtaken(Case):
    """What the work must keep to is changed while an agent works on it, or while its work is checked."""
    def setUp(self):
        super().setUp()
        self.decide(1)

    def decide(self, value):
        q = self.c.call("decision.ask", dict(
            project="docs", tickets=[self.of("1")["id"]], rule="hours", scope="docs", audience=["owner"], fields=["until"],
            question="Until when?", options=[1, 2], recommendation="1", evidence=["terms"]))
        self.c.call("decision.answer", dict(question=q["id"], expected=q["rev"], answer={"until": value}, rationale="So it is"))

    def read_again(self):
        root = self.c.home / "source"
        (root / "news.html").write_text("Closed in May\n")
        for command in (["add", "-A"], ["-c", "user.name=a", "-c", "user.email=a@example.invalid", "commit", "-qm", "News"]):
            subprocess.run(["git", "-C", str(root), *command], check=True)
        self.c.call("project.refresh", dict(project="docs", expected=self.c.need("project", "docs")["rev"]))

    def during(self, module, name, change):
        """Change something at the first call of this step."""
        real, todo = getattr(module, name), [change]

        def step(*a, **k):
            result = real(*a, **k) if module is worker_io else None
            if todo:
                self.c.lock()
                todo.pop()()
                self.c.unlock()
                if module is delivery:
                    self.c.lock()
            return result if module is worker_io else real(*a, **k)
        return patch.object(module, name, step)

    def goes_on(self, module, name, change, why, **launch):
        with self.during(module, name, change):
            stopped = self.tick()
        self.assertEqual((stopped["state"], stopped["cause"], bool(stopped["checkpoint"])), ("suspended", why, True))
        self.assertIsNone(cut_off.why(self.c, stopped))
        with patch.object(agents, "launch", wraps=agents.launch) as launched:
            t = self.tick()
        self.assertEqual((t["state"], launched.call_count), ("completed", 1 if name == "exchange" or why == "stale_intent" else 0), t["cause"])
        return t

    def test_a_renewed_agent(self):
        self.goes_on(worker_io, "exchange", lambda: self.agent(expires=core.now() + 10**7), "profile_changed")

    def test_a_project_that_was_read_again(self):
        self.goes_on(worker_io, "exchange", self.read_again, "stale_policy")

    def test_a_rule_that_was_decided_anew(self):
        self.goes_on(worker_io, "exchange", lambda: self.decide(2), "stale_intent")

    def test_finished_work_is_only_checked_again_also_on_newer_source(self):
        t = self.goes_on(delivery, "verify", self.read_again, "stale_policy")
        self.assertEqual(work.counted(t), 1)

    def take_in(self):
        root = self.c.home / "prices"
        repo(root, {"list.html": "Bread 3\n"})
        asked = dict(project="docs", expected=self.c.need("project", "docs")["rev"], name="prices", path=str(root))
        shown = self.c.call("project.extend", asked)
        self.assertEqual((shown["tickets"], shown["by_hand"]), ([self.of("1")["id"]], []))
        self.c.call("project.extend", dict(asked, approve=shown["approve"]))

    def test_a_project_that_took_in_another_repository(self):
        scope = self.of("1")["scope"]
        t = self.goes_on(worker_io, "exchange", self.take_in, "stale_policy")
        first, last = (self.c.need("workspace", a["id"]) for a in self.c.all("attempt") if a["ticket"] == t["id"])
        self.assertEqual((set(first["paths"]), set(last["paths"])), ({"site"}, {"site", "prices"}))
        self.assertEqual(t["scope"], scope)
        sent = self.c.need("release", t["release"])["manifest"]
        self.assertEqual((set(sent["pins"]), sent["reconciliation"]["material"]), ({"site", "prices"}, ["site/hours.html"]))

    def test_finished_work_is_only_checked_again_when_the_project_took_in_another_repository(self):
        t = self.goes_on(delivery, "verify", self.take_in, "stale_policy")
        self.assertEqual(work.counted(t), 1)

    def test_an_agent_looks_at_finished_work_again_when_a_rule_has_changed(self):
        self.goes_on(delivery, "verify", lambda: self.decide(2), "stale_intent")

    def forbidden(self, change, blocker):
        with self.during(worker_io, "exchange", change):
            stopped = self.tick()
        self.assertIn(stopped["cause"], cut_off.CUT)
        t = self.tick()
        self.assertEqual((t["state"], t["tries"]), ("ready", stopped["tries"]))
        self.assertIn(blocker, " ".join(work.blockers(self.c, t)))

    def test_an_agent_that_may_no_longer_work_is_not_started(self):
        self.forbidden(lambda: self.agent(enabled=False), "no_agent")

    def test_a_rule_that_was_withdrawn_is_asked_for_first(self):
        def withdraw():
            rule = self.c.need("decision", "hours")
            self.c.call("decision.revise", dict(rule="hours", expected=rule["rev"], answer=rule["answer"], withdraw=True, rationale="No longer"))
        self.forbidden(withdraw, "decision:hours")


class Waiting(Case):
    def test_what_is_not_certain_waits_for_a_person_and_says_why(self):
        t = self.cut()
        last = self.c.need("attempt", t["last_attempt"])
        self.c.put("candidate", "c1", dict(ticket=t["id"]))
        for code, kind, key, value in (
                ("may_have_landed", "ticket", t["id"], dict(t, review_target=dict(number=1))),
                ("may_have_landed", "ticket", t["id"], dict(t, review_submission=dict(publication="p"))),
                ("may_have_landed", "pr", "landing", dict(project="docs", state="landing")),
                ("done_by_hand", "attempt", last["id"], dict(last, automatic=False)),
                ("draft_not_saved", "workspace", last["id"], dict(ticket=t["id"])),
                ("long_ago", "attempt", last["id"], dict(last, ended=last["ended"] - 8 * 86400)),
                ("too_often", "ticket", t["id"], dict(t, tries=4))):
            with self.subTest(code, kind=kind):
                self.c.db.execute("SAVEPOINT one")
                if kind == "pr":
                    self.c.put("ticket", t["id"], dict(t, candidate=key))
                self.c.put(kind, key, value)
                now = self.again(t)
                self.assertEqual((now["state"], cut_off.why(self.c, now)), ("suspended", code))
                self.assertIn(cut_off.MEANING[code], work.explain(self.c, now)["next"])
                self.assertIn(cut_off.MEANING[code], ticket_voice._text(self.c, dict(now, state="suspended"), [], [])[0]) if ticket_voice._stopped(self.c, now) else None
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        self.offset += 6 * 86400  # The factory may have been paused for some days.
        self.assertEqual(self.again(t)["state"], "ready")

    def test_another_machine_that_never_came_back_and_a_cost_nobody_knows(self):
        t = self.of("1")
        slot = work.claim(self.c, dict(ticket=t["id"]))
        booked = self.c.need("reservation", slot["id"])
        self.c.put("worker", "far", dict(self.c.need("worker", "local")))
        self.c.put("attempt", slot["id"], dict(slot, worker="far"))
        self.c.put("reservation", booked["id"], dict(booked, metered=True, limits=dict(booked["limits"], cash=3), debit=dict(booked["debit"], cash=3)))
        self.offset += 9000
        recovered, = work.recover(self.c)
        booked = self.c.need("reservation", slot["id"])
        self.assertEqual((recovered["cause"], booked["debit"]["cash"]), ("stale_attempt", 3))
        paid = self.c.need("profile", booked["profile"])
        self.c.put("profile", paid["id"], dict(paid, metered=True, enforced_cash=3))
        self.assertAlmostEqual(booked["debit"]["seconds"], slot["reserved_until"] - slot["started"], delta=5)
        # That was all the money of the ticket. More time never means more money.
        self.assertEqual((self.again(recovered)["state"], cut_off.why(self.c, recovered)), ("suspended", "no_money_left"))
        for key in ("factory", "project-docs"):
            self.c.put("allowance", key, dict(limits=dict(cash=9)))
        for cash, state in ((5, "suspended"), (6, "ready")):
            recovered = self.c.put("ticket", t["id"], dict(self.c.need("ticket", t["id"]), budget=dict(t["budget"], cash=cash)))
            with self.subTest(cash):
                self.c.db.execute("SAVEPOINT one")
                self.assertEqual(self.again(recovered)["state"], state)
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        # With 2 left, another agent may do it that costs nothing for each run.
        self.c.put("profile", "subscribed", {k: v for k, v in paid.items() if k not in ("id", "rev")})
        recovered = self.c.put("ticket", t["id"], dict(self.c.need("ticket", t["id"]), budget=dict(t["budget"], cash=5)))
        for enabled, named, state in ((False, None, "suspended"), (False, [paid["id"], "subscribed"], "suspended"), (True, None, "ready")):
            self.c.put("profile", "subscribed", dict(self.c.need("profile", "subscribed"), enabled=enabled))
            recovered = self.c.put("ticket", t["id"], dict(self.c.need("ticket", t["id"]), profiles=named))
            self.assertEqual(self.again(recovered)["state"], state)
        # What comes back from there afterwards is turned away.
        with self.assertRaises(core.Error) as e:
            work.current(self.c, t["id"])
        self.assertEqual(e.exception.code, "missing")

    def test_after_three_cuts_it_says_so_until_somebody_changes_it(self):
        for n in range(3):
            t = self.cut()
            self.assertEqual(self.again(t)["state"], "suspended" if n == 2 else "ready")
        self.assertEqual((work.counted(t), cut_off.why(self.c, t)), (3, "too_often"))
        self.offset += 400
        self.assertIn("it was cut off too often", ticket_voice._text(self.c, t, [], [])[0])
        self.c.call("ticket.revise", dict(ticket=t["id"], expected=t["rev"], changes=dict(max_attempts=8)))
        self.sync()
        self.assertEqual(self.again(self.cut())["state"], "ready")

    def test_other_reasons_and_other_kinds_of_work_keep_their_own_rules(self):
        t = self.cut()
        for changes in (dict(cause="checks_failed"), dict(role="foreman"), dict(role="evaluation"), dict(experiment="e"), dict(state="repair")):
            with self.subTest(changes):
                self.c.db.execute("SAVEPOINT one")
                self.c.put("ticket", t["id"], dict(t, **changes))
                self.assertEqual(self.again(t)["state"], changes.get("state", "suspended"))
                self.c.db.execute("ROLLBACK TO one")
                self.c.db.execute("RELEASE one")
        # The filling in of a ticket is tried again later, and has not failed for good.
        self.c.put("ticket_fill", t["id"], dict(key="k", state="queued", runs=1))
        ticket_prepare._failed(self.c, dict(prepares=t["id"], key="k"), "stale_attempt")
        self.assertIsNone(self.c.need("ticket_fill", t["id"])["key"])
        for why in ("stale_policy", "profile_changed"):  # Nor does it count as a try when something around it was changed.
            row = self.c.put("ticket_fill", t["id"], dict(self.c.need("ticket_fill", t["id"]), key="k", state="queued", runs=1))
            ticket_prepare._failed(self.c, dict(prepares=t["id"], key="k"), why)
            self.assertEqual((self.c.need("ticket_fill", t["id"])["key"], self.c.need("ticket_fill", t["id"])["runs"]), (None, 0), row)
        # Somebody put it on hold in the meantime. It goes back in line and does not start.
        self.c.put("ticket", t["id"], dict(t, hold="later"))
        self.assertIn("held", work.blockers(self.c, self.again(t)))


class Probe(test_commission_inventory.CommissionInventory):
    def test_a_test_of_the_machine_does_not_go_on(self):
        _, t, last = self.lost()
        self.c.put("attempt", last["id"], dict(last, automatic=True))
        self.assertIsNone(cut_off.why(self.c, t))  # Only its being a test of the machine speaks against it.
        cut_off.resume(self.c)
        self.assertEqual(self.c.need("ticket", t["id"])["state"], "suspended")


def load_tests(loader, *_):
    own = [case(name) for case in (Going, Ended, Trying, Overtaken, Waiting) for name in vars(case) if name.startswith("test_")]
    return unittest.TestSuite([*own, Probe("test_a_test_of_the_machine_does_not_go_on")])


if __name__ == "__main__":
    unittest.main()
