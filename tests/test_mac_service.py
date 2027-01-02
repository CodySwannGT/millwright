"""A factory's service on a Mac runs without the limits of macOS, and an existing one gets that without losing work."""
import contextlib
import fcntl
import json
import os
import plistlib
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from helper import ROOT

sys.path[:0] = [str(ROOT / "engine"), str(ROOT / "scripts")]
import ops
import provision
import renew_service
from core import Context, Error

# Keeps one file for each loaded service. What a service was loaded with decides how macOS runs it.
LAUNCHCTL = """#!/bin/sh
echo "$*" >>"$FAKE/calls"
name=$(basename "${3:-$2}" .plist)
case $1 in
print)
  if [ -e "$FAKE/ending/$name" ]; then mv "$FAKE/ending/$name" "$FAKE/ended"; echo "	spawn type = daemon (3)"; exit 0; fi
  test -e "$FAKE/loaded/$name" || exit 113
  kind=daemon; if [ ! -e "$FAKE/limits" ] && grep -q Interactive "$FAKE/loaded/$name"; then kind=interactive; fi
  echo "	spawn type = $kind (9)" ;;
bootout)
  if [ -e "$FAKE/hangs" ]; then exec sleep 30; fi
  test -e "$FAKE/stuck" || { test -e "$FAKE/loaded/$name" || exit 3; mv "$FAKE/loaded/$name" "$FAKE/ending/$name"; } ;;
bootstrap)
  if [ -e "$FAKE/ending/$name" ]; then mv "$FAKE/ending/$name" "$FAKE/ended"; echo "still ending" >&2; exit 5; fi
  if [ -e "$FAKE/loaded/$name" ]; then echo "already there" >&2; exit 5; fi
  if [ -e "$FAKE/refuses" ] && grep -q Interactive "$3"; then echo "Bootstrap failed: 5" >&2; exit 5; fi
  cp "$3" "$FAKE/loaded/$name" ;;
esac
"""
SYSTEMCTL = """#!/bin/sh
case $2 in
enable) touch "$FAKE/loaded/$4" ;;
is-active) test -e "$FAKE/loaded/$3" ;;
esac
"""
# What the controller answers to `health --controller`. Its last cycle is always a new one, unless a file says another.
MILLWRIGHT = """#!/bin/sh
test "$*" = "health --controller" && test "$MW_HOME" = "$FAKE/state" || exit 9
test ! -e "$FAKE/fails" || exit 1
if [ -e "$FAKE/alerts" ] && grep -q Interactive "$FAKE"/loaded/*; then alerts=$(cat "$FAKE/alerts"); fi
echo "{\\"result\\": {\\"alerts\\": [${alerts:-}], \\"last_scheduler_cycle\\": {\\"time\\": $(cat "$FAKE/cycle" 2>/dev/null || echo 99999999999)}}}"
"""


class Cut(BaseException):
    """The renewal is ended from outside at this point."""


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp"))).resolve()  # Short, for the socket.
        self.prefix, self.home = self.root / "site", self.root / "state"
        scripts = self.prefix / "versions/one/scripts"
        for path in (self.root / "bin", self.root / "loaded", self.root / "ending", scripts, self.prefix / "versions/one/bin"):
            path.mkdir(parents=True)
        (self.prefix / "current").symlink_to("versions/one")
        (scripts / "renew_service.py").write_bytes(Path(renew_service.__file__).read_bytes())
        for path, text in ((self.root / "bin/launchctl", LAUNCHCTL), (self.root / "bin/systemctl", SYSTEMCTL),
                           (self.prefix / "versions/one/bin/millwright", MILLWRIGHT)):
            path.write_text(text)
            path.chmod(0o755)
        self.path = f"{self.root / 'bin'}:/usr/bin:/bin"
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), PATH=self.path, FAKE=str(self.root)))
        self.enterContext(patch.object(provision.platform, "system", lambda: "Darwin"))
        self.enterContext(patch.object(provision.time, "sleep", lambda _: None))
        self.agents = self.root / "Library/LaunchAgents"
        self.folder = self.prefix / "service-renewal"

    def register(self, **cfg):
        return provision.register(self.prefix, self.home, cfg)

    def calls(self, *words):
        path = self.root / "calls"
        rows = [x.split() for x in (path.read_text().splitlines() if path.exists() else [])]
        return [(x[0], "renewal" if ".renew" in x[-1] else "service") for x in rows if x[0] in words]

    def unit(self, label):
        return self.agents / (label + ".plist")

    def loaded(self, label):
        return self.root / "loaded" / label

    def existing(self, **changes):
        """A factory that was set up before: its service runs, without the key."""
        (label,), _ = self.register()
        unit = plistlib.loads(self.unit(label).read_bytes())
        del unit["ProcessType"]
        unit.update(changes)
        for path in (self.unit(label), self.loaded(label)):
            path.write_bytes(plistlib.dumps(unit))
        (self.root / "calls").unlink()
        self.label, self.before = label, self.unit(label).read_bytes()
        return label

    def state(self):
        return json.loads((self.folder / "state.json").read_bytes())


class Provision(Case):
    def test_a_new_service_has_no_limit_and_its_updater_keeps_it(self):
        labels, scheduled = self.register(watch=True, feed="https://example.invalid/feed")
        self.assertEqual((len(labels), scheduled), (2, []))
        main, updates = (plistlib.loads(self.loaded(x).read_bytes()) for x in labels)
        self.assertEqual((main["ProcessType"], "ProcessType" in updates), ("Interactive", False))
        self.assertEqual(main["ProgramArguments"][1:], [str(self.prefix / "supervise.py"), str(self.prefix)])
        # Once more: nothing is different, so nothing is stopped or scheduled.
        self.assertEqual(self.register(watch=True, feed="https://example.invalid/feed"), (labels, []))
        self.assertEqual((self.calls("bootout", "bootstrap"), self.folder.exists()), ([("bootstrap", "service")] * 2, False))

    def test_an_existing_service_is_only_scheduled_for_renewal(self):
        """This may run below the very service, so it must not end it."""
        label = self.existing()
        for _ in range(3):
            self.assertEqual(self.register(), ([label], [label]))
            self.assertEqual((self.unit(label).read_bytes(), self.loaded(label).read_bytes()), (self.before, self.before))
        self.assertEqual(self.calls("bootstrap"), [("bootstrap", "renewal")])
        self.assertNotIn(("bootout", "service"), self.calls("bootout"))
        job = plistlib.loads(self.loaded(label + ".renew").read_bytes())
        self.assertEqual(job["ProgramArguments"], [sys.executable, "-IB", str(self.folder / "renew_service.py"), str(self.folder)])
        # launchd starts it again until it says that it has finished.
        self.assertEqual((job["RunAtLoad"], job["KeepAlive"]), (True, dict(SuccessfulExit=False)))
        self.assertEqual((self.state()["state"], self.state()["label"]), ("waiting", label))

    def test_a_renewal_that_was_lost_is_started_again_where_it_was(self):
        label = self.existing()
        self.register()
        record = self.state()
        self.loaded(label + ".renew").unlink()
        self.assertEqual(self.register(), ([label], [label]))
        self.assertTrue(self.loaded(label + ".renew").exists())
        self.assertEqual(self.state(), record)
        # One for another service says nothing about this one.
        (self.folder / "state.json").write_text(json.dumps(dict(record, label="another", state="renewing")))
        self.assertEqual((self.register(), self.state()["label"], self.state()["state"]), (([label], [label]), label, "waiting"))
        # After one that has ended, the next call is a new try.
        (self.folder / "state.json").write_text(json.dumps(dict(record, state="went_back")))
        self.assertEqual((self.register(), self.state()["state"]), (([label], [label]), "waiting"))

    def test_an_installation_that_cannot_do_it_yet_says_so(self):
        label = self.existing()
        (self.prefix / "versions/one/scripts/renew_service.py").unlink()
        with self.assertRaisesRegex(ValueError, "update this installation first"):
            self.register()
        self.assertEqual((self.unit(label).read_bytes(), self.calls("bootout", "bootstrap"), self.folder.exists()), (self.before, [], False))

    def test_any_other_difference_is_still_refused(self):
        for changes in (dict(ThrottleInterval=5), dict(ProgramArguments=["/bin/sh"]), dict(Nice=5), dict(EnvironmentVariables="x"),
                        dict(EnvironmentVariables=dict(MW_HOME="/another", PATH="/usr/bin"))):
            with self.subTest(changes):
                label = self.existing(**changes)
                with self.assertRaisesRegex(ValueError, "existing unit differs"):
                    self.register()
                self.assertEqual((self.unit(label).read_bytes(), self.calls("bootout", "bootstrap")), (self.before, []))
                self.unit(label).unlink()
                self.loaded(label).unlink()
        label = self.existing()
        for broken in ("not a property list", "<?xml version='1.0'?><plist><dict>", "", "<plist><array/></plist>"):
            with self.subTest(broken):
                self.unit(label).write_text(broken)
                with self.assertRaisesRegex(ValueError, "existing unit differs"):
                    self.register()

    def test_a_linux_unit_stays_as_it_was(self):
        with patch.object(provision.platform, "system", lambda: "Linux"):
            (label,), scheduled = self.register()
            unit = (self.root / ".config/systemd/user" / (label + ".service")).read_text()
            self.assertEqual(self.register(), ([label], []))
        self.assertEqual(scheduled, [])
        self.assertEqual(unit, f"[Unit]\nDescription=Millwright\n[Service]\nEnvironment=PATH={self.path}\nEnvironment=MW_HOME={self.home}\n"
                         f"ExecStart={sys.executable} {self.prefix}/supervise.py {self.prefix}\nRestart=always\nRestartSec=15\n"
                         "[Install]\nWantedBy=default.target\n")

    def test_what_it_starts_can_ask_the_factory_that_was_asked(self):
        """`millwright provision` runs inside a request. The program it starts asks the same factory."""
        script = self.root / "program/scripts/provision.py"
        script.parent.mkdir(parents=True)
        script.write_text(f"""import json, sqlite3, sys
db = sqlite3.connect({str(self.home / "state.db")!r}, timeout=1, isolation_level=None)
db.execute("BEGIN IMMEDIATE")
if sys.argv[2] == "bad": raise SystemExit("resolve this first")
print(json.dumps(dict(config=sys.argv[2])))""")
        c = Context(self.home, "initial", True)
        self.addCleanup(c.close)
        c.root = self.root / "program"
        self.assertEqual(ops.handle(c, "provision", dict(config="good")), dict(config="good"))
        self.assertTrue(c.db.in_transaction)  # The request goes on as before.
        with self.assertRaises(Error) as caught:
            ops.handle(c, "provision", dict(config="bad"))
        self.assertEqual((caught.exception.code, "resolve this first" in str(caught.exception)), ("provision_failed", True))

    def test_the_report_says_what_is_scheduled(self):
        def run(*args, **_):
            return json.dumps(dict(result=dict(uuid="u", ready=True, native_logins={}, instance=dict(rev=1, autonomous=True))))

        config = dict(prefix=str(self.prefix), home=str(self.home), hostname=provision.platform.node(), installer="", public="",
                      feed="f", service=True, autonomous=True)
        with patch.object(provision, "run", run), patch.object(provision.os, "getuid", lambda: 501):
            for scheduled in (["org.millwright.x"], []):
                with patch.object(provision, "register", lambda *_: (["org.millwright.x"], scheduled)):
                    report = provision.local(config)
                self.assertEqual((report["services"], report.get("scheduled", [])), (["org.millwright.x"], scheduled))
                self.assertEqual("health says" in report["next"], bool(scheduled))


class Renew(Case):
    def setUp(self):
        super().setUp()
        self.context = Context(self.home, "initial", True)
        self.context.commit()
        self.context.unlock()
        self.fence = self.context._writer_lock.name
        self.context._writer_lock.close()
        self.addCleanup(self.context.db.close)
        listener = self.enterContext(socket.socket(socket.AF_UNIX))
        listener.bind(str(self.home / "mw.sock"))
        listener.listen(64)
        threading.Thread(target=self.answer, args=(listener,), daemon=True).start()
        for name, value in dict(TRY=.2, SETTLE=.3, UNLOAD=.3).items():
            self.enterContext(patch.object(renew_service, name, value))
        self.existing(EnvironmentVariables=dict(MW_HOME=str(self.home), PATH="/its/own:/usr/bin"), ProgramArguments=[
            "/its/own/python3", str(self.prefix / "supervise.py"), str(self.prefix)])
        self.register()
        (self.root / "calls").unlink()
        self.waits = []
        self.addCleanup(signal.alarm, 0)
        real = renew_service.Renewal.step

        def step(renewal):
            renewal.steps = getattr(renewal, "steps", 0) + 1
            self.assertLess(renewal.steps, 50, "it does not come to an end")
            return real(renewal)

        self.enterContext(patch.object(renew_service.Renewal, "step", step))

    @staticmethod
    def answer(listener):
        with contextlib.suppress(OSError):
            while True:
                listener.accept()[0].close()

    def records(self, kind, *rows):
        """What the factory has in its database."""
        db = self.context.db
        db.execute("delete from records where kind=?", (kind,))
        db.executemany("insert into records values(?,?,?)", [(kind, x["id"], json.dumps(x)) for x in rows])

    def pause(self, paused, reason=None):
        self.records("system", dict(id="instance", rev=5, paused=paused, **(dict(pause_reason=reason) if reason else {})))

    def renew(self, *ends):
        """Run it. Each time it waits, the next of `ends` changes what it waited for."""
        ends = list(ends)

        def sleep(seconds):
            if seconds == renew_service.LOOK:
                self.waits.append((self.state()["state"], self.state().get("reason")))
                self.assertEqual(self.calls("bootout", "bootstrap"), [])  # Nothing has been touched.
                ends.pop(0)()

        with patch.object(renew_service.time, "sleep", sleep):
            renewal = renew_service.Renewal(self.folder)
            renewal.run()
        self.assertEqual(ends, [])
        return self.state()

    def serves(self, which):
        """The service runs with this definition, and the file says the same. Nobody holds the lock."""
        data = self.unit(self.label).read_bytes()
        self.assertEqual(self.loaded(self.label).read_bytes(), data)
        self.assertEqual(data == self.before, which == "before")
        unit = plistlib.loads(data)
        self.assertEqual(unit.pop("ProcessType", None), None if which == "before" else "Interactive")
        self.assertEqual(unit, plistlib.loads(self.before))  # Its Python and PATH stay as well.
        self.assertEqual(sorted(x.name for x in self.agents.iterdir()), [self.label + ".plist", self.label + ".renew.plist"])
        with open(self.fence, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL)[0], 0)  # Its limit ends with the lock.

    def test_it_is_renewed_and_says_how_it_runs_now(self):
        found = self.renew()
        self.assertEqual((found["state"], found["spawn"], "reason" in found, self.waits), ("renewed", "interactive", False, []))
        self.assertEqual(self.calls("bootout", "bootstrap"), [("bootout", "service"), ("bootstrap", "service")])
        self.serves("after")

    def test_it_waits_for_everything_that_would_be_cut_off(self):
        later = round(time.time()) + 600
        self.records("attempt", dict(id="a", state="done"), dict(id="b", state="active"))
        self.records("suite", dict(id="s", state="running", expires=later))
        self.pause(True, "unknown")  # As the supervisor pauses for an update. Only it knows that it has to resume.
        lock = open(self.fence, "rb")
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_SH)
        (self.root / "fails").touch()
        self.loaded(self.label).rename(self.root / "aside")
        found = self.renew(
            lambda: (self.root / "aside").rename(self.loaded(self.label)), (self.root / "fails").unlink, lock.close,
            lambda: self.pause(True, "storage"), lambda: self.pause(False), lambda: self.records("attempt", dict(id="b", state="done")),
            lambda: self.records("suite", dict(id="s", state="running", expires=later - 1200), dict(id="t", state="passed", expires=later)))
        self.assertEqual(self.waits, [("waiting", x) for x in (
            "the service is not loaded", "the factory does not answer as usual", "a request of the factory runs", "the factory is paused",
            "the factory is paused", "a ticket is being worked on", "checks run")])
        self.assertEqual(found["state"], "renewed")
        self.serves("after")

    def test_it_waits_while_nothing_listens(self):
        (self.home / "mw.sock").rename(self.root / "aside")
        self.assertEqual(self.renew(lambda: (self.root / "aside").rename(self.home / "mw.sock"))["state"], "renewed")
        self.assertEqual(self.waits, [("waiting", "the factory does not answer as usual")])

    def test_nothing_it_starts_can_keep_it_forever(self):
        with patch.object(renew_service.subprocess, "run", wraps=subprocess.run) as started:
            self.assertEqual(self.renew()["state"], "renewed")
        self.assertEqual({bool(x.kwargs.get("timeout")) for x in started.call_args_list}, {True})

    def test_a_pause_for_maintenance_lets_it_happen_and_stays(self):
        self.pause(True, "maintenance")
        self.assertEqual(self.renew()["state"], "renewed")
        self.assertEqual(self.context.need("system", "instance")["paused"], True)

    def test_nothing_can_start_while_the_service_ends(self):
        real, seen = renew_service.launchctl, []

        def launchctl(*args):
            with open(self.fence, "rb") as lock:  # As every request of the factory does first.
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    free = True
                except BlockingIOError:
                    free = False
            if args[0] != "print":
                seen.append((args[0], free))
            return real(*args)

        with patch.object(renew_service, "launchctl", launchctl):
            self.assertEqual(self.renew()["state"], "renewed")
        self.assertEqual(seen, [("bootout", False), ("bootstrap", True)])

    def test_it_goes_back_when_the_new_definition_does_not_work(self):
        for name, text, reason in (("refuses", "", "could not start the service: Bootstrap failed: 5"), ("limits", "", "macOS limits the service"),
                                   ("alerts", '["controller_disconnected"]', "did not answer as usual"),
                                   ("alerts", '["stale_scheduler_proof"]', "did not answer as usual"), ("stuck", "", "does not end")):
            with self.subTest(name + text):
                (self.root / name).write_text(text)
                found = self.renew()
                (self.root / name).unlink()
                self.assertEqual((found["state"], found["spawn"]), ("went_back", "daemon"))
                self.assertRegex(found["reason"], reason)
                self.serves("before")
                self.register()  # A new try.
                (self.root / "calls").unlink()
        self.assertEqual(self.renew()["state"], "renewed")

    def test_a_cycle_from_before_proves_nothing(self):
        (self.root / "cycle").write_text(str(round(time.time()) - 60))
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            if seconds == renew_service.LOOK:  # It went back and now waits until the old one is well.
                self.assertEqual(self.state()["state"], "returning")
                (self.root / "cycle").unlink()

        with patch.object(renew_service.time, "sleep", sleep):
            renew_service.Renewal(self.folder).run()
        self.assertIn(renew_service.LOOK, slept)
        self.assertEqual(self.state()["state"], "went_back")
        self.serves("before")

    def test_it_stays_with_the_new_one_when_that_only_took_longer(self):
        cycle, real = self.root / "cycle", renew_service.write
        cycle.write_text(str(round(time.time()) - 60))

        def write(path, data):
            real(path, data)
            if b'"returning"' in data:
                cycle.unlink()

        with patch.object(renew_service, "write", write):
            found = self.renew()
        self.assertEqual((found["state"], found["spawn"], "reason" in found), ("renewed", "interactive", False))
        self.serves("after")

    def test_why_it_goes_back_is_kept_when_it_has_to_wait_for_that(self):
        (self.root / "alerts").write_text('["controller_disconnected"]')
        lock, waits = open(self.fence, "rb"), []
        self.addCleanup(lock.close)

        def sleep(seconds):
            if not waits and self.loaded(self.label).exists() and self.state().get("loaded"):
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)  # A request comes as soon as the service runs again.
            if seconds == renew_service.LOOK:
                waits.append((self.state()["state"], self.state()["reason"]))
                lock.close()

        with patch.object(renew_service.time, "sleep", sleep):
            renew_service.Renewal(self.folder).run()
        why = "the factory did not answer as usual afterwards"
        self.assertEqual((waits, self.state()["state"], self.state()["reason"]), ([("returning", why)], "went_back", why))
        self.serves("before")

    def test_what_somebody_else_changed_is_left_alone(self):
        for change in (lambda: self.unit(self.label).write_text("other"), self.unit(self.label).unlink):
            change()
            found = self.renew()
            self.assertEqual((found["state"], self.calls("bootout", "bootstrap")), ("stopped", []))
            self.assertRegex(found["reason"], "somebody else changed or removed")
            (self.folder / "state.json").write_text(json.dumps(dict(found, state="waiting")))
        self.unit(self.label).write_bytes(self.before)
        (self.folder / "after.plist").write_text("other")  # Nothing is loaded that was not written by provision.
        found = self.renew()
        self.assertEqual((found["state"], found["reason"]), ("went_back", "the kept definition has changed"))
        self.serves("before")

    def cut_everywhere(self, state):
        """End it before and after everything that changes something. Start it again each time, as launchd does."""
        places, kept = 0, self.state()
        while True:
            count = [0]

            def cutting(real):
                def call(*args, **kw):
                    if args[0] == "print":
                        return real(*args, **kw)
                    for act in (lambda: None, lambda: real(*args, **kw)):
                        result = act()
                        count[0] += 1
                        if count[0] == places + 1:
                            raise Cut
                    return result
                return call

            (self.folder / "state.json").write_text(json.dumps(kept))
            with patch.object(renew_service, "launchctl", cutting(renew_service.launchctl)), \
                    patch.object(renew_service, "write", cutting(renew_service.write)), contextlib.suppress(Cut):
                self.renew()
                break
            with self.subTest(place=places):
                with patch.object(renew_service.time, "sleep", lambda _: None):
                    renew_service.Renewal(self.folder).run()
                self.assertEqual(self.state()["state"], state)
                self.serves("after" if state == "renewed" else "before")
            places += 1
            for path in (self.unit(self.label), self.loaded(self.label)):
                path.write_bytes(self.before)
            (self.root / "calls").unlink(missing_ok=True)
        return places

    def test_cut_off_anywhere_it_finishes_when_it_starts_again(self):
        self.assertGreater(self.cut_everywhere("renewed"), 8)

    def test_cut_off_anywhere_while_it_goes_back_it_finishes_as_well(self):
        (self.root / "alerts").write_text('["missing_scheduler_proof"]')
        self.assertGreater(self.cut_everywhere("went_back"), 16)

    def program(self, **more):
        """The helper as launchd runs it. It gets these limits."""
        text = (self.folder / "renew_service.py").read_text()
        for name, value in more.items():
            self.assertEqual(text.count(f"\n{name} = "), 1)
            text = text.replace(f"\n{name} = ", f"\n{name} = {value}  # ")
        (self.folder / "short.py").write_text(text)
        job = subprocess.Popen([sys.executable, "-IB", self.folder / "short.py", self.folder], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(job.kill)
        return job

    def test_a_helper_that_hangs_cannot_keep_the_factory_from_working(self):
        (self.root / "hangs").touch()
        for times in (0, 1, 2):
            self.assertEqual(self.program(HOLD=1).wait(60), -signal.SIGALRM)
            self.assertEqual((self.state()["state"], self.state().get("cut_off", 0)), ("renewing", times))
            self.serves("before")  # The service runs on, and the lock is free.
        # Often enough. It leaves the service as it is and says why.
        self.assertEqual(self.program(HOLD=1).wait(60), 0)
        found = self.state()
        self.assertEqual((found["state"], found["reason"], found["cut_off"], found["spawn"]), ("stopped", "cut off 3 times", 3, "daemon"))
        self.assertEqual((self.unit(self.label).read_bytes(), self.loaded(self.label).read_bytes()), (self.before, self.before))

    def test_a_request_that_comes_meanwhile_has_done_nothing_when_it_is_ended(self):
        """It waits for the lock before it does anything. The same request may be sent again, and then it counts once."""
        request = dict(op="pause", args=dict(reason="review"), request="0123456789abcdef", schema=1)
        controller = [sys.executable, "-IB", ROOT / "engine/controller.py"]
        env = dict(os.environ, MW_HOME=str(self.home))
        told = lambda: self.context.db.execute("select count(*) from requests where id like '%0123456789abcdef'").fetchone()[0]
        with open(self.fence, "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            waiting = subprocess.Popen(controller, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            waiting.stdin.write(json.dumps(request).encode())
            waiting.stdin.close()
            until = time.monotonic() + 60
            while time.monotonic() < until and waiting.poll() is None:  # It has begun when it holds the database.
                try:
                    self.context.db.execute("PRAGMA busy_timeout=0")
                    self.context.db.execute("BEGIN IMMEDIATE")
                    self.context.db.execute("ROLLBACK")
                    time.sleep(.02)
                except sqlite3.OperationalError:
                    break
            time.sleep(.3)
            self.assertIsNone(waiting.poll())
            waiting.kill()  # As launchd ends what is below the service.
            self.assertEqual((waiting.stdout.read(), waiting.wait()), (b"", -signal.SIGKILL))
            waiting.stdout.close()
            self.assertEqual((told(), self.context.need("system", "instance")["paused"]), (0, False))
        for _ in range(2):
            done = json.loads(subprocess.run(controller, env=env, input=json.dumps(request).encode(), capture_output=True, timeout=60).stdout)
            self.assertEqual((done["ok"], done["result"]["paused"], done["result"]["rev"]), (True, True, 2))
        self.assertEqual(told(), 1)

    def test_a_definition_is_never_half_written(self):
        path = self.root / "file"
        path.write_text("old")
        with patch.object(renew_service.os, "fsync", side_effect=Cut), self.assertRaises(Cut):
            renew_service.write(path, b"new")
        self.assertEqual((path.read_text(), [x.name for x in self.root.iterdir() if "file" in x.name]), ("old", ["file"]))
        with path.open() as reader:
            renew_service.write(path, b"new")
            self.assertEqual(reader.read(), "old")  # Who reads it at this moment gets one of the two, never a part.
        self.assertEqual((path.read_text(), path.stat().st_mode & 0o777), ("new", 0o600))

    def test_it_removes_itself_at_the_end(self):
        job = self.label + ".renew"
        done = subprocess.run([sys.executable, "-IB", self.folder / "renew_service.py", self.folder], capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stderr, self.state()["state"]), (0, "", "renewed"))
        self.assertEqual((self.unit(job).exists(), self.loaded(job).exists()), (False, False))
        self.assertEqual(self.calls("bootout", "bootstrap")[-1], ("bootout", "renewal"))
        # Started once more, it changes nothing.
        before = self.calls("bootout", "bootstrap")
        subprocess.run([sys.executable, "-IB", self.folder / "renew_service.py", self.folder], capture_output=True, timeout=60)
        self.assertEqual(self.calls("bootout", "bootstrap")[len(before):], [("bootout", "renewal")])


def load_tests(*_):
    return unittest.TestSuite(case(name) for case in (Provision, Renew) for name in vars(case) if name.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
