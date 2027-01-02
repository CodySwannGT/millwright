"""Work that finds this machine full runs its session on another one. Everything else stays in the factory."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch as mock

from helper import ROOT
sys.path.insert(0, str(ROOT / "engine"))
import agent_limit
import agents
import reach
from core import Context, Error, now
from test_control import patch, repo
import work

IMAGE = "example.invalid/agent@sha256:" + "a" * 64
# Another machine without Docker: the same container command, with its three places moved into a directory of its own.
DOCKER = r"""#!%s
import os, re, shutil, signal, subprocess, sys, tempfile
from pathlib import Path
root, args = Path(os.environ["MACHINE"]), sys.argv[1:]
with open(root / "calls", "a") as f: print(*args[:2], file=f)
names = root / "names"; names.mkdir(exist_ok=True)
if args[:2] == ["rm", "-f"]:
    try: os.killpg(int((names / args[2]).read_text()), signal.SIGKILL)
    except (OSError, ValueError): sys.exit(1)
    (names / args[2]).unlink(missing_ok=True); sys.exit(0)
if args[:2] == ["container", "inspect"]: sys.exit(not (names / args[2]).exists())
if args[1] == "inspect": sys.exit((root / "missing").exists())
assert args[0] == "run" and "--read-only" in args and "--cap-drop=ALL" in args
if (root / "broken").exists(): sys.exit(125)
mounts = dict(re.search("src=([^,]+),dst=(/[a-z.]+)", a).groups()[::-1] for a in args if a.startswith("type="))
name, box = args[args.index("--name") + 1], Path(tempfile.mkdtemp(dir=root))
places = dict(mounts, **{"/login": str(root / "volumes" / mounts.get("/login", "")), "/tmp": str(box)})
inside = [re.sub(r"/(seed|login|tmp|input\.tar)\b", lambda m: places[m[0]], a) for a in args[args.index("--entrypoint") + 3:]]
p = subprocess.Popen(["/bin/sh", *inside], cwd=box, start_new_session=True,
                     env=dict(PATH=os.environ["PATH"], HOME=str(box / "home"), TMPDIR=str(box), MACHINE=str(root)))
(names / name).write_text(str(p.pid))
rc = p.wait(); (names / name).unlink(missing_ok=True); shutil.rmtree(box, ignore_errors=True)
sys.exit(rc if rc >= 0 else 137)
"""
CLAUDE = r"""#!%s
import json, os, pathlib, sys, time
root, home, given = pathlib.Path(os.environ["MACHINE"]), pathlib.Path(os.environ["HOME"]), json.load(sys.stdin)
does = (root / "does").read_text()
login = home / ".claude/.credentials.json"
assert login.read_text().startswith("login"), "no login"
(home / ".claude/history").write_text(given["work"]["title"])
(root / "began").write_text(given["work"]["title"])
if does == "slow": time.sleep(60)
if does == "half":
    pathlib.Path("site/f1").write_text("half\n")
    time.sleep(60)
if does == "quota": sys.exit("usage limit reached")
if does == "signed out": sys.exit("authentication failed")
if does == "fail": sys.exit("no idea")
if does == "crash": sys.exit(3)
if does == "renew": login.write_text("login 2")
for page in pathlib.Path("site").glob("f*"):
    if page.name in given["work"]["title"]: page.write_text("two\n")
if does == "elsewhere": pathlib.Path("site/other").write_text("two\n")
print(json.dumps(dict(type="result", is_error=False, session_id="s", usage=dict(input_tokens=3, output_tokens=2))))
"""


class Machine(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.far = self.root / "far"
        (self.far / "bin").mkdir(parents=True)
        for name, text in (("docker", DOCKER), ("claude", CLAUDE)):
            (self.far / "bin" / name).write_text(text % sys.executable)
            (self.far / "bin" / name).chmod(0o755)
        self.login = self.far / "volumes/agent-login/.claude/.credentials.json"
        self.login.parent.mkdir(parents=True)
        self.login.write_text("login 1")
        self.does("edit")
        self.settings()

    def does(self, what):
        (self.far / "does").write_text(what)

    def settings(self, **changes):
        f = self.far / "sessions.json"
        f.write_text(json.dumps(dict(dict(slots=2, seconds=60, memory="1g", directory=str(self.far / "sessions"), providers=dict(
            claude=dict(image=IMAGE, network="agents", volume="agent-login", login=[".claude/.credentials.json"]))), **changes)))
        f.chmod(0o600)

    def command(self, *_):
        return [sys.executable, "-B", str(ROOT / "scripts/worker_host.py"), str(self.far / "sessions.json")]

    def environment(self):
        return dict(PATH=f"{self.far / 'bin'}:{os.environ['PATH']}", MACHINE=str(self.far), HOME=str(self.far))

    def nothing_left(self):
        """No container, no source, no history of the client. Only the login."""
        self.assertEqual([x.name for x in (self.far / "names").iterdir()], [])
        self.assertEqual([x.name for x in (self.far / "sessions").iterdir() if x.is_dir()], [])
        self.assertEqual([x for x in (self.far / "volumes").rglob("*") if x.is_file()], [self.login])


class Sending(Machine):
    """A factory whose only slot is taken, and another machine it may use."""
    FILES = {"f1": "one\n", "f2": "one\n", "f3": "one\n"}

    def setUp(self):
        super().setUp()
        self.c = c = Context(self.root / "home", "initial", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        self.enterContext(mock.object(agents, "qualified"))
        self.enterContext(mock("metric_events.host_sample", return_value={}))
        self.enterContext(mock.object(reach, "_command", side_effect=self.command))
        self.enterContext(mock.object(reach, "_environment", side_effect=self.environment))
        for name in ("one", "two"):
            repo(self.root / name, self.FILES)
            c.call("project.adopt", dict(id=name, repos={"site": str(self.root / name)},
                                         policy=dict(static_only=True, **({"workers": ["far"]} if name == "one" else {}))))
        c.call("profile.put", dict(id="writer", provider="claude", image=IMAGE, volume="here-login", network="agents",
                                   authorized=True, expires=now() + 10**6, expected=0))
        self.place = c.call("worker.reach", dict(id="far", host="far"))
        self.full()

    def full(self, yes=True):
        """A session of another ticket keeps the only slot here."""
        if not self.c.get("ticket", "busy"):
            self.ticket("two", id="busy", scope=["site/else"])
        self.c.put("attempt", "other", dict(state="active" if yes else "completed", worker="local", ticket="busy", started=now()))
        self.c.put("ticket", "busy", dict(self.c.need("ticket", "busy"), state="implementing", attempt="other"))
        self.c.commit()

    def ticket(self, project="one", n=1, **fields):
        name = f"f{n}"
        return self.c.call("ticket.submit", dict(dict(
            id=f"{project}-{n}", project=project, title=f"Change {name}", authorized=True, profile="writer", scope=["site/" + name],
            acceptance=[name], verification={name: dict(path="site/" + name, equals="two\n")}), **fields))

    def run_it(self, id="one-1", **fields):
        return self.c.call("run", dict(ticket=id, **fields))

    def reasons(self, id="one-1"):
        return self.c.call("explain", dict(ticket=id))["reasons"]

    def row(self):
        return self.c.need("reach", "far")


class Out(Sending):
    def test_a_full_factory_sends_the_session_out_and_checks_what_comes_back(self):
        self.ticket()
        self.assertEqual(self.reasons(), [])
        done = self.run_it()
        self.assertEqual(done["state"], "completed")
        x = self.c.need("attempt", done["last_attempt"])
        self.assertEqual((x["worker"], x["place"], x["launched"], x["container"]), ("local", "far", True, None))
        self.assertEqual((x["usage"]["input"], x["usage"]["output"]), (3, 2))
        self.assertTrue(self.c.need("proof", done["candidate"])["passed"])
        self.assertEqual((self.far / "began").read_text(), "Change f1")
        self.assertEqual(self.login.read_text(), "login 1")
        self.nothing_left()

    def test_with_room_here_nothing_goes_out(self):
        self.full(False)
        self.ticket()
        with mock.object(agents, "launch", side_effect=Error("agent_failed")), self.assertRaises(Error):
            self.run_it()
        self.assertNotIn("place", self.c.need("attempt", self.c.need("ticket", "one-1")["last_attempt"]))

    def test_without_another_machine_nothing_changes(self):
        self.ticket()
        self.c.call("worker.reach", dict(id="far", enabled=False))
        self.assertEqual(self.reasons(), ["worker_busy", "capacity"])
        with self.assertRaises(Error):
            self.run_it()
        self.assertFalse((self.far / "began").exists())

    def test_only_approved_code_and_only_an_agent_that_is_there(self):
        full = ["worker_busy", "capacity"]
        self.ticket("two")  # The owner named no machine for this project.
        self.assertEqual(self.reasons("two-1"), full)
        self.ticket()
        for change in (dict(provider="codex"), dict(metered=True), dict(resume="s"), dict(authorized=False),
                       dict(expires=now() - 1), dict(blocked_until=now() + 60), dict(enabled=False)):
            p = self.c.need("profile", "writer")
            with self.subTest(change):
                self.c.put("profile", "writer", {**{k: v for k, v in p.items() if k != "rev"}, **change})
                self.assertIsNone(work.placement(self.c, self.c.need("project", "one"), self.c.need("ticket", "one-1"))[1])
            self.c.put("profile", "writer", {k: v for k, v in p.items() if k != "rev"})
        self.assertEqual(self.reasons(), [])
        # A machine that is approved for somebody else stays out of it, however much room it has.
        self.c.put("reach", "another", dict(self.row(), slots=9))
        self.c.put("attempt", "out", dict(state="active", worker="local", ticket="busy", place="far", started=now()))
        place = lambda: work.placement(self.c, self.c.need("project", "one"), self.c.need("ticket", "one-1"))[1]
        self.assertEqual(place()["id"], "far")
        self.c.put("reach", "far", dict(self.row(), enabled=False))
        self.assertIsNone(place())
        self.assertEqual(self.reasons(), full)
        self.c.put("reach", "far", dict(self.row(), enabled=True))
        self.ticket(n=2, role="maintenance")
        self.assertEqual(self.reasons("one-2"), full)
        self.assertFalse((self.far / "began").exists())

    def test_a_machine_takes_as_many_as_it_has_slots(self):
        self.ticket()
        for n, state in enumerate(({}, {"launched": True}, {})):
            self.c.put("attempt", f"out-{n}", dict(state="active", worker="local", ticket="busy", place="far", started=now(), **state))
        self.assertEqual(self.reasons(), ["worker_busy", "capacity"])  # Two run there. The third one came back and is here.
        self.c.put("attempt", "out-2", dict(self.c.need("attempt", "out-2"), state="completed"))
        self.assertEqual(self.reasons(), [])
        # Sessions elsewhere take no slot here.
        self.full(False)
        self.c.put("attempt", "out-1", dict(self.c.need("attempt", "out-1"), state="completed"))
        self.assertEqual(work.placement(self.c, self.c.need("project", "one"), self.c.need("ticket", "one-1")), ([], None))

    def test_only_a_run_of_the_factory_sends_work_out(self):
        t = self.ticket()
        with self.assertRaises(Error) as raised:
            self.c.call("claim", dict(ticket="one-1", expected=t["rev"]))
        self.assertEqual(raised.exception.code, "ineligible")

    def test_finished_work_stays_here(self):
        self.ticket()
        self.c.put("ticket", "one-1", dict(self.c.need("ticket", "one-1"), drafted="d", checkpoint="d"))
        with mock.object(work, "drafted", return_value=True):
            self.assertEqual(self.reasons(), ["worker_busy", "capacity"])
            # So the pause of the other machine says nothing about when this one goes on.
            self.full(False)
            self.resting()
            self.c.put("reach", "far", dict(self.row(), away=now() + 60))
            seen = self.c.call("explain", dict(ticket="one-1"))
            self.assertEqual((seen["reasons"], seen["waits_until"]), (["agent_limit"], self.c.need("agent_limit", "writer")["until"]))

    def lost(self, code):
        """The ticket goes back in line without using up a try, and the machine is left alone for a while."""
        with self.assertRaises(Error) as raised:
            self.run_it()
        self.assertEqual(raised.exception.code, "worker_lost", raised.exception)
        t, row = self.c.need("ticket", "one-1"), self.row()
        self.assertEqual((t["state"], t["cause"], work.counted(t)), ("ready", "worker_lost", 0))
        self.assertEqual((row["reason"], row["enabled"]), (code, True))
        self.assertGreater(row["away"], now() + 20)
        self.assertEqual(self.reasons(), ["worker_busy", "capacity"])
        self.nothing_left()

    def test_a_cut_connection_ends_the_session_there_and_frees_the_ticket_here(self):
        self.ticket()
        self.does("slow")
        started, real = [], subprocess.Popen

        def popen(cmd, *a, **k):
            p = real(cmd, *a, **k)
            if "worker_host.py" in str(cmd) and k.get("stdin") == subprocess.PIPE:
                started.append(p)
            return p

        # Between the two machines sits a process like ssh. Killing it is the cut.
        link = ("import subprocess, sys, threading, os\n"
                "pipe = subprocess.PIPE\n"
                "p = subprocess.Popen(sys.argv[1:], stdin=pipe, stdout=pipe, stderr=pipe, start_new_session=True)\n"
                "def go(a, b):\n"
                "    while d := os.read(a, 65536): os.write(b, d)\n"
                "    os.close(b)\n"
                "pairs = (0, p.stdin.fileno()), (p.stdout.fileno(), 1), (p.stderr.fileno(), 2)\n"
                "all = [threading.Thread(target=go, args=x, daemon=True) for x in pairs]\n"
                "[t.start() for t in all]; [t.join() for t in all[1:]]\n"
                "os._exit(p.wait())\n")

        def cut():
            until = time.monotonic() + 30
            while not (self.far / "began").exists() and time.monotonic() < until:
                time.sleep(.02)
            started[0].kill()
        command = [sys.executable, "-c", link, *self.command()]
        with mock.object(reach, "_command", return_value=command), mock.object(subprocess, "Popen", side_effect=popen):
            began = time.monotonic()
            cutter = threading.Thread(target=cut)
            cutter.start()
            with self.assertRaises(Error) as raised:
                self.run_it()
            cutter.join()
        self.assertEqual(raised.exception.code, "worker_lost")
        self.assertLess(time.monotonic() - began, 30, "the factory waits for a machine that is gone")
        until = time.monotonic() + 15
        while any((self.far / "names").iterdir()) or any(x.is_dir() for x in (self.far / "sessions").iterdir()):
            self.assertLess(time.monotonic(), until, "the session goes on without the factory")
            time.sleep(.05)
        self.nothing_left()
        t = self.c.need("ticket", "one-1")
        self.assertEqual((t["state"], work.counted(t)), ("ready", 0))
        # Later the same machine finishes it.
        self.does("edit")
        self.c.put("reach", "far", dict(self.row(), away=0))
        self.assertEqual(self.run_it()["state"], "completed")
        self.assertEqual((self.row()["failed"], self.row()["away"]), (0, 0))

    def test_what_is_wrong_with_the_machine_is_no_failure_of_the_ticket(self):
        self.ticket()
        expected = {"quota": "quota", "signed out": "reauthenticate", "busy": "worker_lost", "broken": "worker_lost"}
        for does, code in expected.items():
            with self.subTest(does):
                self.c.put("reach", "far", dict(self.row(), away=0))
                (self.far / "broken").unlink(missing_ok=True)
                if does == "broken":
                    (self.far / "broken").touch()
                self.does(does)
                self.settings(**({"providers": {}} if does == "busy" else {}))
                self.lost(code)
        self.assertEqual(self.row()["failed"], 4)
        self.assertNotIn("exhausted", self.c.need("ticket", "one-1"))  # The agent here still has its own allowance.

    def test_a_machine_that_shuts_down_is_no_failure_of_the_ticket(self):
        """The connection still stands then. Only what the other machine answers tells the two apart."""
        self.ticket()
        self.does("slow")
        started, real = [], subprocess.Popen

        def popen(cmd, *a, **k):
            p = real(cmd, *a, **k)
            if "worker_host.py" in str(cmd) and k.get("stdin") == subprocess.PIPE:
                started.append(p)
            return p

        def program():
            started[-1].send_signal(signal.SIGTERM)

        def container():
            os.killpg(int(next((self.far / "names").iterdir()).read_text()), signal.SIGKILL)

        def when_it_runs(stop):
            until = time.monotonic() + 30
            while not (self.far / "began").exists() and time.monotonic() < until:
                time.sleep(.02)
            stop()

        for stop in (program, container):
            with self.subTest(stop.__name__), mock.object(subprocess, "Popen", side_effect=popen):
                (self.far / "began").unlink(missing_ok=True)
                self.c.put("reach", "far", dict(self.row(), away=0))
                other = threading.Thread(target=when_it_runs, args=(stop,))
                other.start()
                self.lost("worker_lost")
                other.join()

    def test_a_session_that_fails_counts_as_it_does_here(self):
        for n, (does, code) in enumerate((("fail", "agent_failed"), ("crash", "agent_failed"), ("elsewhere", "scope")), 1):
            with self.subTest(does):
                self.ticket(n=n)
                self.does(does)
                with self.assertRaises(Error) as raised:
                    self.run_it(f"one-{n}")
                self.assertEqual(raised.exception.code, code)
                t = self.c.need("ticket", f"one-{n}")
                self.assertEqual((t["state"], work.counted(t), self.row()["away"]), ("suspended", 1, 0))
                self.nothing_left()

    def test_a_machine_that_is_gone_in_the_middle_loses_only_the_last_moments(self):
        """The script comes from the factory, so the other machine needs no newer version for it."""
        import worker_io
        self.ticket()
        self.does("half")
        saved = self.root / "home/saved"

        def stop():
            until = time.monotonic() + 30
            while not list(saved.glob("*[!w]")) and time.monotonic() < until:
                time.sleep(.05)
            self.does("edit")
            for name in (self.far / "names").iterdir():
                os.killpg(int(name.read_text()), signal.SIGKILL)
        other = threading.Thread(target=stop)
        other.start()
        with mock.object(worker_io, "EVERY", 1):
            self.lost("worker_lost")
        other.join()
        t = self.c.need("ticket", "one-1")
        draft = self.c.need("checkpoint", t["checkpoint"])
        self.assertEqual((self.c.read(draft["files"]["site/f1"][0]), t["sent_back"]), (b"half\n", True))
        self.assertEqual(list(saved.iterdir()), [])

    def resting(self, *names):
        """These agents used up their limit here a moment ago."""
        for name in names or ["writer"]:
            p = self.c.need("profile", name)
            self.c.put("agent_limit", name, dict(revision=p["rev"], since=now(), times=0, until=now() + 600))
        self.c.commit()

    def test_a_used_up_limit_here_sends_the_session_out(self):
        """There is room here, but no login with an allowance. The other machine has a login of its own."""
        for n, full in enumerate((False, True), 1):
            with self.subTest(full=full):
                self.full(full)
                self.ticket(n=n)
                self.resting()
                row = self.c.need("agent_limit", "writer")
                seen = self.c.call("explain", dict(ticket=f"one-{n}", preview=True))
                self.assertEqual((seen["reasons"], seen["waits_until"], seen["route"]["profile"]), ([], None, "writer"))
                self.assertEqual((seen["place"], seen["next"], seen["next_reason"]), ("far", "run", "another_machine"))
                with self.assertRaises(Error) as raised:  # Only the factory's own run sends it out.
                    self.c.call("claim", dict(ticket=f"one-{n}"))
                self.assertIn("agent_limit", str(raised.exception))
                done = self.run_it(f"one-{n}")
                self.assertEqual((done["state"], self.c.need("attempt", done["last_attempt"])["place"]), ("completed", "far"))
                self.assertEqual(self.c.get("agent_limit", "writer"), row)  # It still holds for the login here.

    def test_a_session_that_meets_the_limit_here_goes_on_elsewhere_by_itself(self):
        self.full(False)
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True))
        self.ticket()

        def launch(c, t, ws, slot):
            (Path(next(iter(ws["paths"].values()))) / "f1").write_text("half\n")
            raise Error("quota")

        with mock.object(agents, "launch", side_effect=launch):
            self.c.call("dispatch", {})
        t = self.c.need("ticket", "one-1")
        self.assertEqual((t["state"], t["cause"], bool(t["checkpoint"])), ("ready", "quota", True))
        self.assertEqual(self.c.call("dispatch", {}), dict(state="worked", ticket="one-1", outcome="completed"))
        t = self.c.need("ticket", "one-1")
        self.assertEqual((self.c.need("attempt", t["last_attempt"])["place"], work.counted(t)), ("far", 1))

    def test_a_limit_waits_as_before_when_nobody_else_has_an_allowance(self):
        self.full(False)
        self.ticket()
        self.ticket("two", n=2)
        self.resting()
        until = self.c.need("agent_limit", "writer")["until"]
        self.assertEqual(self.reasons("two-2"), ["agent_limit"])  # The owner named no machine for this project.
        # The other login is used up as well. That costs one short try, and then that machine has its own pause.
        self.does("quota")
        with self.assertRaises(Error) as raised:
            self.run_it()
        self.assertEqual(raised.exception.code, "worker_lost")
        t, seen = self.c.need("ticket", "one-1"), self.c.call("explain", dict(ticket="one-1"))
        self.assertEqual((t["state"], work.counted(t), self.row()["reason"]), ("ready", 0, "quota"))
        self.assertGreater(self.row()["away"], now() + 20)
        # It goes on as soon as one of the two may be tried again. Here that is the machine, a minute from now.
        self.assertEqual((seen["reasons"], seen["waits_until"]), (["agent_limit"], self.row()["away"]))
        self.assertLess(self.row()["away"], until)
        self.assertEqual((seen["place"], seen["next_reason"]), (None, None))
        self.assertEqual(self.c.call("explain", dict(ticket="two-2"))["waits_until"], until)  # That machine is not for this project.
        for what, change in (("rests longer", dict(away=until + 60)), ("is switched off", dict(away=now() + 30, enabled=False)),
                             ("has no pause but is full", dict(away=now() - 5, slots=0))):
            with self.subTest("the other machine " + what):
                self.c.put("reach", "far", {**self.row(), "enabled": True, **change})
                seen = self.c.call("explain", dict(ticket="one-1"))
                self.assertEqual((seen["reasons"], seen["waits_until"]), (["agent_limit"], until))

    def test_another_agent_with_an_allowance_works_here(self):
        self.full(False)
        p = self.c.need("profile", "writer")
        self.c.put("profile", "second", {k: v for k, v in dict(p, id="second").items() if k != "rev"})
        t = self.ticket(profiles=["writer", "second"])
        place = lambda: work.placement(self.c, self.c.need("project", "one"), t)
        self.resting()
        self.assertEqual(place(), ([], None))
        seen = self.c.call("explain", dict(ticket="one-1"))
        self.assertEqual((seen["place"], seen["next"], seen["next_reason"]), (None, "claim", None))
        self.assertEqual(self.c.call("explain", dict(ticket="one-1", preview=True))["route"]["profile"], "second")
        self.resting("writer", "second")
        self.assertEqual((place()[0], place()[1]["id"]), (["agent_limit"], "far"))

    def test_only_an_agent_that_is_signed_in_over_there_is_chosen(self):
        p = self.c.need("profile", "writer")
        self.c.put("profile", "second", {k: v for k, v in dict(p, id="second", provider="codex").items() if k != "rev"})
        self.ticket(profiles=["second", "writer"])
        self.resting("writer", "second")
        self.assertEqual(self.c.call("explain", dict(ticket="one-1", preview=True))["route"]["profile"], "writer")
        done = self.run_it()
        self.assertEqual((done["state"], self.c.need("attempt", done["last_attempt"])["route"]["profile"]), ("completed", "writer"))

    def test_without_an_agent_of_that_machine_nobody_is_chosen(self):
        """Not even the agent that the ticket names. An empty list would mean that one."""
        self.ticket()
        t = self.c.need("ticket", "one-1")
        self.assertEqual(work.staffed(self.c, t, self.row())["profiles"], ["writer"])
        with self.assertRaises(Error) as raised:
            work.staffed(self.c, t, dict(self.row(), providers=["codex"]))
        self.assertEqual(raised.exception.code, "no_agent")

    def test_the_limit_here_does_not_hold_an_invited_worker_back(self):
        """It works with its own login, so only its own slots count."""
        self.ticket()
        self.resting()
        self.c.put("worker", "invited", dict(self.c.need("worker", "local"), slots=1))
        full = lambda worker: work.placement(self.c, self.c.need("project", "one"), self.c.need("ticket", "one-1"), worker)
        self.full(False)
        self.assertEqual((full("invited"), full("local")[0]), (([], None), ["agent_limit"]))
        # When its own slots are taken it waits. The factory sends only its own sessions to other machines.
        self.c.put("attempt", "theirs", dict(state="active", worker="invited", ticket="busy", started=now()))
        self.assertEqual(full("invited"), (["worker_busy", "capacity"], None))

    def test_a_lost_login_here_says_nothing_about_the_one_over_there(self):
        self.ticket()
        self.ticket(n=2)
        self.c.put("login", "writer", dict(revision=self.c.need("profile", "writer")["rev"], available=False, checked=now()))
        self.assertEqual(self.run_it()["state"], "completed")
        self.full(False)
        with self.assertRaises(Error) as raised:
            self.run_it("one-2")
        self.assertIn("reauthenticate", str(raised.exception))

    def rested(self):
        """The agent here met its limit, and its rest is just over. Nobody has tried it since."""
        self.c.put("attempt", "other", dict(self.c.need("attempt", "other"), route=dict(profile="another")))
        p = self.c.need("profile", "writer")
        row = self.c.put("agent_limit", "writer", dict(revision=p["rev"], since=now() - 700, times=0, until=now() - 1))
        self.c.commit()
        return p, row

    def test_a_session_elsewhere_does_not_end_the_rest_of_the_agent_here(self):
        """That machine has a login of its own, so its success says nothing about the limit here."""
        _, row = self.rested()
        self.ticket()
        self.assertEqual(self.run_it()["state"], "completed")
        self.assertEqual(self.c.need("attempt", self.c.need("ticket", "one-1")["last_attempt"])["place"], "far")
        self.assertEqual(self.c.get("agent_limit", "writer"), row)

    def test_a_session_elsewhere_is_no_try_of_the_agent_here(self):
        p, _ = self.rested()
        trying = dict(state="active", worker="local", ticket="one-1", started=now(), route=dict(profile="writer"))
        self.assertIsNone(agent_limit.until(self.c, p, [dict(trying, place="far")]))
        self.assertEqual(agent_limit.until(self.c, p, [trying]), trying["started"] + agent_limit.TRY)

    def test_the_factory_sends_it_by_itself(self):
        self.c.put("system", "instance", dict(self.c.need("system", "instance"), autonomous=True))
        self.ticket()
        self.ticket("two")
        self.assertEqual(self.c.call("dispatch", {}), dict(state="worked", ticket="one-1", outcome="completed"))
        self.assertEqual(self.c.need("ticket", "one-1")["state"], "completed")
        self.assertEqual(self.c.need("ticket", "two-1")["state"], "submitted")

    def test_adding_a_machine_asks_it_first(self):
        self.assertEqual((self.place["providers"], self.place["slots"], self.place["enabled"]), (["claude"], 2, True))
        self.assertEqual(self.c.call("worker.reach", dict(id="far", slots=1))["slots"], 1)
        for a, code in ((dict(id="far", slots=3), "capacity"), (dict(id="far", host="-oProxyCommand=x"), "invalid_host"),
                        (dict(id="local", host="far"), "RESERVED_ID"), (dict(id="far", provider="x"), "protected"),
                        (dict(id="far", slots=1, expected=1), None)):
            with self.subTest(a), self.assertRaises(Error) as raised:
                self.c.call("worker.reach", a)
            if code:
                self.assertEqual(raised.exception.code, code)
        (self.far / "missing").touch()
        with self.assertRaises(Error) as raised:
            self.c.call("worker.reach", dict(id="far"))
        self.assertEqual(raised.exception.code, "no_agent")
        silent = ["sh", "-c", "echo 'Host key verification failed.' >&2; exit 255"]
        with mock.object(reach, "_command", return_value=silent), self.assertRaises(Error) as raised:
            self.c.call("worker.reach", dict(id="far"))
        self.assertEqual((raised.exception.code, str(raised.exception)), ("worker_unreachable", "far: Host key verification failed."))


class Host(Machine):
    """What the other machine accepts, whoever asks."""

    def ask(self, head, data=b"", hold=True, **more):
        p = subprocess.Popen(self.command(), env=self.environment(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, **more)
        for stream in (p.stdin, p.stdout, p.stderr):
            self.addCleanup(stream.close)
        p.stdin.write((head if isinstance(head, bytes) else json.dumps(head).encode() + b"\n") + data)
        p.stdin.flush()
        if not hold:
            p.stdin.close()
            p.stdin = None
        return p

    def answer(self, *a, **k):
        p = self.ask(*a, **k)
        out, err = p.stdout.read(), p.stderr.read()
        return p.wait(timeout=30), out, err.decode()

    def job(self, title="Change f1", entries=(), **changes):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            for entry, data in entries or ((tarfile.TarInfo("site/f1"), b"one\n"),):
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
        seed, task = buffer.getvalue(), json.dumps(dict(work=dict(title=title))).encode()
        from worker_io import WRAPPER
        head = dict(dict(version=1, op="run", provider="claude", command=["-c", WRAPPER, "x", "claude"], seconds=30,
                         storage=64 << 20, source=len(seed), task=len(task)), **changes)
        return head, seed + task

    def test_a_job_runs_and_a_renewed_login_is_kept(self):
        self.does("renew")
        code, out, err = self.answer(*self.job())
        self.assertEqual(code, 0, err)
        with tarfile.open(fileobj=io.BytesIO(out)) as archive:
            self.assertEqual(archive.extractfile("work/site/f1").read(), b"two\n")
        self.assertEqual(self.login.read_text(), "login 2")
        self.nothing_left()

    def test_invalid_jobs_start_nothing(self):
        link = tarfile.TarInfo("site/f1")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
        bad = [(b"no\n",), (b"[]\n",), (dict(version=2),), (dict(version=1, op="shell"),), self.job(command=[]), self.job(command="sh"),
               self.job(seconds=0), self.job(storage=True), self.job(source=1 << 40), self.job(entries=[(link, b"")]),
               self.job(entries=[(tarfile.TarInfo("../f1"), b"x")]), self.job(entries=[(tarfile.TarInfo("/f1"), b"x")])]
        for a in bad:
            with self.subTest(str(a)[:80]):
                self.assertEqual(self.answer(*a)[0], 2)
        head, data = self.job()
        self.assertEqual(self.answer(head, data[:-1], hold=False)[0], 2)
        self.assertEqual(self.answer(*self.job(provider="codex"))[0], 75)
        self.assertFalse((self.far / "began").exists())
        self.assertFalse((self.far / "f1").exists())

    def test_a_job_writes_nothing_outside_its_own_folder(self):
        """Whoever has the factory's key may start sessions and nothing else, so no name may lead to another place."""
        planted = self.far / "planted"
        up = "../" * 12
        for name in (f"/{planted}", str(planted), f"//{planted}", f"a/{up}{str(planted)[1:]}", "a/../../planted", "..", "//"):
            with self.subTest(name):
                self.assertEqual(self.answer(*self.job(entries=[(tarfile.TarInfo(name), b"x")]))[0], 2)
                folder = tarfile.TarInfo(name)
                folder.type = tarfile.DIRTYPE
                self.assertEqual(self.answer(*self.job(entries=[(folder, b"")]))[0], 2)
                self.assertFalse(planted.exists())
        self.assertFalse((self.far / "began").exists())

    def test_a_link_that_was_there_before_leads_nowhere(self):
        spec = importlib.util.spec_from_file_location("worker_host_alone", ROOT / "scripts/worker_host.py")
        host = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(host)
        outside, target = self.far / "outside", self.far / "target"
        outside.mkdir()
        target.mkdir()
        (target / "folder").symlink_to(outside)
        (target / "file").symlink_to(outside / "planted")
        for name, kind in (("folder/planted", tarfile.REGTYPE), ("folder/deep/planted", tarfile.REGTYPE), ("file", tarfile.REGTYPE),
                           ("folder", tarfile.DIRTYPE), ("folder/planted", tarfile.DIRTYPE),
                           # These two lead into the folder and are refused for what they look like.
                           (f"/{target}/inside", tarfile.REGTYPE), ("new/../inside", tarfile.REGTYPE)):
            with self.subTest(name, kind=kind):
                entry, data = tarfile.TarInfo(name), io.BytesIO()
                entry.type = kind
                with tarfile.open(fileobj=data, mode="w") as archive:
                    archive.addfile(entry, io.BytesIO(b""))
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as end:
                    host.unpack(data.getvalue(), target)
                self.assertEqual(end.exception.code, 2)
                self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual({f.name for f in target.iterdir()}, {"folder", "file"})

    def test_a_machine_that_cannot_store_the_job_is_no_failed_session(self):
        full = lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))  # As if the disk were full.
        code, _, err = self.answer(*self.job(entries=[(tarfile.TarInfo("site/f1"), b"x" * 9000)]), preexec_fn=full)
        self.assertEqual(code, 75, err)
        self.assertNotIn(str(self.far), err)
        self.nothing_left()

    def test_a_damaged_job_is_no_failed_session(self):
        one, same, below = (tarfile.TarInfo(name) for name in ("f1", "f1", "f1/f2"))
        head, data = self.job()
        for what, job in (("no archive", (dict(head, source=600, task=4), b"x" * 604)),
                          ("the same file twice", self.job(entries=[(one, b"1"), (same, b"2")])),
                          ("a file below a file", self.job(entries=[(one, b"1"), (below, b"2")]))):
            with self.subTest(what):
                self.assertEqual(self.answer(*job)[0], 2)
        self.assertFalse((self.far / "began").exists())

    def test_it_takes_no_more_than_its_slots(self):
        self.settings(slots=1)
        self.does("slow")
        first = self.ask(*self.job())
        until = time.monotonic() + 20
        while not (self.far / "began").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(.02)
        code, _, err = self.answer(*self.job())
        self.assertEqual((code, err.strip()), (75, "busy"))
        first.send_signal(signal.SIGHUP)
        first.communicate(timeout=30)
        self.nothing_left()
        self.does("edit")
        self.assertEqual(self.answer(*self.job())[0], 0)

    def test_a_lost_connection_is_never_a_failed_session(self):
        """Usually nobody hears this answer. When only one direction broke, the factory does."""
        self.does("slow")
        for end in (lambda p: p.stdin.close(), lambda p: p.send_signal(signal.SIGHUP), lambda p: p.send_signal(signal.SIGTERM)):
            (self.far / "began").unlink(missing_ok=True)
            p = self.ask(*self.job())
            until = time.monotonic() + 20
            while not (self.far / "began").exists():
                self.assertLess(time.monotonic(), until)
                time.sleep(.02)
            end(p)
            self.assertEqual((p.wait(timeout=30), p.stdout.read()), (75, b""))
            self.nothing_left()

    def test_two_factories_on_one_account_leave_each_other_alone(self):
        self.does("slow")
        first = self.ask(*self.job())
        until = time.monotonic() + 20
        while not (self.far / "began").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(.02)
        self.does("edit")
        self.settings(directory=str(self.far / "others"))
        self.assertEqual(self.answer(*self.job())[0], 0)
        self.assertIsNone(first.poll())
        self.assertEqual(len(list((self.far / "names").iterdir())), 1)
        first.send_signal(signal.SIGTERM)
        first.communicate(timeout=30)
        self.nothing_left()

    def test_what_a_killed_process_left_goes_before_the_next_job(self):
        self.settings(slots=1)
        self.does("slow")
        first = self.ask(*self.job())
        until = time.monotonic() + 20
        while not (self.far / "began").exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(.02)
        first.kill()
        first.wait(timeout=30)
        self.assertTrue(any((self.far / "names").iterdir()))
        self.does("edit")
        self.assertEqual(self.answer(*self.job())[0], 0)
        self.nothing_left()

    def test_its_own_time_limit_counts(self):
        self.settings(seconds=1)
        self.does("slow")
        at = time.monotonic()
        code, _, err = self.answer(*self.job(seconds=50))
        self.assertEqual((code, err.strip()[-7:]), (1, "timeout"))
        self.assertLess(time.monotonic() - at, 20)
        self.nothing_left()

    def test_settings_of_others_or_with_an_open_network_are_refused(self):
        (self.far / "sessions.json").chmod(0o644)
        self.assertEqual(self.answer(dict(version=1, op="hello"))[0], 75)
        for network in ("host", "bridge", "a b"):
            self.settings(providers=dict(claude=dict(image=IMAGE, network=network, volume="agent-login", login=["a"])))
            self.assertEqual(self.answer(dict(version=1, op="hello"))[0], 75, network)
        self.settings(providers=dict(claude=dict(image=IMAGE, network="agents", volume="agent-login", login=["../a"])))
        self.assertEqual(self.answer(dict(version=1, op="hello"))[0], 75)


if __name__ == "__main__":
    unittest.main()
