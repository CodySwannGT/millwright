import argparse
import fnmatch
import hashlib
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import factory_control as control
import factory_updates as operator
import supervise
import update_host as host
from factory_common import Invalid, encode, save, sha
from helper import BIN, Factory

OLD = "a" * 64
NEW, NEXT, LATER = (hashlib.sha256(name.encode()).hexdigest() for name in ("new", "next", "later"))
# Behaves like the installer as far as the updater can see, and records what it was given.
INSTALLER = '''import json, os, sys, time
from pathlib import Path
prefix, feed = Path(sys.argv[sys.argv.index("--prefix") + 1]), Path(sys.argv[sys.argv.index("--feed") + 1])
m = json.loads((feed / "stable.json").read_bytes())
assert (feed / "stable.sig").is_file() and (feed / (m["sha256"] + ".tar.gz")).stat().st_size
with (prefix / "calls").open("a") as f: f.write(m["sha256"] + " ")
state = json.loads((prefix / "install.json").read_bytes())
state["sequence"] = m["sequence"]  # Saved before the checks, so a refused release still raises it.
(prefix / "install.json").write_text(json.dumps(state))
if os.environ.get("INSTALL") == "refuse": sys.exit("commissioning failed")
state.update(previous=state["active"], active=m["sha256"], healthy=m["sha256"], pinned=False, sequence=m["sequence"])
state["versions"][m["sha256"]] = m
(prefix / "install.json").write_text(json.dumps(state))
'''


class UpdateFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name).resolve()
        self.prefix, self.log = self.path / "platform", self.path / "systemctl"
        for name in ("platform/versions/" + OLD + "/scripts", "home", "account/.config/systemd/user", "bin"):
            (self.path / name).mkdir(parents=True)
        (self.path / "bin/systemctl").write_text(f'#!/bin/sh\necho "$*" >> {self.log}\nexit 0\n')
        (self.path / "bin/systemctl").chmod(0o700)
        (self.path / "bin/openssl").symlink_to(shutil.which("openssl"))
        # Give the simulated Linux service a local interpreter path. Homebrew's
        # versioned Python directory can contain @ even when invoked as python3.
        python = self.path / "bin/python3"
        python.symlink_to(sys.executable)
        # A child interpreter on macOS otherwise resolves the symlink back to
        # the Homebrew path when it writes its own service definition.
        (self.path / "pyvenv.cfg").write_text(f"home = {Path(sys.executable).parent}\n")
        env = dict(HOME=str(self.path / "account"), MW_HOME=str(self.path / "home"),
                   PATH=f"{self.path}/bin:/usr/bin:/bin")
        for change in (patch.dict(os.environ, env), patch.object(host.platform, "system", return_value="Linux"),
                       patch.object(host.platform, "machine", return_value="x86_64"),
                       patch.object(sys, "executable", str(python)),
                       patch.object(host, "PROC", self.path / "proc"),
                       patch.object(host, "SOURCE", self.prefix / "versions" / OLD / "scripts/update_host.py")):
            change.start()
            self.addCleanup(change.stop)
        self.fetch = host.fetch
        host.SOURCE.write_bytes((ROOT / "scripts/update_host.py").read_bytes())
        (self.prefix / "recovery.py").write_text(INSTALLER)
        (self.prefix / "supervise.py").touch()
        host.controller_unit().write_text("[Service]\nEnvironment=PATH=/usr/bin:/bin\n"
                                          f"ExecStart=/usr/bin/python3 {self.prefix}/supervise.py {self.prefix}\n")
        self.key = self.path / "key.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", self.key], check=True,
                       capture_output=True)
        self.public = subprocess.check_output(["openssl", "pkey", "-in", self.key, "-pubout"])
        self.signer = hashlib.sha256(self.public).hexdigest()
        self.install(active=OLD, healthy=OLD, sequence=1, keys={self.signer: self.public.decode()}, revoked=[],
                     versions={OLD: dict(sequence=1)})
        self.real_ask = host.ask
        self.rows, self.requests = dict(attempt=[], suite=[], backup=[], worker=[]), {}
        self.instance, self.trace, self.running = dict(rev=1, paused=False), [], None
        # subprocess.wait can sleep while polling a child. Keep those waits off the updater's clock.
        clock = SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=Mock())
        for mock in (patch.object(host, "ask", side_effect=self.answer), patch.object(host, "time", clock),
                     patch.object(host, "serving", side_effect=lambda prefix, pid=None: self.running or self.active())):
            started = mock.start()
            self.addCleanup(mock.stop)
            self.ask = self.ask if hasattr(self, "ask") else started

    def answer(self, prefix, op, *a, timeout=90):
        """A controller with revisions and repeatable requests, as far as the updater uses one."""
        if op == "list":
            return self.rows[a[-1]]
        if op == "commission":
            self.trace.append("commission " + a[1])
            return self.commission(a[1])
        if op == "record":
            self.assertEqual(a, ("--kind", "system", "--id", "instance"))
            return dict(self.instance)
        if op != "status":
            args = dict(zip(a[::2], a[1::2]))
            if args.get("--request") in self.requests:
                return self.requests[args["--request"]]
            if int(args["--expected"]) != self.instance["rev"]:
                raise host.Refused("stale_revision")
            self.instance = dict(rev=self.instance["rev"] + 1, paused=op == "pause")
            if "--request" in args:
                self.requests[args["--request"]] = dict(self.instance)
            self.trace.append(op)
        return dict(instance=dict(self.instance), **self.instance)

    def commission(self, name):
        worker = next(w for w in self.rows["worker"] if w["id"] == name)
        worker.update(qualified=True, fingerprint=self.active())
        return worker

    def active(self):
        return host.load(self.prefix / "install.json", {})["active"]

    def install(self, **values):
        host.store(self.prefix / "install.json", dict(host.load(self.prefix / "install.json", {}), **values))

    def calls(self):
        file, names = self.prefix / "calls", {NEW: "new", NEXT: "next", LATER: "later"}
        return [names[x] for x in (file.read_text().split() if file.exists() else [])]

    def published(self, name="new", version="2.0.0", sequence=2, change=None, package=None, during=None,
                  signed_version=None, **values):
        digest = hashlib.sha256(name.encode()).hexdigest()
        if signed_version is not None:
            values["version"] = signed_version
        meta = json.dumps(dict(dict(sha256=digest, sequence=sequence, signer=self.signer, expires=host.time.time() + 999),
                               **values)).encode()
        (self.path / "meta").write_bytes(meta)
        signature = subprocess.check_output(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", self.key,
                                             "-in", self.path / "meta"])
        base = host.RELEASES + "download/v" + version + "/"
        files = {base + "linux-x86_64-stable.json": change or meta, base + "linux-x86_64-stable.sig": signature,
                 base + digest + ".tar.gz": package or name.encode()}

        def fetch(url, limit):
            if url.endswith(".tar.gz") and during:
                during()
            return (host.RELEASES + "tag/v" + version, b"") if url.endswith("/latest") else (url, files[url])
        return patch.object(host, "fetch", side_effect=fetch)

    def outcome(self):
        with patch("sys.stderr"):
            result = host.run(self.prefix)
        return result["reason"] or result["state"]

    def busy_check(self, when, name="new", sequence=2):
        self.rows["attempt"] = [dict(state="active")]
        with patch.object(host.time, "time", return_value=when), patch.object(host, "DRAIN", 0), \
                self.published(name, sequence=sequence):
            return self.outcome()


class Host(UpdateFixture):
    def test_installs_a_new_release_and_then_rests(self):
        (self.prefix / "update-left").mkdir()
        with self.published():
            self.assertEqual([self.outcome(), self.outcome()], ["updated", "current"])
        self.assertEqual((self.calls(), self.trace, self.instance["paused"]), (["new"], ["pause", "resume"], False))
        row = host.status(self.prefix)
        self.assertEqual((row["state"], row["latest"], row["updated"]["previous"]), ("current", "2.0.0", OLD))
        self.assertFalse(list(self.prefix.glob("update-*")))

    def test_acts_only_on_a_release_signed_by_a_trusted_key(self):
        forged = json.dumps(dict(sha256=NEXT, sequence=9, signer=self.signer, expires=time.time() + 999)).encode()
        for release, reason in ((self.published(change=forged), "untrusted_signer"),
                                (self.published(signer="d" * 64), "untrusted_signer"),
                                (self.published(expires=1), "expired_release"),
                                (self.published(version="2.0.0/../x"), "no_release_found"),
                                (self.published(change=b"[]"), "check_failed"),
                                (patch.object(host, "fetch", side_effect=IncompleteRead(b"")), "check_failed")):
            with self.subTest(reason=reason), release:
                self.assertEqual(self.outcome(), reason)
                self.assertEqual(host.status(self.prefix)["state"], "held")
        self.install(revoked=[self.signer])
        with self.published():
            self.assertEqual(self.outcome(), "untrusted_signer")
        self.assertEqual((self.calls(), self.trace), ([], []))

    def test_a_cut_off_download_is_not_blamed_on_the_release(self):
        with self.published(package=b"ne"):
            self.assertEqual(self.outcome(), "check_failed")
        with self.published():
            self.assertEqual(self.outcome(), "updated")

        class Reply(io.BytesIO):
            length = 60

            def geturl(self):
                return "https://example.com"
        with patch.object(host.urllib.request.OpenerDirector, "open", return_value=Reply(b"x" * 40)):
            with self.assertRaisesRegex(OSError, "incomplete"):
                self.fetch("https://example.com", 100)

    def test_never_moves_back_to_an_older_public_release(self):
        self.install(sequence=5, versions={OLD: dict(sequence=5)})
        with self.published(sequence=4, expires=1):
            self.assertEqual((self.outcome(), self.calls()), ("current", []))
        # Here a newer one was refused and then withdrawn. This factory is behind and must not claim otherwise.
        self.install(versions={OLD: dict(sequence=1)})
        with self.published(sequence=4):
            self.assertEqual((self.outcome(), self.calls()), ("release_withdrawn", []))

    def test_waits_for_work_but_not_forever(self):
        start = time.time()
        for hour in range(0, 11, 2):
            # Newer releases and failed checks in between do not start the clock again.
            with patch.object(host.time, "time", return_value=start + hour * 3600):
                self.rows["attempt"] = [dict(state="active")]
                with self.published(("new", "next", "later")[hour % 3], sequence=2 + hour, expires=start + 1e6):
                    self.assertEqual(self.outcome(), "waiting")
                with patch.object(host, "fetch", side_effect=OSError("offline")):
                    self.assertEqual(self.outcome(), "check_failed")
        self.assertEqual((self.calls(), self.trace), ([], []))
        with patch.object(host, "PATIENCE", -1), patch.object(host, "DRAIN", 0), self.published(sequence=20):
            # Now no new work starts, and what is running still finishes first.
            self.assertEqual([self.outcome(), self.outcome()], ["draining"] * 2)
            self.assertEqual((self.calls(), self.trace, self.instance["paused"]), ([], ["pause"], True))
            self.rows["attempt"] = []
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))
        self.assertEqual((self.trace, self.instance["paused"]), (["pause", "resume"], False))

    def test_a_single_old_reply_does_not_cost_a_busy_factory_another_twelve_hours(self):
        start = int(time.time())
        end = start + host.PATIENCE
        self.assertEqual(self.busy_check(start), "waiting")
        self.assertEqual(self.busy_check(end - 60, "prior", 0), "current")
        self.assertNotIn("behind", host.history(self.prefix))
        # The 15 minutes when the feed did not offer the update do not count as time behind.
        self.assertEqual(self.busy_check(end + 840), "waiting")
        self.assertEqual(host.history(self.prefix)["behind"], start + 900)
        self.assertEqual((self.trace, self.calls()), ([], []))
        self.assertEqual(self.busy_check(end + 900), "draining")
        self.assertEqual((self.trace, self.calls()), (["pause"], []))
        # A withdrawal releases the pause immediately. The next check must qualify the release again.
        self.assertEqual(self.busy_check(end + 901, "prior", 0), "current")
        self.assertEqual((self.trace, self.calls()), (["pause", "resume"], []))
        self.assertEqual(self.busy_check(end + 2701), "draining")
        self.rows["attempt"] = []
        with patch.object(host.time, "time", return_value=end + 2702), self.published():
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))
        self.assertFalse(self.instance["paused"])

    def test_a_withdrawal_or_changed_decision_ends_the_saved_wait(self):
        start = int(time.time())
        end = start + host.PATIENCE
        for case in ("twice", "late", "different", "operator", "installation", "clock"):
            with self.subTest(case=case):
                host.record(self.prefix, {})
                self.assertEqual(self.busy_check(start), "waiting")
                self.assertEqual(self.busy_check(end, "prior", 0), "current")
                if case == "twice":
                    self.assertEqual(self.busy_check(end + 1, "prior", 0), "current")
                elif case == "operator":
                    host.store(self.prefix / "updates.json", dict(enabled=True, at=end + 1))
                elif case == "installation":
                    self.install(previous=NEXT)
                check = end + dict(late=1801, clock=-1).get(case, 600)
                self.assertEqual(self.busy_check(check, "next" if case == "different" else "new"), "waiting")
                self.assertEqual(host.history(self.prefix)["behind"], check)
                self.assertEqual((self.trace, self.calls()), ([], []))

    def test_only_running_suites_count_as_work(self):
        now = time.time()
        self.rows["suite"] = [dict(state="running", expires=now + 99)]
        self.assertTrue(host.busy(self.prefix, {}))
        self.rows["suite"] = [dict(state="ready", due=now + 9), dict(state="prepared"),
                              dict(state="running", expires=now - 9)]
        self.assertFalse(host.busy(self.prefix, {}))
        # A worker that failed leaves its launching mark on the ended attempt.
        self.rows["attempt"] = [dict(state="suspended", launching=True)]
        self.assertFalse(host.busy(self.prefix, {}))
        self.rows["attempt"].append(dict(state="active"))
        self.assertTrue(host.busy(self.prefix, {}))

    def process(self, *command, age=60, pid=4242):
        """A process as Linux describes it, on a host that has been up for a day."""
        place = host.PROC / str(pid)
        place.mkdir(parents=True, exist_ok=True)
        (host.PROC / "uptime").write_text("86400.00 1000.00\n")
        (place / "cmdline").write_text("\0".join(map(str, command)) + "\0")
        started = int((86400 - age) * os.sysconf("SC_CLK_TCK"))
        (place / "stat").write_text(" ".join(["4242 (a ) b) S", *["0"] * 18, str(started), "0"]))
        return place

    def test_waits_for_backups_and_recovery_drills(self):
        release = self.prefix / "versions" / OLD
        with self.published():
            for program in (release / "engine/controller.py", release / "scripts/rehearse.py",
                            self.prefix / "current/scripts/rehearse.py"):
                self.process("python3", "-IB", program)
                self.assertEqual((self.outcome(), self.calls(), self.trace), ("waiting", [], []))
            # It is never cut off, also when the update is late. New work stops, so it does get its turn.
            with patch.object(host, "PATIENCE", -1), patch.object(host, "DRAIN", -1):
                self.assertEqual((self.outcome(), self.calls(), self.trace), ("draining", [], ["pause"]))
            shutil.rmtree(host.PROC / "4242")
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))

    def test_other_processes_do_not_delay_an_update(self):
        controller = self.prefix / "versions" / OLD / "engine/controller.py"
        cases = dict(other=(self.path / "other/versions" / OLD / "engine/controller.py", 60),
                     console=(self.prefix / "versions" / OLD / "scripts/console_agent.py", 60),
                     hanging=(controller, host.LONGEST + 60))
        for name, (program, age) in cases.items():
            with self.subTest(name):
                self.process("python3", program, age=age)
                self.assertFalse(host.occupied(self.prefix))
        # A tick has ended when it is looked at again. The next one has the same program and another start.
        place = self.process("python3", controller, age=1)
        self.assertEqual(len(host.requests(self.prefix)), 1)
        with patch.object(host.time, "sleep", lambda s: self.process("python3", controller, age=0)):
            self.assertFalse(host.occupied(self.prefix))
        self.assertTrue(host.occupied(self.prefix))
        (place / "stat").unlink()
        self.assertFalse(host.occupied(self.prefix))

    def test_a_question_that_hangs_is_not_mistaken_for_work(self):
        controller, real, asked = self.prefix / "versions" / OLD / "engine/controller.py", self.answer, []

        def hang(*args, **kw):
            asked.append(args)
            self.process("python3", controller, age=len(asked), pid=100 + len(asked))
            raise subprocess.TimeoutExpired("millwright", 90)

        def answer(prefix, op, *a, **kw):
            if op != "pause":
                return real(prefix, op, *a, **kw)
            with patch.object(host.subprocess, "run", hang):
                return self.real_ask(prefix, op, *a, **kw)
        self.ask.side_effect, now = answer, time.time()
        with self.published(expires=now + 9e5):
            self.assertEqual([self.outcome() for _ in range(3)], ["controller_silent"] * 3)
            self.assertEqual((len(asked), self.calls()), (6, []))  # Once to pause and once to settle that pause.
            self.process("python3", controller)  # Someone else's request still counts.
            self.assertEqual(self.outcome(), "waiting")
            shutil.rmtree(host.PROC / "4242")
            self.assertEqual(self.outcome(), "controller_silent")
            with patch.object(host.time, "time", return_value=now + 2000):
                self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))

    def test_a_pause_that_arrives_after_all_is_ended(self):
        real, late = self.answer, []

        def answer(prefix, op, *a, **kw):
            if op == "pause" and len(late) < lost:
                late.append(a)
                raise subprocess.TimeoutExpired("millwright", 90)
            return real(prefix, op, *a, **kw)
        self.ask.side_effect = answer
        for lost in (1, 2):
            with self.subTest(lost=lost), self.published():
                self.instance, late[:] = dict(rev=self.instance["rev"], paused=False), []
                self.assertEqual((self.outcome(), self.calls()), ("controller_silent", []))
                real(self.prefix, "pause", *late[-1])
                with patch.object(host, "fetch", side_effect=OSError("offline")):
                    self.outcome()
                self.assertFalse(self.instance["paused"])
        with self.published():
            self.assertEqual((self.outcome(), self.calls(), self.instance["paused"]), ("updated", ["new"], False))

    def test_requests_without_end_do_not_hold_an_update_forever(self):
        self.process("python3", self.prefix / "versions" / OLD / "engine/controller.py")
        for late, outcome in ((host.PATIENCE, "draining"), (host.PATIENCE + host.LONGEST, "updated")):
            host.record(self.prefix, dict(host.history(self.prefix), behind=int(time.time()) - late - 60))
            with patch.object(host, "DRAIN", -1), self.published():
                self.assertEqual(self.outcome(), outcome)
        self.assertFalse(self.instance["paused"])

    def test_a_hanging_controller_is_not_mistaken_for_work(self):
        self.process("python3", self.prefix / "versions" / OLD / "engine/controller.py")
        self.ask.side_effect = subprocess.TimeoutExpired("millwright", 90)
        with patch.object(host, "SILENCE", -1), self.published():
            self.outcome()
        self.assertEqual(self.calls(), ["new"])

    def test_work_that_starts_during_the_download_goes_first(self):
        with self.published(during=lambda: self.rows.update(attempt=[dict(state="active")])):
            self.assertEqual((self.outcome(), self.calls()), ("waiting", []))
        self.assertEqual((self.trace, self.instance["paused"]), (["pause", "resume"], False))

    def test_changes_during_the_download_are_respected(self):
        with self.published(during=lambda: host.choose(self.prefix, False)):
            self.assertEqual((self.outcome(), self.calls()), ("off", []))
        self.assertFalse(self.instance["paused"])
        self.assertEqual(host.status(self.prefix), dict(state="off", enabled=False))
        host.choose(self.prefix, True)
        self.assertEqual(host.status(self.prefix), dict(state="scheduled", latest="2.0.0", enabled=True))
        with self.published(during=lambda: self.install(pinned=True, previous=NEXT)):
            self.assertEqual((self.outcome(), self.calls()), ("waiting", []))
        with self.published("later", sequence=4):
            # This rollback came after updates were turned on, so it holds until the operator says so again.
            self.assertEqual(self.outcome(), "pinned_by_rollback")
            host.choose(self.prefix, True)
            self.assertEqual(self.outcome(), "updated")

    def test_a_controller_that_cannot_answer_still_gets_the_fix(self):
        for failure in (subprocess.TimeoutExpired("millwright", 90), ValueError("operation_failed")):
            with self.subTest(failure=failure):
                self.install(active=OLD, sequence=1, versions={OLD: dict(sequence=1)})
                (self.prefix / "calls").unlink(missing_ok=True)
                (self.prefix / "updates-seen.json").unlink(missing_ok=True)
                self.ask.side_effect = failure
                with self.published():
                    # One missing answer proves nothing. Half an hour of them means that it is broken.
                    self.assertEqual([self.outcome(), self.outcome(), self.calls()], ["controller_silent"] * 2 + [[]])
                    with patch.object(host, "SILENCE", -1):
                        self.outcome()
                self.assertEqual(self.calls(), ["new"])

    def test_an_unclear_answer_does_not_end_a_drain(self):
        self.rows["attempt"] = [dict(state="active")]
        real, asked = self.answer, []

        def locked(prefix, op, *a, **kw):
            asked.append(op)
            if self.instance["paused"] and op == "list" and asked.count("list") % 2:
                raise ValueError("operation_failed")
            return real(prefix, op, *a, **kw)
        self.ask.side_effect = locked
        with patch.object(host, "PATIENCE", -1), patch.object(host, "DRAIN", 0.2), self.published():
            self.assertEqual((self.outcome(), self.calls()), ("draining", []))
            # The same for the question whose pause this is.
            self.ask.side_effect = lambda prefix, op, *a, **kw: self.fail_on(op, "record") or real(prefix, op, *a, **kw)
            self.assertEqual((self.outcome(), self.calls()), ("still_paused", []))
            self.ask.side_effect, self.rows["attempt"] = real, []
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))
        self.assertFalse(self.instance["paused"])

    def fail_on(self, op, operation):
        if op == operation:
            raise ValueError("operation_failed")

    def test_a_pause_is_ended_only_by_whoever_made_it(self):
        self.instance["paused"] = True
        with self.published():
            self.assertEqual((self.outcome(), self.trace, self.instance["paused"]), ("updated", [], True))
        real = self.answer
        # The operator pauses between our reading and our pausing. Refused, or lost without an answer, it is not ours.
        for name, sequence, lost in (("next", 3, False), ("later", 4, True)):
            with self.subTest(lost=lost):
                self.instance = dict(rev=sequence * 10, paused=False)

                def race(prefix, op, *a, **kw):
                    if op == "pause" and not self.instance["paused"]:
                        self.instance = dict(rev=self.instance["rev"] + 1, paused=True)
                        if lost:
                            raise ValueError("operation_failed")
                    return real(prefix, op, *a, **kw)
                self.ask.side_effect = race
                with self.published(name, sequence=sequence):
                    self.assertEqual(self.outcome(), "controller_silent" if lost else "waiting")
                    self.assertEqual(self.outcome(), "updated")
                self.assertEqual(self.instance, dict(rev=sequence * 10 + 1, paused=True))
        self.ask.side_effect = real

    def test_a_person_decides_after_a_change_during_the_pause(self):
        self.instance["rev"] = 20
        changed = patch.object(host, "settle", side_effect=lambda *a: self.instance.update(rev=29) or True)
        with self.published(), changed:
            self.assertEqual(self.outcome(), "paused_during_update")
        self.assertEqual(self.instance, dict(rev=29, paused=True))
        self.instance["paused"] = False
        with self.published():
            self.assertEqual(self.outcome(), "current")

    def test_finds_its_own_pause_without_its_notes(self):
        self.rows["attempt"] = [dict(state="active")]
        with self.published(), patch.object(host, "PATIENCE", -1), patch.object(host, "DRAIN", 0):
            self.assertEqual(self.outcome(), "draining")
            (self.prefix / "updates-seen.json").write_text("{")
        with self.published():
            self.assertEqual((self.outcome(), self.instance["paused"]), ("waiting", False))
        self.instance["paused"] = True  # A person's pause stays, with or without notes.
        (self.prefix / "updates-seen.json").write_text("{")
        with self.published():
            self.outcome()
        self.assertTrue(self.instance["paused"])

    def test_maintenance_does_not_depend_on_the_queue(self):
        self.rows["worker"] = [dict(id="local", enabled=True, qualified=True, fingerprint=OLD)]

        def answer(prefix, op, *a, **kw):
            if op == "status":
                raise ValueError("queue_unavailable")
            return self.answer(prefix, op, *a, **kw)
        self.ask.side_effect = answer
        with self.published():
            self.assertEqual((self.outcome(), self.trace), ("updated", ["pause", "resume", "commission local"]))
        reads = [c.args[1:] for c in self.ask.call_args_list if c.args[1] in ("status", "record")]
        self.assertEqual(reads, [("record", "--kind", "system", "--id", "instance")] * 3)

    def test_first_malformed_result_counts_as_a_missed_answer(self):
        for value in (None, {}, {"rev": True, "paused": False}, {"rev": 2, "paused": "no"}):
            result = subprocess.CompletedProcess([], 0, stdout=json.dumps(dict(ok=True, result=value)))
            with patch.object(host.subprocess, "run", return_value=result), self.subTest(value=value):
                self.ask.side_effect = self.real_ask
                seen = {}
                with self.assertRaisesRegex(host.Held, "controller_silent"):
                    host.pause(self.prefix, seen)
                self.assertNotIn("paused", seen)

    def test_maintenance_keeps_the_previous_instance_silence_clock(self):
        old = int(time.time()) - 900
        seen = dict(silent=dict(status=old), asked=dict(backup=True))
        self.ask.side_effect = ValueError("controller_unavailable")
        with self.assertRaisesRegex(host.Held, "controller_silent"):
            host.pause(self.prefix, seen)
        self.assertEqual(seen["silent"], {"status": old})
        self.assertNotIn("paused", seen)
        self.ask.side_effect = self.answer
        self.instance["paused"] = True
        self.assertTrue(host.pause(self.prefix, seen))
        self.assertEqual((seen["silent"], self.trace), ({}, []))

    def test_checks_the_worker_again_on_the_new_release(self):
        self.rows["worker"] = [dict(id="local", enabled=True, qualified=True, fingerprint=OLD),
                               dict(id="spare", enabled=True, qualified=False), dict(id="gone", enabled=False)]
        with self.published():
            self.assertEqual((self.outcome(), self.trace), ("updated", ["pause", "resume", "commission local"]))
            self.assertEqual((self.outcome(), self.trace[3:]), ("current", []))

        def broken(name):
            self.rows["worker"][0].update(qualified=False, fingerprint=self.active())
            raise ValueError("qualification_failed")
        self.trace.clear()
        with patch.object(self, "commission", broken), self.published("next", sequence=3):
            self.assertEqual([self.outcome() for _ in range(4)], ["worker_unqualified"] * 4)
            self.assertEqual(self.trace, ["pause", "resume"] + ["commission local"] * 2)
            self.assertEqual(host.status(self.prefix)["reason"], "worker_unqualified")
            # Turning updates off does not drop it, and the timer stays for the next daily try.
            self.assertTrue(host.ensure(self.prefix))
            self.log.unlink()
            host.choose(self.prefix, False)
            self.assertNotIn("disable", self.log.read_text() if self.log.exists() else "")
        self.rows["worker"][0]["qualified"] = True  # Someone repaired it by hand.
        self.assertEqual((self.outcome(), self.trace[4:]), ("off", []))
        self.assertIn("disable --now " + host.unit(), self.log.read_text())
        self.instance["paused"] = True
        host.choose(self.prefix, True)
        with self.published("later", sequence=4):
            # A paused factory cannot run the check, so it waits.
            self.assertEqual((self.outcome(), self.trace[4:]), ("updated", []))
            self.instance["paused"] = False
            self.assertEqual((self.outcome(), self.trace[4:]), ("current", ["commission local"]))

    def test_checks_the_worker_again_after_a_rollback(self):
        self.rows["worker"] = [dict(id="local", enabled=True, qualified=True, fingerprint=OLD)]
        with self.published():
            self.assertEqual(self.outcome(), "updated")
            self.assertEqual(self.rows["worker"][0]["fingerprint"], NEW)
            self.install(active=OLD, previous=NEW, pinned=True, failure=dict(release=NEW, when=1))
            self.trace.clear()
            self.assertEqual((self.outcome(), self.trace), ("release_failed_here", ["commission local"]))
            self.assertEqual((self.outcome(), self.trace[1:]), ("release_failed_here", []))

        def back(name):  # The supervisor goes back while the check on the newer release fails.
            self.rows["worker"][0].update(qualified=False, fingerprint=self.active())
            self.install(active=OLD, previous=NEXT, pinned=True, failure=dict(release=NEXT, when=2))
            raise ValueError("qualification_failed")
        with self.published("next", sequence=3):
            with patch.object(self, "commission", back):
                self.assertEqual(self.outcome(), "worker_unqualified")
            self.assertEqual((self.outcome(), self.rows["worker"][0]["qualified"]), ("release_failed_here", True))

    def test_a_busy_or_changed_worker(self):
        worker = dict(id="local", enabled=True, qualified=True, fingerprint=OLD, generation=1, remote="a")
        self.rows["worker"] = [worker]

        def busy(name):
            raise ValueError("ineligible")
        with self.published():
            with patch.object(self, "commission", busy):
                # Other work has its place, so nothing is known about the release yet.
                self.assertEqual([self.outcome() for _ in range(4)], ["updated"] + ["current"] * 3)
                late = patch.object(host.time, "time", return_value=time.time() + 1.5 * 86400)
                self.rows["backup"] = []
                with late, self.published(expires=time.time() + 9e5):
                    self.assertEqual(self.outcome(), "worker_unqualified")
            # Its owner has to decide about another machine under the same name.
            worker.update(qualified=False, remote="b")
            self.trace.clear()
            self.assertEqual((self.outcome(), self.trace, worker["qualified"]), ("current", [], False))

    def test_one_worker_does_not_keep_the_others_waiting(self):
        for code in ("qualification_failed", "ineligible"):
            with self.subTest(code=code):
                self.install(active=OLD, sequence=1, versions={OLD: dict(sequence=1)})
                (self.prefix / "updates-seen.json").unlink(missing_ok=True)
                self.rows["worker"] = [dict(id=name, enabled=True, qualified=True, fingerprint=OLD)
                                       for name in ("alpha", "local")]
                self.trace.clear()

                def one(name):
                    if name == "alpha":
                        raise ValueError(code)
                    return Host.commission(self, name)
                failed = code != "ineligible"
                with self.published(), patch.object(self, "commission", one):
                    self.assertEqual(self.outcome(), "worker_unqualified" if failed else "updated")
                    self.assertEqual(self.rows["worker"][1]["fingerprint"], NEW)
                    for _ in range(3):
                        self.assertEqual(self.outcome(), "worker_unqualified" if failed else "current")
                self.assertEqual([self.trace.count("commission " + name) for name in ("alpha", "local")],
                                 [2 if failed else 4, 1])
                with self.published():  # The check that is still owed runs a day later at the latest.
                    late = time.time() + 1.5 * 86400
                    with patch.object(host.time, "time", return_value=late), self.published(expires=late + 999):
                        self.assertEqual(self.outcome(), "current")
                self.assertEqual(self.rows["worker"][0]["fingerprint"], NEW)

    def test_the_first_check_after_an_upgrade_by_hand_includes_the_worker(self):
        for seen in (None, "{"):  # Never written, or damaged.
            with self.subTest(seen=seen):
                self.rows["worker"] = [dict(id="local", enabled=True, qualified=True, fingerprint=OLD)]
                self.install(active=NEW, previous=OLD, sequence=2, versions={NEW: dict(sequence=2)})
                file = self.prefix / "updates-seen.json"
                file.unlink(missing_ok=True) if seen is None else file.write_text(seen)
                self.trace.clear()
                with self.published():
                    self.assertEqual([self.outcome(), self.outcome()], ["current"] * 2)
                self.assertEqual((self.trace, self.rows["worker"][0]["fingerprint"]), (["commission local"], NEW))

    def test_a_refused_release_does_not_cancel_the_operators_choice(self):
        self.install(pinned=True, previous=LATER, sequence=1)
        host.choose(self.prefix, True)
        with self.published(), patch.dict(os.environ, INSTALL="refuse"):
            self.assertEqual(self.outcome(), "release_refused")
        with self.published("next", sequence=3):
            self.assertEqual(self.outcome(), "updated")

    def test_an_upgrade_by_hand_replaces_the_record_of_the_last_update(self):
        with self.published():
            self.outcome()
        self.install(active=NEXT, previous=NEW, sequence=3, failure=dict(release=NEW, when=1),
                     versions={NEXT: dict(sequence=3)})
        with self.published("next", sequence=3):
            self.assertEqual(self.outcome(), "current")
        row = host.status(self.prefix)
        self.assertEqual((row["state"], "updated" in row), ("current", False))

    def test_only_lasting_silence_means_a_broken_controller(self):
        real = self.ask.side_effect
        lost = ValueError("operation_failed")
        self.ask.side_effect = lost
        with self.published():
            self.assertEqual(self.outcome(), "controller_silent")
        self.ask.side_effect = real
        with patch.object(host, "fetch", side_effect=OSError("offline")):
            self.outcome()  # A check in between that missed no answer.
        later = time.time() + 7200
        self.ask.side_effect = lost
        with patch.object(host.time, "time", return_value=later), self.published(expires=later + 9e5):
            self.assertEqual((self.outcome(), self.calls()), ("controller_silent", []))
            # It answers questions and never pauses. That must not hold the update forever.
            self.ask.side_effect = lambda prefix, op, *a, **kw: self.fail_on(op, "pause") or \
                real(prefix, op, *a, **kw)
            self.assertEqual((self.outcome(), self.calls()), ("controller_silent", []))
        with patch.object(host.time, "time", return_value=later + 2000), self.published(expires=later + 9e5):
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))

    def test_single_missed_answers_never_add_up(self):
        self.rows["attempt"] = [dict(state="active")]
        host.record(self.prefix, dict(behind=1))
        now, asked = [time.time()], []

        def answer(prefix, op, *a, **kw):
            if a[-1:] == ("attempt",):
                asked.append(op)
                if len(asked) in lost:
                    raise ValueError("operation_failed")
            return self.answer(prefix, op, *a, **kw)
        self.ask.side_effect = answer
        with patch.object(host.time, "time", lambda: now[0]), patch.object(host.time, "monotonic", lambda: now[0]), \
                patch.object(host.time, "sleep", lambda s: now.__setitem__(0, now[0] + s)), \
                self.published(expires=now[0] + 9e5):
            for lost in ({20}, {1}, {30}, {1, 2}, {61}, {1}):  # A busy host misses a few answers in every check.
                asked.clear()
                self.assertEqual((self.outcome(), self.calls()), ("draining", []))
                self.assertGreater(len(asked), 55)
                now[0] += 900
            lost = range(1, 999)
            self.assertEqual((self.outcome(), self.calls()), ("draining", []))
            now[0] += 1800  # Now this one question has had no answer for half an hour. The others have.
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))

    def test_restored_records_keep_the_pause_they_contain(self):
        host.record(self.prefix, dict(paused=11))
        self.instance = dict(rev=10, paused=True)  # Restored to just before the noted pause.
        with self.published():
            self.assertEqual(self.outcome(), "updated")
        self.assertEqual((self.instance, self.trace), (dict(rev=10, paused=True), []))

    def test_a_worker_check_leaves_no_lasting_alert(self):
        # The check covers the Python version, so the engine and this test have to use the same one.
        path = patch.dict(os.environ, PATH=f"{self.path}/bin:{Path(sys.executable).parent}:/usr/bin:/bin")
        path.start()
        self.addCleanup(path.stop)
        f = Factory(self.path / "engine")
        self.addCleanup(f.close)
        docker = self.path / "bin/docker"
        docker.write_text("#!/bin/sh\necho 1\n")
        docker.chmod(0o700)

        def engine(change):
            start = "import os, sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; import agents, core\n" \
                    "c = core.Context(Path(os.environ['MW_HOME']), 'x')\n"
            subprocess.run([sys.executable, "-IBc", start + change + "\nc.unlock()", ROOT / "engine"], check=True,
                           timeout=60, env=dict(os.environ, MW_HOME=str(f.home)))
        engine("w = c.need('worker', 'local')\n"
               "c.put('worker', 'local', dict(w, qualified=True, fingerprint=agents.fingerprint(c, w)))")
        f("project.create", id="site")
        f("mission.set", project="site", id="ship", title="Ship", needs=[dict(kind="automation")])
        f("configure", autonomous=True)

        def alerts():
            return {a[0] for a in f("health")["alerts"]} & {"commission_required", "missed_or_failed"}
        self.assertEqual((f("tick")["state"], alerts()), ("idle", set()))
        docker.write_text("#!/bin/sh\necho 2\n")  # Stands for a release that changes how work is checked.
        # Such a tick still finishes what it did. An attempt that stays active would block the worker check forever.
        ticket = f("ticket.submit", project="site", title="x", scope=["app/**"], authorized=True, acceptance=["ok"],
                   verification={"ok": {"path": "app/index.html", "contains": "x"}})["id"]
        f("claim", ticket=ticket)
        dead = subprocess.Popen(["true"])
        dead.wait()
        engine("a = c.all('attempt')[-1]; c.put('attempt', a['id'], "
               f"dict(a, launching=True, automatic=True, driver={dead.pid}))")
        self.assertEqual([f.fail("tick") for _ in range(2)], ["commission_required"] * 2)
        self.assertEqual([a["state"] for a in f("list", kind="attempt")], ["suspended"])
        self.assertEqual(alerts(), {"commission_required"})
        checks = f("mission.status", project="site", id="ship")["missions"][0]["checks"]
        self.assertEqual([(x["state"], x["reason"]) for x in checks[1:]], [("blocked", "commission_required")])
        docker.write_text("#!/bin/sh\necho 1\n")
        self.assertEqual((f("tick")["state"], alerts()), ("idle", set()))
        # Unfinished jobs would turn into alerts later and stay.
        jobs = [f("record", kind="schedule", id=x["id"]) for x in f("list", kind="schedule")]
        self.assertEqual({x["stage"] for x in jobs}, {"empty"})

    def test_an_interrupted_update_never_leaves_the_factory_paused(self):
        for crash in ("ask", "install", "settle"):
            with self.subTest(crash=crash):
                self.install(active=OLD, sequence=1, versions={OLD: dict(sequence=1)}, pinned=False)
                (self.prefix / "updates-seen.json").unlink(missing_ok=True)
                self.instance, self.requests = dict(rev=1, paused=False), {}
                real, answer = subprocess.run, self.answer

                def die(*a, **kw):
                    raise KeyboardInterrupt  # Not handled anywhere, like a kill or a reboot.

                def stop(args, **kw):
                    return die() if "install" in args else real(args, **kw)

                def late(prefix, op, *a, **kw):
                    reply = answer(prefix, op, *a, **kw)
                    return die() if op == "pause" else reply
                changes = dict(ask=patch.object(self.ask, "side_effect", late),
                               settle=patch.object(host, "settle", die),
                               install=patch.object(host.subprocess, "run", stop))
                with self.published(), changes[crash], self.assertRaises(KeyboardInterrupt):
                    host.run(self.prefix)
                self.ask.side_effect = self.answer
                self.assertTrue(self.instance["paused"])
                # The network can be gone afterward, and the operator can have turned updates off.
                with patch.object(host, "fetch", side_effect=OSError("offline")):
                    self.outcome()
                self.assertFalse(self.instance["paused"])
                # One interruption, such as a reboot, does not count against the release.
                with self.published():
                    self.assertEqual(self.outcome(), "current" if crash == "settle" else "updated")

    def test_off_ends_a_pause_at_once(self):
        self.rows["attempt"] = [dict(state="active")]
        with self.published(), patch.object(host, "PATIENCE", -1), patch.object(host, "DRAIN", 0):
            self.assertEqual(self.outcome(), "draining")
        real, self.ask.side_effect = self.ask.side_effect, OSError("no controller")
        host.ensure(self.prefix)
        self.log.unlink()
        # The controller cannot answer now, so the timer has to stay to try again.
        row = host.choose(self.prefix, False)
        self.assertEqual((row["state"], row["reason"], row["enabled"]), ("held", "still_paused", False))
        self.assertFalse(self.log.exists() and "disable" in self.log.read_text())
        self.ask.side_effect = real
        with self.published():
            self.assertEqual((self.outcome(), self.calls()), ("off", []))
        self.assertIn("disable --now " + host.unit(), self.log.read_text())
        self.assertEqual((host.status(self.prefix), self.instance["paused"]), (dict(state="off", enabled=False), False))

    def test_the_old_release_can_still_be_finishing(self):
        with self.published(), patch.object(host, "settle", return_value=False):
            self.running = OLD
            self.assertEqual(self.outcome(), "switching")
            self.assertTrue(self.instance["paused"])
            self.assertEqual((self.outcome(), host.status(self.prefix)["state"]), ("switching", "switching"))
            self.running = None
            self.assertEqual((self.outcome(), self.instance["paused"]), ("current", False))

    def test_skips_a_release_that_failed_here_and_takes_the_next(self):
        # The supervisor leaves this after it went back by itself.
        self.install(pinned=True, previous=NEW, failure=dict(release=NEW, when=1), sequence=2)
        with self.published():
            self.assertEqual((self.outcome(), self.calls()), ("release_failed_here", []))
        with self.published("next", "2.0.1", 3):
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["next"]))

    def test_respects_a_manual_rollback_until_updates_are_turned_on_again(self):
        self.install(pinned=True, previous=NEW, sequence=2)
        with self.published("next", "2.0.1", 3):
            self.assertEqual((self.outcome(), self.calls()), ("pinned_by_rollback", []))
            host.choose(self.prefix, True)
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["next"]))
        # Going back to the same release once more is a new decision, so the earlier one does not end this hold.
        self.install(pinned=True, previous=NEXT, active=OLD, sequence=3)
        with self.published("next", "2.0.1", 3):
            self.assertEqual((self.outcome(), self.calls()), ("pinned_by_rollback", ["next"]))

    def test_turning_updates_on_without_a_rollback_does_not_undo_a_later_one(self):
        host.choose(self.prefix, True)
        with self.published():
            self.assertEqual(self.outcome(), "updated")
            self.install(pinned=True, previous=NEW, active=OLD)
            self.assertEqual((self.outcome(), self.calls()), ("pinned_by_rollback", ["new"]))
            # The answer to the choice must not repeat the problem it has just solved.
            row = host.choose(self.prefix, True)
            self.assertEqual((row["state"], row["enabled"]), ("scheduled", True))
            self.assertEqual(self.outcome(), "updated")

    def test_a_failure_the_release_recovered_from_does_not_hide_a_later_manual_rollback(self):
        self.install(active=NEW, previous=OLD, failure=dict(release=NEW, when=1), sequence=2)
        with self.published():
            self.assertEqual(self.outcome(), "current")
        self.install(active=OLD, previous=NEW, pinned=True)
        with self.published("next", "2.0.1", 3):
            self.assertEqual((self.outcome(), self.calls()), ("pinned_by_rollback", []))

    def test_a_refused_release_is_tried_once_a_day(self):
        with self.published(), patch.dict(os.environ, INSTALL="refuse"):
            self.assertEqual([self.outcome() for _ in range(3)], ["release_refused"] * 3)
            self.assertEqual((self.calls(), self.instance["paused"]), (["new"], False))
            with patch.object(host, "RETRY", -1):
                self.outcome()
            self.assertEqual(self.calls(), ["new"] * 2)
        with self.published("next", "2.0.1", 3):
            self.assertEqual(self.outcome(), "updated")

    def test_an_installer_that_hangs_is_not_repeated_at_once(self):
        real = subprocess.run

        def hang(args, **kw):
            if "install" in args:
                raise subprocess.TimeoutExpired(args, 1)
            return real(args, **kw)
        with self.published(), patch.object(host.subprocess, "run", side_effect=hang):
            self.assertEqual([self.outcome() for _ in range(3)], ["check_failed"] * 2 + ["release_refused"])
        self.assertFalse(self.instance["paused"])

    def test_needs_a_current_backup_and_space(self):
        self.rows["backup"] = [dict(updated=time.time() - 3 * 86400)]
        with self.published():
            self.assertEqual(self.outcome(), "backup_overdue")
            self.rows["backup"].append(dict(updated=time.time() - 60))
            with patch.object(host, "FREE", 1 << 60):
                self.assertEqual(self.outcome(), "disk_low")
            self.assertEqual(self.outcome(), "updated")

    def test_removes_only_old_copies_that_nothing_refers_to(self):
        names = dict(unused="1" * 64, recent="2" * 64, previous="3" * 64, running="4" * 64, other="quarantine-1")
        for name in names.values():
            (self.prefix / "versions" / name).mkdir()
            if name != names["recent"]:
                os.utime(self.prefix / "versions" / name, (1, 1))
        os.utime(self.prefix / "versions" / OLD, (1, 1))
        self.install(previous=names["previous"])
        self.running = names["running"]
        host.prune(self.prefix)
        self.assertEqual({p.name for p in (self.prefix / "versions").iterdir()},
                         {OLD, *names.values()} - {names["unused"]})

    def test_frequent_releases_keep_only_a_few_unused_copies(self):
        # Ten releases a day would otherwise keep 140 copies for the 14-day age limit.
        unused = [hashlib.sha256(f"unused-{n}".encode()).hexdigest() for n in range(10)]
        for age, name in enumerate(unused):
            (self.prefix / "versions" / name).mkdir()
            stamp = time.time() - 3600 * (age + 1)
            os.utime(self.prefix / "versions" / name, (stamp, stamp))
        previous, running = "1" * 64, "2" * 64
        for name in (previous, running):
            (self.prefix / "versions" / name).mkdir()
            os.utime(self.prefix / "versions" / name, (1, 1))
        self.install(previous=previous)
        self.running = running
        host.prune(self.prefix)
        kept = {p.name for p in (self.prefix / "versions").iterdir()}
        # Everything in use stays whatever its age; of the unused copies only the newest SPARE stay.
        self.assertEqual(kept, {OLD, previous, running, *unused[:host.SPARE]})

    def test_stray_entries_never_displace_a_spare_copy(self):
        real = [hashlib.sha256(f"real-{n}".encode()).hexdigest() for n in range(host.SPARE)]
        for age, name in enumerate(real):
            (self.prefix / "versions" / name).mkdir()
            stamp = time.time() - 3600 * (age + 2)
            os.utime(self.prefix / "versions" / name, (stamp, stamp))
        stray = hashlib.sha256(b"stray").hexdigest()
        (self.prefix / "versions" / stray).symlink_to(self.prefix / "versions" / real[0])
        self.install()
        host.prune(self.prefix)
        self.assertTrue(all((self.prefix / "versions" / name).is_dir() for name in real))

    def test_nothing_is_removed_without_an_active_release(self):
        old = hashlib.sha256(b"old").hexdigest()
        (self.prefix / "versions" / old).mkdir()
        os.utime(self.prefix / "versions" / old, (1, 1))
        (self.prefix / "install.json").write_text("{}")
        host.prune(self.prefix)
        self.assertTrue((self.prefix / "versions" / old).is_dir())

    def test_current_check_keeps_every_copy_when_the_running_release_is_unknown(self):
        # The feed is current even if the supervisor cannot report which release it serves.
        versions = self.prefix / "versions"
        for n in range(host.SPARE + 1):
            (versions / hashlib.sha256(f"other-{n}".encode()).hexdigest()).mkdir()
        before = set(versions.iterdir())
        with self.published(sha256=OLD), patch.object(host, "serving", return_value=None):
            self.assertEqual(self.outcome(), "current")
        self.assertEqual(set(versions.iterdir()), before)

    def test_cleanup_stops_on_a_changed_or_lost_running_release(self):
        versions = self.prefix / "versions"
        for n in range(host.SPARE + 1):
            (versions / hashlib.sha256(f"copy-{n}".encode()).hexdigest()).mkdir()
        before = set(versions.iterdir())
        for observed in (None, NEW):
            with self.subTest(observed=observed), patch.object(host, "serving", side_effect=[OLD, observed]):
                host.prune(self.prefix)
                self.assertEqual(set(versions.iterdir()), before)

    def test_cleanup_rechecks_the_running_release_for_each_removal(self):
        versions = self.prefix / "versions"
        names = [hashlib.sha256(f"version-{n}".encode()).hexdigest() for n in range(host.SPARE + 2)]
        for n, name in enumerate(names):
            path = versions / name
            path.mkdir()
            when = time.time() - 60 * (n + 1)
            os.utime(path, (when, when))
        with patch.object(host, "serving", side_effect=[OLD, OLD, names[-1]]):
            host.prune(self.prefix)
        self.assertEqual({p.name for p in versions.iterdir()}, {OLD, *names[:host.SPARE], names[-1]})

    def test_service_requires_a_single_safe_interpreter_path(self):
        for directory in ("two words", "python@3"):
            with self.subTest(directory=directory), patch.object(sys, "executable", str(self.path / directory / "python3")):
                with self.assertRaisesRegex(ValueError, "^unsafe_service_argument$"):
                    host.ensure(self.prefix)
        self.assertFalse(self.log.exists())
        for unit in (host.unit, host.watch_unit):
            self.assertFalse((host.folder() / unit("service")).exists())
        self.assertTrue(host.ensure(self.prefix))
        for unit, action in ((host.unit, "run"), (host.watch_unit, "watch")):
            service = (host.folder() / unit("service")).read_text()
            self.assertIn(f"ExecStart={self.path}/bin/python3 -IB {self.prefix}/update.py {action}\n", service)

    def test_on_by_default_and_off_stays_off(self):
        self.assertEqual(host.find(), self.prefix)
        self.assertTrue(host.ensure(self.prefix))
        self.assertIn("enable --now " + host.unit(), self.log.read_text())
        service = (host.folder() / host.unit("service")).read_text()
        self.assertIn(f"-IB {self.prefix}/update.py run", service)
        self.assertIn(f"MW_HOME={self.path}/home", service)
        self.assertEqual((self.prefix / "update.py").read_bytes(), host.SOURCE.read_bytes())
        self.assertEqual(host.status(self.prefix), dict(state="scheduled", enabled=True))
        os.utime(self.prefix / "update.py", (1, 1))
        self.log.unlink()
        host.ensure(self.prefix)
        self.assertNotIn("daemon-reload", self.log.read_text())
        # A factory that never completed a check is not healthy for longer than a day.
        self.assertEqual(host.status(self.prefix)["state"], "stale")
        self.assertEqual(host.choose(self.prefix, False), dict(state="off", enabled=False))
        self.assertIn("disable --now " + host.unit(), self.log.read_text())
        self.log.unlink()
        # Neither a controller restart nor a check already queued changes the operator's choice.
        self.assertFalse(host.ensure(self.prefix))
        self.assertFalse(self.log.exists())
        with self.published():
            self.assertEqual((self.outcome(), self.calls()), ("off", []))
        self.assertNotIn(" enable", self.log.read_text())

    def test_a_light_look_every_minute_starts_the_full_check_once_per_release(self):
        self.assertTrue(host.ensure(self.prefix))
        log = self.log.read_text()
        self.assertIn("enable --now " + host.unit(), log)
        self.assertIn("enable --now " + host.watch_unit(), log)
        service = (host.folder() / host.watch_unit("service")).read_text()
        self.assertIn(f"-IB {self.prefix}/update.py watch", service)
        self.assertIn("OnUnitInactiveSec=1min", (host.folder() / host.watch_unit()).read_text())
        # An older update.py put back by a rollback has no watch: the unit's condition skips it cleanly.
        condition = next(line for line in service.splitlines() if line.startswith("ExecCondition="))
        argv = shlex.split(condition.split("=", 1)[1])
        self.assertEqual(subprocess.run(argv).returncode, 0)
        older = (self.prefix / "update.py").read_text().replace(host.WATCHES, "def removed(prefix):")
        (self.prefix / "update.py").write_text(older)
        self.assertEqual(subprocess.run(argv).returncode, 1)
        (self.prefix / "update.py").unlink()
        self.assertNotIn(subprocess.run(argv, stderr=subprocess.DEVNULL).returncode, (0, 255))
        self.log.unlink()
        start = "start --no-block " + host.unit("service")

        def look(tag):
            with patch.object(host, "latest_tag", return_value=tag):
                return host.watch(self.prefix)["started"]
        # Nothing new, nothing found or an outage: no full check.
        host.record(self.prefix, dict(latest="1.0.0"))
        self.assertEqual([look("v1.0.0"), look(None)], [False, False])
        with patch.object(host, "latest_tag", side_effect=OSError("down")):
            self.assertFalse(host.watch(self.prefix)["started"])
        self.assertFalse(self.log.exists())
        # A new latest release starts the full check once, even if that check then holds it back.
        self.assertTrue(look("v2.0.0"))
        host.record(self.prefix, dict(latest="1.0.0", checked=int(time.time()) + 1))
        self.assertFalse(look("v2.0.0"))
        self.assertEqual(self.log.read_text().count(start), 1)
        watch = host.status(self.prefix)["watch"]
        self.assertEqual({k: watch[k] for k in ("latest", "result", "started")},
                         dict(latest="v2.0.0", result="repeat", started="v2.0.0"))
        self.assertEqual(watch["timer"], "done")  # The stand-in systemctl succeeds silently.
        self.assertIn("is-active " + host.watch_unit(), self.log.read_text())
        # No check has finished since that start: one retry, and only while no check is running.
        host.record(self.prefix, dict(latest="1.0.0", checked=1))
        with patch.object(host, "checking", return_value=True):
            self.assertFalse(look("v2.0.0"))
        self.assertEqual(host.status(self.prefix)["watch"]["result"], "busy")
        self.assertEqual([look("v2.0.0"), look("v2.0.0")], [True, False])
        self.assertEqual(self.log.read_text().count(start), 2)
        # A check that finished after the start decided, even if it held the release back.
        with patch.object(host, "systemctl", return_value="done"):
            self.assertTrue(look("v2.0.2"))
        host.record(self.prefix, dict(latest="1.0.0", checked=int(time.time()) + 1))
        self.assertFalse(look("v2.0.2"))
        self.assertEqual(host.status(self.prefix)["watch"]["result"], "repeat")
        # A start that fails is tried again at the next look.
        with patch.object(host, "systemctl", return_value=None):
            self.assertFalse(look("v2.0.1"))
        self.assertEqual(host.status(self.prefix)["watch"]["result"], "start_failed")
        self.assertTrue(look("v2.0.1"))
        # Off means no look and no start, and both timers go.
        self.log.unlink()
        self.assertEqual(host.choose(self.prefix, False)["state"], "off")
        self.assertIn("disable --now " + host.watch_unit(), self.log.read_text())
        self.assertIn("disable --now " + host.unit(), self.log.read_text())
        self.assertFalse(look("v3.0.0"))
        self.assertNotIn(start, self.log.read_text())

    def test_the_light_look_reads_only_where_latest_points(self):
        def reply(code, location):
            def open_(request, timeout):
                if code == 200:
                    return io.BytesIO(b"page")
                raise host.urllib.error.HTTPError(host.RELEASES + "latest", code, "moved",
                                                  {"Location": location}, io.BytesIO(b""))
            return SimpleNamespace(open=open_)
        cases = [((302, host.RELEASES + "tag/v1.40.35"), "v1.40.35"),
                 ((302, "/CodySwannGT/millwright/releases/tag/v1.40.35"), "v1.40.35"),
                 ((302, "https://example.com/CodySwannGT/millwright/releases/tag/v1.40.35"), None),
                 ((302, host.RELEASES + "tag/v1.40.35/../x"), None),
                 ((302, host.RELEASES + "tag/latest"), None),
                 ((404, ""), None), ((200, ""), None)]
        for (code, location), expected in cases:
            with patch.object(host.urllib.request, "build_opener", return_value=reply(code, location)):
                self.assertEqual(host.latest_tag(), expected, location)

    def test_damaged_records_are_reported_and_repaired(self):
        (self.prefix / "update.py").touch()
        (self.prefix / "updates-seen.json").write_text("")
        self.assertEqual(host.status(self.prefix)["state"], "scheduled")
        with self.published():
            self.assertEqual(self.outcome(), "updated")
        # The damaged choice can have been off, so nothing is installed until the operator says so again.
        (self.prefix / "updates.json").write_text("")
        with self.published("next", sequence=3):
            self.assertEqual((self.outcome(), self.calls()), ("off", ["new"]))
            self.assertEqual(host.status(self.prefix)["reason"], "settings_unreadable")
            host.choose(self.prefix, True)
            self.assertEqual(self.outcome(), "updated")

    def test_runs_as_its_own_program_beside_an_older_release(self):
        host.ensure(self.prefix)
        shutil.rmtree(self.prefix / "versions" / OLD / "scripts")
        code = ("import platform, sys; platform.system = lambda: 'Linux'; platform.machine = lambda: 'x86_64'; "
                "import runpy; sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")

        def call(action):
            p = subprocess.run([sys.executable, "-IBc", code, self.prefix / "update.py", action], capture_output=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            return json.loads(p.stdout)
        self.assertEqual(call("status"), dict(state="scheduled", enabled=True))
        self.assertEqual(call("off"), dict(state="off", enabled=False))
        self.assertEqual(call("run"), dict(state="off", reason=""))
        self.assertEqual(call("on"), dict(state="scheduled", enabled=True))

    def test_leaves_other_installations_alone(self):
        # These tests also run from an installed release, so their own folder is not always a checkout.
        with patch.object(host, "SOURCE", self.prefix / "checkout/millwright/scripts/update_host.py"):
            self.assertIsNone(host.find())
        for name, value in (("system", "Darwin"), ("machine", "aarch64")):
            with patch.object(host.platform, name, return_value=value):
                self.assertIsNone(host.find())
        host.controller_unit().unlink()
        self.assertIsNone(host.find())
        self.assertEqual(host.status(None), dict(state="unsupported", enabled=False))
        # A controller asks at every start, so that one is silent. An operator who asks for more gets a reason.
        p = subprocess.run([sys.executable, "-IB", ROOT / "scripts/update_host.py"], capture_output=True, text=True)
        self.assertEqual((p.returncode, json.loads(p.stdout), p.stderr), (0, dict(scheduled=False), ""))
        for action in ("run", "on", "off"):
            with self.assertRaisesRegex(SystemExit, "not a managed"):
                host.main(action)

    def test_another_installation_with_the_same_home_gets_no_updates(self):
        other = self.path / "other"
        shutil.copytree(self.prefix, other)
        shutil.copyfile(host.SOURCE, other / "update.py")
        shutil.copyfile(host.SOURCE, self.prefix / "update.py")
        for prefix, found in ((self.prefix, self.prefix), (other, None)):
            for name in ("versions/" + OLD + "/scripts/update_host.py", "update.py"):
                with patch.object(host, "SOURCE", prefix / name):
                    self.assertEqual(host.find(), found)
        # The service can name the installation through a link.
        (self.path / "link").symlink_to(self.prefix)
        text = host.controller_unit().read_text()
        host.controller_unit().write_text(text.replace(str(self.prefix), str(self.path / "link")))
        self.assertEqual(host.find(), self.prefix)
        host.controller_unit().write_text("[Service]\n")
        self.assertIsNone(host.find())

    def test_status_follows_a_return_to_the_old_release_at_once(self):
        with self.published(version="2.0.0"):
            self.assertEqual(self.outcome(), "updated")
        self.install(active=OLD, previous=NEW, pinned=True, versions={OLD: dict(version="millwright 1.0.0")})
        row = host.status(self.prefix)
        self.assertEqual((row["state"], row["installed"], "updated" in row), ("scheduled", "1.0.0", False))
        self.install(failure=dict(release=NEW, when=1))
        self.assertEqual(host.status(self.prefix)["reason"], "release_failed_here")

    def test_two_factories_in_one_account_have_their_own_timers(self):
        host.ensure(self.prefix)
        with patch.dict(os.environ, MW_HOME=str(self.path / "other")):
            other = host.unit()
        self.assertNotEqual(host.unit(), other)
        self.assertRegex(host.unit(), "^millwright-updates-[0-9a-f]{16}[.]timer$")
        # The minute look shares the factory's ID but not the full update's name, so a check for any active
        # millwright-updates-*.service never mistakes a look for an update.
        self.assertRegex(host.watch_unit(), "^millwright-watch-[0-9a-f]{16}[.]timer$")
        self.assertEqual(host.watch_unit().split("-")[2], host.unit().split("-")[2])
        self.assertFalse(fnmatch.fnmatch(host.watch_unit("service"), "millwright-updates-*.service"))
        self.assertFalse(fnmatch.fnmatch(host.watch_unit("service"), "millwright-updates*"))
        self.assertTrue(fnmatch.fnmatch(host.unit("service"), "millwright-updates-*.service"))

    def test_the_engine_behaves_as_the_updater_expects(self):
        f = Factory(self.path / "engine")
        self.addCleanup(f.close)
        environment = patch.dict(os.environ, MW_HOME=str(f.home))
        (self.prefix / "current/bin").mkdir(parents=True)
        (self.prefix / "current/bin/millwright").write_text(f'#!/bin/sh\nexec "{BIN}" "$@"\n')
        (self.prefix / "current/bin/millwright").chmod(0o700)
        self.ask.side_effect = self.real_ask
        with environment:
            # A pause of ours, found again after its notes are lost.
            seen = {}
            self.assertTrue(host.pause(self.prefix, seen))
            self.assertTrue(f("status")["instance"]["paused"])
            seen = dict(paused=None)
            self.assertTrue(host.resume(self.prefix, seen))
            self.assertEqual((f("status")["instance"]["paused"], seen), (False, {}))
            # A person's pause at the revision we had noted, because our own request never arrived.
            rev = f("status")["instance"]["rev"]
            f("pause", expected=rev)
            self.assertTrue(host.resume(self.prefix, dict(paused=rev + 1)))
            self.assertTrue(f("status")["instance"]["paused"])
            f("resume")
            # Someone changes the factory during our pause.
            host.pause(self.prefix, seen)
            f("configure", expected=seen["paused"], slots=2)
            self.assertFalse(host.resume(self.prefix, seen))
            self.assertTrue(f("status")["instance"]["paused"])
            f("resume")
            # A failed worker ends its attempt but not the launching mark on it.
            f("project.create", id="site")
            edit = "--- a/index.html\n+++ b/index.html\n@@ -1,1 +1,1 @@\n-this line does not exist\n+x\n"
            ticket = f("ticket.submit", project="site", title="Bad edit", scope=["app/**"], authorized=True,
                       acceptance=["ok"], verification={"ok": {"path": "app/index.html", "contains": "x"}},
                       edits=[{"app": edit}])
            f.fail("run", ticket=ticket["id"])
            attempt = f("list", kind="attempt")[0]
            self.assertEqual((attempt["state"], attempt["launching"]), ("suspended", True))
            self.assertFalse(host.busy(self.prefix, {}))

    def test_reports_when_checks_stop_or_an_update_never_starts(self):
        good = dict(state="waiting", reason="", checked=time.time())
        for seen, state in ((good, "waiting"), (dict(good, checked=1), "stale"), (dict(good, behind=1), "held")):
            host.store(self.prefix / "updates-seen.json", seen)
            self.assertEqual(host.status(self.prefix)["state"], state)
        with patch.object(host, "systemctl", return_value=None):
            self.assertEqual(host.status(self.prefix)["state"], "stopped")

    def test_downloads_stay_on_https(self):
        with self.assertRaises(OSError):
            host.Secure().redirect_request(None, None, 302, "", {}, "http://example.com/x")


    FIRST_SUPERVISOR = "print('first supervisor')\n"

    def programs(self, supervisor="print('new supervisor')  # announces\n", installer=INSTALLER + "# new installer\n"):
        """The release that runs here carries newer copies of the supervisor and the installer than the first one."""
        first = self.prefix / "versions" / ("b" * 64) / "scripts"
        first.mkdir(parents=True)
        (first / "supervise.py").write_text(self.FIRST_SUPERVISOR)
        (first / "release.py").write_text(INSTALLER)
        (self.prefix / "supervise.py").write_text(self.FIRST_SUPERVISOR)
        scripts = self.prefix / "versions" / OLD / "scripts"
        (scripts / "supervise.py").write_text(supervisor)
        (scripts / "release.py").write_text(installer)
        self.seal()
        # Boot time and a supervisor process that started at boot, long before any copy was placed.
        (self.path / "proc/4242").mkdir(parents=True)
        (self.path / "proc/stat").write_text("cpu 0\nbtime 1000\n")
        (self.path / "proc/4242/stat").write_text("4242 (python3) S" + " 0" * 18 + " 0\n")
        # A systemd whose restart starts the supervisor in the file now. A newer copy then says which it is.
        fake = self.path / "fake_systemctl.py"
        fake.write_text(f"""import hashlib, json, os, sys, time
from pathlib import Path
args = [a for a in sys.argv[1:] if a != "--user"]
with open({str(self.log)!r}, "a") as f: f.write(" ".join(sys.argv[1:]) + "\\n")
prefix, proc = Path({str(self.prefix)!r}), Path({str(self.path / "proc")!r})
if args[:1] == ["show"]: print(4242)
if args[:1] == ["restart"] and "fails" not in (prefix / "supervise.py").read_text():
    ticks = round((time.time() + 1 - 1000) * os.sysconf("SC_CLK_TCK"))
    (proc / "4242/stat").write_text("4242 (python3) S" + " 0" * 18 + f" {{ticks}}\\n")
    if "announces" in (prefix / "supervise.py").read_text():
        code = hashlib.sha256((prefix / "supervise.py").read_bytes()).hexdigest()
        (prefix / ".supervisor.json").write_text(json.dumps(dict(sha256=code, pid=4242,
                                                 started=round(1000 + ticks / os.sysconf("SC_CLK_TCK"), 2))))
""")
        (self.path / "bin/systemctl").write_text(f"#!/bin/sh\nexec {sys.executable} {fake} \"$@\"\n")
        for change in (patch.object(host, "STEADY", 0),):
            change.start()
            self.addCleanup(change.stop)
        return scripts

    def seal(self):
        """Sign the active release's tree as it is now."""
        versions = host.load(self.prefix / "install.json", {})["versions"]
        versions[OLD]["files"] = host.inventory(self.prefix / "versions" / OLD)
        self.install(versions=versions)

    def restarts(self):
        return sum(" restart " in f" {line} " for line in self.log.read_text().splitlines()) if self.log.exists() else 0

    def test_existing_factories_get_the_supervisor_and_installer_of_the_healthy_release(self):
        scripts = self.programs()
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        for name, source in (("supervise.py", "supervise.py"), ("recovery.py", "release.py")):
            self.assertEqual((self.prefix / name).read_bytes(), (scripts / source).read_bytes())
        self.assertEqual((self.prefix / "supervise.py.previous").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.prefix / "recovery.py.previous").read_text(), INSTALLER)
        # The running supervisor was the old copy, so it was started again while new work was paused.
        self.assertEqual((self.restarts(), self.trace, self.instance["paused"]), (1, ["pause", "resume"], False))
        self.assertTrue(host.supervisor(self.prefix))
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        self.assertEqual((self.restarts(), self.trace), (1, ["pause", "resume"]))

    def test_the_supervisor_is_not_restarted_while_work_runs(self):
        self.programs()
        self.rows["attempt"] = [dict(state="active")]
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual((self.restarts(), self.trace), (0, []))
        self.rows["attempt"] = []
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        self.assertEqual(self.restarts(), 1)

    def test_a_silent_controller_never_counts_as_quiet_for_a_restart(self):
        self.programs()
        later = int(time.time()) + 10 * host.SILENCE
        self.ask.side_effect = ValueError("unanswered")
        for when in (time.time(), later, later + 100):
            with patch.object(host.time, "time", return_value=when), self.published(sequence=0, expires=later + 9e5):
                self.assertEqual(self.outcome(), "waiting")
        self.assertEqual(self.restarts(), 0)

    def test_a_pause_that_is_not_seen_does_not_allow_a_restart(self):
        self.programs()
        real = self.answer
        self.ask.side_effect = lambda prefix, op, *a, **kw: dict(rev=self.instance["rev"], paused=False) \
            if op == "record" and "pause" in self.trace else real(prefix, op, *a, **kw)
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual(self.restarts(), 0)

    def test_a_pause_of_the_operator_stays(self):
        self.programs()
        self.instance = dict(rev=5, paused=True)
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        self.assertEqual((self.restarts(), self.trace, self.instance), (1, [], dict(rev=5, paused=True)))

    def test_a_supervisor_that_does_not_start_is_replaced_and_not_tried_again(self):
        self.programs(supervisor="print('fails')\n")
        with self.published(sequence=0), patch.object(host, "confirmed", side_effect=[False, True]):
            self.assertEqual(self.outcome(), "supervisor_refused")
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.restarts(), self.instance["paused"]), (2, False))
        for _ in range(2):
            with self.published(sequence=0):
                self.assertEqual(self.outcome(), "current")
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.restarts(), self.trace), (2, ["pause", "resume"]))

    def test_a_release_that_neither_copy_starts_is_not_restarted_every_check(self):
        self.programs(supervisor="print('fails')\n")
        with patch.object(host, "confirmed", return_value=False):
            with self.published(sequence=0):
                self.assertEqual(self.outcome(), "supervisor_failed")
            with self.published(sequence=0):
                self.assertEqual(self.outcome(), "current")
        self.assertEqual((self.restarts(), self.instance["paused"]), (2, False))

    def test_a_resume_while_the_checks_run_stops_the_restart(self):
        self.programs()
        real = self.answer

        def answer(prefix, op, *a, **kw):
            # Someone resumes the factory between our pause and the restart.
            if op == "list" and "suite" in a and "pause" in self.trace and self.instance["paused"]:
                self.instance = dict(rev=self.instance["rev"] + 1, paused=False)
            return real(prefix, op, *a, **kw)
        self.ask.side_effect = answer
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual((self.restarts(), self.instance["paused"]), (0, False))

    def test_a_lost_answer_to_the_restart_does_not_cause_another(self):
        self.programs()
        real, answers = host.systemctl, []

        def systemctl(*a):
            out = real(*a)
            if a[0] == "restart":
                answers.append(out)
                return None  # The restart happened, but its answer never arrived.
            return out
        with patch.object(host, "systemctl", side_effect=systemctl), self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        self.assertEqual(self.restarts(), 1)
        self.assertTrue(host.supervisor(self.prefix))

    def interrupt_restart(self, turn, before=False):
        original = host.systemctl
        def stop(*args):
            kill = args[0] == "restart" and self.restarts() + 1 == turn
            if kill and before:
                raise SystemExit
            answer = original(*args)
            if kill:
                raise SystemExit
            return answer
        with patch.object(host, "systemctl", side_effect=stop), self.assertRaises(SystemExit):
            self.outcome()
        self.assertIn("starting", host.history(self.prefix)["supervisor"])

    def stop_before_replacement(self):
        self.programs(supervisor="print('fails')\n")
        store = host.record
        def interrupt(prefix, seen):
            store(prefix, seen)
            if seen.get("supervisor", {}).get("refused"):
                raise SystemExit
        with self.published(sequence=0), patch.object(host, "confirmed", return_value=False), \
                patch.object(host, "record", side_effect=interrupt), self.assertRaises(SystemExit):
            self.outcome()
        self.assertIn("fails", (self.prefix / "supervise.py").read_text())
        self.assertEqual(self.restarts(), 1)

    def test_pending_fallback_does_not_require_a_feed(self):
        self.stop_before_replacement()
        with patch.object(host, "fetch", side_effect=OSError("offline")):
            self.assertEqual(self.outcome(), "check_failed")
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.restarts(), self.instance["paused"]), (2, False))
        self.assertNotIn("starting", host.history(self.prefix)["supervisor"])

    def test_pending_fallback_does_not_require_an_eligible_upgrade(self):
        self.stop_before_replacement()
        with self.published(), patch.object(host, "protected", return_value=False):
            self.assertEqual(self.outcome(), "backup_overdue")
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.restarts(), self.calls()), (2, []))

    def supersede(self, same, stopped=False):
        if not stopped:
            self.stop_before_replacement()
        prior = self.prefix / "supervise.py.previous"
        copy = self.prefix / "supervise.py"
        rejected = copy.read_text()
        def check():
            self.assertEqual(copy.read_text(), self.FIRST_SUPERVISOR)
        with self.published(during=check):
            if stopped:
                self.lost_first_restart("updated")
            else:
                self.assertEqual(self.outcome(), "updated")
        # The fallback started one tick after the rename. Backdating the file would change its ctime.
        hz = os.sysconf("SC_CLK_TCK")
        ticks = int((copy.stat().st_ctime - 1000) * hz) + 1
        (self.path / "proc/4242/stat").write_text("4242 (python3) S" + " 0" * 18 + f" {ticks}\n")
        self.assertTrue(host.supervisor(self.prefix))
        root = self.prefix / "versions" / NEW
        scripts = root / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "supervise.py").write_text(rejected if same else "print('second fails')\n")
        versions = host.load(self.prefix / "install.json", {})["versions"]
        versions[NEW]["files"] = host.inventory(root)
        self.install(versions=versions)
        with self.published(), patch.object(host, "confirmed", side_effect=[False, True]):
            self.assertEqual(self.outcome(), "current" if same else "supervisor_refused")
        self.assertEqual((copy.read_text(), prior.read_text()), (self.FIRST_SUPERVISOR,)*2)
        self.assertEqual(self.restarts(), (2 if same else 4) - int(stopped))

    def test_following_release_contains_the_refused_program(self):
        self.supersede(True)

    def test_following_release_cannot_roll_back_to_the_refused_program(self):
        self.supersede(False)

    def lost_first_restart(self, outcome):
        self.programs(supervisor="print('fails')\n")
        with self.published(sequence=0):
            self.interrupt_restart(1)
        state = host.history(self.prefix)["supervisor"]
        self.assertNotIn("refused", state)
        original, answer, actions = host.systemctl, self.ask.side_effect, []

        def control(*args):
            if "ActiveState" in args:
                return "active" if actions else "failed"
            if "MainPID" in args and not actions:
                return "0"
            if args[0] == "start":
                actions.append(args)
                self.ask.side_effect = answer
                return ""
            return original(*args)

        self.ask.side_effect = ValueError("unavailable")
        with patch.object(host, "systemctl", side_effect=control), patch.object(host, "confirmed", return_value=True):
            self.assertEqual(self.outcome(), outcome)
        self.assertEqual(actions, [("start", "--job-mode=fail", host.controller_unit().name)])
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        after = host.history(self.prefix)["supervisor"]
        self.assertIn(state["starting"], after["refused"])
        self.assertNotIn("starting", after)

    def test_first_restart_dies_before_refusal_and_feed_is_offline(self):
        with patch.object(host, "fetch", side_effect=OSError("offline")):
            self.lost_first_restart("check_failed")

    def test_first_restart_dies_before_refusal_and_a_repair_arrives(self):
        self.supersede(False, stopped=True)

    def test_operator_restores_previous_after_a_pinned_rollback(self):
        self.stop_before_replacement()
        state = host.history(self.prefix)["supervisor"]
        self.install(active=NEW, healthy=NEW, pinned=True, previous=OLD, sequence=2)
        copy = self.prefix / "supervise.py"
        with self.published("next", "2.0.1", 3):
            self.assertEqual(self.outcome(), "pinned_by_rollback")
            host.choose(self.prefix, True)
            self.assertEqual(self.outcome(), "supervisor_changed")
            self.assertEqual((self.restarts(), self.calls()), (1, []))
            self.assertEqual(host.checksum(copy.read_bytes()), state["starting"])
            host.choose(self.prefix, False)
            copy.write_text(self.FIRST_SUPERVISOR)
            host.choose(self.prefix, True)
            self.assertEqual(self.outcome(), "updated")
        after = host.history(self.prefix)["supervisor"]
        self.assertNotIn("starting", after)
        self.assertEqual(after["interrupted"], state["starting"])
        self.assertEqual((self.restarts(), self.calls()), (1, ["next"]))

    def test_an_unbound_restart_needs_verified_prior_bytes(self):
        self.programs()
        with self.published(sequence=0):
            self.interrupt_restart(1, before=True)
        seen = host.history(self.prefix)
        del seen["supervisor"]["release"], seen["supervisor"]["previous"]
        host.record(self.prefix, seen)
        with self.published():
            self.assertEqual(self.outcome(), "supervisor_changed")
            for name in ("supervise.py", "supervise.py.previous"):
                (self.prefix / name).write_text("# operator copy")
            self.assertEqual(self.outcome(), "programs_edited")
            self.assertEqual((self.restarts(), self.calls()), (0, []))
            for name in ("supervise.py", "supervise.py.previous"):
                (self.prefix / name).write_text(self.FIRST_SUPERVISOR)
            self.assertEqual(self.outcome(), "programs_edited")  # Same file in an unregistered tree.
            versions = host.load(self.prefix / "install.json", {})["versions"]
            root = self.prefix / "versions" / ("b" * 64)
            versions["b" * 64] = dict(sequence=0, files=host.inventory(root))
            self.install(versions=versions)
            (root / "drift").touch()
            self.assertEqual(self.outcome(), "programs_edited")
            (root / "drift").unlink()
            self.assertEqual(self.outcome(), "updated")
        self.assertEqual((self.restarts(), self.calls()), (0, ["new"]))

    def test_waiting_for_a_suite_preserves_the_confirmed_fallback_on_upgrade(self):
        self.programs()
        self.rows["suite"] = [dict(state="running", expires=time.time()+3600)]
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "waiting")
        self.rows["suite"] = []
        with self.published():
            self.assertEqual(self.outcome(), "updated")
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.prefix / "supervise.py.previous").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual(self.restarts(), 0)

    def test_lost_after_restoring_the_previous_file_cannot_reinstall_the_candidate(self):
        self.programs()
        with self.published(sequence=0):
            self.interrupt_restart(1, before=True)
        save = host.record
        def stop(prefix, seen):
            save(prefix, seen)
            if seen.get("supervisor", {}).get("interrupted"):
                raise SystemExit
        with self.published():
            with patch.object(host, "record", side_effect=stop), self.assertRaises(SystemExit):
                self.outcome()
            self.assertEqual(self.outcome(), "updated")
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.restarts(), self.calls()), (0, ["new"]))

    def test_intent_precedes_supervisor_placement(self):
        self.programs()
        save = host.record
        def stop(prefix, seen):
            save(prefix, seen)
            if seen.get("supervisor", {}).get("starting"):
                raise SystemExit
        with self.published(sequence=0):
            with patch.object(host, "record", side_effect=stop), self.assertRaises(SystemExit):
                self.outcome()
            self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
            self.assertEqual(self.outcome(), "current")
        self.assertEqual(self.restarts(), 1)

    def prior_unit_failed(self, wait, fail=False):
        self.programs()
        starts = []
        original = host.systemctl
        def control(*args):
            if "ActiveState" in args:
                return "failed"
            if "MainPID" in args:
                return "0"
            if args[0] == "start":
                starts.append((self.prefix / "supervise.py").read_text())
                return ""
            return original(*args)
        with self.published(sequence=0):
            if wait:
                self.rows["suite"] = [dict(state="running", expires=time.time()+3600)]
                self.assertEqual(self.outcome(), "waiting")
                self.rows["suite"] = []
            with patch.object(host, "systemctl", side_effect=control), patch.object(host, "confirmed", return_value=not fail):
                for _ in range(3 if fail else 1):
                    self.assertEqual(self.outcome(), "supervisor_failed" if fail else "waiting")
            self.assertEqual(starts, [self.FIRST_SUPERVISOR])
            self.assertFalse(host.history(self.prefix)["supervisor"].get("refused"))
            if fail:
                return
            self.assertEqual(self.outcome(), "current")
        self.assertEqual(self.restarts(), 1)
        self.assertIn("new supervisor", (self.prefix / "supervise.py").read_text())

    def test_prior_unit_failed_before_placement(self):
        self.prior_unit_failed(False)

    def test_prior_unit_failed_while_waiting_for_work(self):
        self.prior_unit_failed(True)

    def test_failed_start_of_prior_unit_observes_its_own_cooldown(self):
        self.prior_unit_failed(False, fail=True)

    def test_known_cancellation_before_dispatch_does_not_count_as_a_restart(self):
        self.programs()
        save = host.record
        def intervene(prefix, seen):
            save(prefix, seen)
            if seen.get("supervisor", {}).get("phase") == "restart":
                self.rows["attempt"] = [dict(state="active")]
        with patch.object(host, "record", side_effect=intervene), self.published(sequence=0):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual(self.restarts(), 0)
        self.assertEqual(host.history(self.prefix)["supervisor"]["phase"], "place")
        self.rows["attempt"] = []
        with self.published(sequence=0), patch.object(host, "stopped", return_value=True), \
                patch.object(host, "confirmed", return_value=True):
            self.assertEqual(self.outcome(), "waiting")
        self.assertFalse(host.history(self.prefix)["supervisor"].get("refused"))

    def test_after_cooldown_an_identical_fallback_is_only_tried_once(self):
        self.programs()
        with self.published(sequence=0), patch.object(host, "supervisor", return_value=False), \
                patch.object(host, "confirmed", return_value=False):
            self.assertEqual(self.outcome(), "supervisor_failed")
            prior = host.history(self.prefix)["supervisor"]["refused"]
            with patch.object(host.time, "time", return_value=time.time()+host.RETRY+1):
                self.assertEqual(self.outcome(), "supervisor_failed")
                self.assertEqual(self.outcome(), "supervisor_failed")
            self.assertEqual(self.restarts(), 3)
            self.assertEqual(host.history(self.prefix)["supervisor"]["refused"], prior)

    def test_drift_after_interruption_preserves_operator_edits(self):
        self.stop_before_replacement()
        prior = self.prefix / "supervise.py.previous"
        prior.write_text("# operator choice")
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "programs_edited")
        self.assertEqual((prior.read_text(), self.restarts()), ("# operator choice", 1))

    def test_only_a_failed_unit_without_a_process_allows_a_start(self):
        self.stop_before_replacement()
        starts = []
        original = host.systemctl
        def control(*args):
            if "MainPID" in args:
                return pid
            if "ActiveState" in args:
                return state
            if args[0] == "start":
                starts.append(args)
                return None
            return original(*args)
        self.ask.side_effect = ValueError("no controller")
        install = host.load(self.prefix / "install.json", {})
        with patch.object(host, "systemctl", side_effect=control), self.published(sequence=0):
            for state, pid in (("inactive", "0"), ("failed", None), ("failed", "4242"), (None, "0")):
                self.assertIsNone(host.restart_action(self.prefix, install, None, True))
            state, pid = "failed", "0"
            with patch.object(host, "requests", return_value={("4242", 1001.)}):
                self.assertIsNone(host.restart_action(self.prefix, install, None, True))
            with patch.object(host, "confirmed", return_value=True):
                self.outcome()
        self.assertEqual(starts, [("start", "--job-mode=fail", host.controller_unit().name)])
        self.assertEqual(self.restarts(), 1)
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)

    def test_interrupted_success_needs_steady_confirmation(self):
        self.programs()
        with self.published(sequence=0):
            self.interrupt_restart(1)
            with patch.object(host, "confirmed", return_value=False):
                self.assertEqual(self.outcome(), "waiting")
            self.assertIn("starting", host.history(self.prefix)["supervisor"])
            self.assertEqual(self.outcome(), "current")
        self.assertNotIn("starting", host.history(self.prefix)["supervisor"])
        self.assertEqual((self.restarts(), self.trace), (1, ["pause", "resume"]))

    def test_staging_does_not_identify_a_process_that_predates_the_rename(self):
        self.programs()
        staged = self.prefix / "supervise.py.next"
        staged.write_text("print('new supervisor')\n")
        # Simulate the staged file waiting for placement while the old supervisor starts.
        earlier = time.time() - 60
        os.utime(staged, (earlier, earlier))
        started = earlier + 30
        staged.replace(self.prefix / "supervise.py")
        self.assertFalse(host.supervisor(self.prefix, ("313", started)))

    def test_a_quick_fallback_can_prove_the_older_supervisor_started_after_replacement(self):
        self.programs(supervisor="print('fails')\n")
        copy = self.prefix / "supervise.py"
        # A legacy supervisor writes no marker. Linux reports whole boot seconds and clock ticks.
        elapsed = []
        clock = time.time

        def confirm(prefix, active):
            if copy.read_text() != self.FIRST_SUPERVISOR:
                elapsed.clear()
                return False
            hz = os.sysconf("SC_CLK_TCK")
            since = int((clock() + sum(elapsed) - .999) * hz) / hz
            self.assertFalse(host.supervisor(prefix, ("313", copy.stat().st_mtime)))
            return host.supervisor(prefix, ("313", since))

        with self.published(sequence=0), patch.object(host, "confirmed", side_effect=confirm), \
                patch.object(host.time, "sleep", side_effect=elapsed.append):
            self.assertEqual(self.outcome(), "supervisor_refused")
        self.assertEqual((self.restarts(), self.trace), (2, ["pause", "resume"]))

    def test_work_arriving_during_the_start_time_gap_blocks_restart(self):
        self.programs()

        def arrival(delay):
            self.rows["suite"] = [dict(state="running", expires=time.time() + 600)]

        # Exercise the start-time gap even when the host takes over a second to reach this check.
        now = time.time()
        with self.published(sequence=0), patch.object(host, "placed", return_value=now), \
                patch.object(host.time, "time", return_value=now), \
                patch.object(host.time, "sleep", side_effect=arrival) as gap:
            self.assertIsNot(time.sleep, gap)
            self.assertEqual(self.outcome(), "waiting")
        gap.assert_called_once_with(1 + 1 / os.sysconf("SC_CLK_TCK"))
        self.assertEqual(self.restarts(), 0)
        self.assertEqual(host.history(self.prefix)["supervisor"]["phase"], "place")

    def test_interrupted_fallback_keeps_the_refusal(self):
        scripts = self.programs(supervisor="print('fails')\n")
        rejected = host.checksum((scripts / "supervise.py").read_bytes())
        with self.published(sequence=0):
            with patch.object(host, "confirmed", return_value=False):
                self.interrupt_restart(2)
            self.assertIn(rejected, host.history(self.prefix)["supervisor"]["refused"])
            self.assertEqual(self.outcome(), "supervisor_refused")
            self.assertEqual(self.outcome(), "current")
        self.assertNotIn("starting", host.history(self.prefix)["supervisor"])
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual((self.restarts(), self.trace), (2, ["pause", "resume"]))

    def test_interruption_before_restart_still_respects_running_work(self):
        self.programs()
        with self.published(sequence=0):
            self.interrupt_restart(1, before=True)
            self.rows["suite"] = [dict(state="running", expires=time.time()+3600)]
            self.assertEqual(self.outcome(), "waiting")
            self.assertEqual(self.restarts(), 0)
            self.rows["suite"] = []
            self.assertEqual(self.outcome(), "current")
        self.assertEqual(self.restarts(), 1)

    def test_steady_means_the_same_process_across_both_observations(self):
        a, b = ("4242", 1001.), ("4242", 1002.)
        for readings, expected in (([a, a, a, a], True), ([a, a, b, b], False),
                                   ([a, b, a, b], False), ([None, None], False)):
            sleeps = []
            with self.subTest(readings=readings), patch.object(host, "main_process", side_effect=readings), \
                    patch.object(host, "supervisor", return_value=True), \
                    patch.object(host.time, "sleep", side_effect=sleeps.append), \
                    patch.object(host.time, "monotonic", side_effect=lambda: sum(sleeps)):
                self.assertIs(host.confirmed(self.prefix, OLD, limit=5, steady=1), expected)
        for value in (None, "", "0", "unavailable"):
            with patch.object(host, "systemctl", return_value=value):
                self.assertIsNone(host.main_process())

    def test_newer_repair_can_pass_an_interrupted_restart(self):
        self.programs()
        with self.published(sequence=0):
            self.interrupt_restart(1, before=True)
        self.ask.side_effect = ValueError("controller unavailable")
        with self.published():
            self.outcome()
            with patch.object(host, "SILENCE", -1):
                self.outcome()
        self.assertEqual(self.calls(), ["new"])
        self.assertEqual(self.restarts(), 0)
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertNotIn("refused", host.history(self.prefix)["supervisor"])

    def test_resume_and_work_during_confirmation_cancel_the_fallback(self):
        self.programs()
        def intervene(*args):
            self.instance = dict(rev=self.instance["rev"] + 1, paused=False)
            self.rows["attempt"] = [dict(state="active")]
            return False
        with self.published(sequence=0), patch.object(host, "confirmed", side_effect=intervene):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual((self.restarts(), self.trace), (1, ["pause"]))

    def test_installation_drift_during_confirmation_stops_the_fallback(self):
        self.programs()
        def intervene(*args):
            self.install(pinned=True)
            return False
        with self.published(sequence=0), patch.object(host, "confirmed", side_effect=intervene):
            self.assertEqual(self.outcome(), "waiting")
        self.assertEqual(self.restarts(), 1)

    def test_a_failed_supervisor_stays_visible_without_more_restarts(self):
        self.programs(supervisor="print('fails')\n")
        with patch.object(host, "confirmed", return_value=False), patch.object(host, "supervisor", return_value=False):
            for _ in range(3):
                with self.published(sequence=0):
                    self.assertEqual(self.outcome(), "supervisor_failed")
        self.assertEqual((self.restarts(), self.instance["paused"]), (2, False))

    def test_a_link_chosen_by_an_operator_is_kept(self):
        self.programs()
        chosen = self.path / "chosen.py"
        chosen.write_text(INSTALLER + "# the operator's own\n")
        (self.prefix / "recovery.py").unlink()
        (self.prefix / "recovery.py").symlink_to(chosen)
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "programs_edited")
        self.assertTrue((self.prefix / "recovery.py").is_symlink())
        self.assertEqual((chosen.read_text().endswith("own\n"), self.restarts()), (True, 0))

    def test_a_marker_left_by_an_ended_process_does_not_count(self):
        self.programs()
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        self.assertTrue(host.supervisor(self.prefix))
        # The same PID now belongs to a process that started later, without saying which copy it is.
        stat = self.path / "proc/4242/stat"
        ticks = int(stat.read_text().split()[-1]) + 500
        stat.write_text("4242 (python3) S" + " 0" * 18 + f" {ticks}\n")
        (self.prefix / "supervise.py").touch()
        os.utime(self.prefix / "supervise.py", (time.time() + 3600, time.time() + 3600))
        self.assertFalse(host.supervisor(self.prefix))

    def test_programs_come_only_from_a_release_tree_that_matches_its_signature(self):
        scripts = self.programs()
        (scripts / "release.py").write_text(INSTALLER + "# changed after signing\n")
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "release_drift")
        self.assertEqual(((self.prefix / "recovery.py").read_text(), self.restarts()), (INSTALLER, 0))
        (scripts / "release.py").unlink()
        (scripts / "release.py").symlink_to(self.prefix / "recovery.py")
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "release_drift")  # A link is never read or followed.
        self.assertEqual(((self.prefix / "recovery.py").read_text(), self.restarts()), (INSTALLER, 0))

    def test_an_edited_copy_is_kept(self):
        self.programs()
        (self.prefix / "recovery.py").write_text(INSTALLER + "# edited by hand\n")
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "programs_edited")
        self.assertIn("edited by hand", (self.prefix / "recovery.py").read_text())
        self.assertEqual((self.prefix / "supervise.py").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual(self.restarts(), 0)
        # A release still installs with the copies that are there.
        with self.published():
            self.assertEqual(self.outcome(), "updated")

    def test_an_interrupted_refresh_finishes_on_the_next_check(self):
        scripts = self.programs()
        real = host.write

        def cut(path, data):
            if path.name == "supervise.py.previous":
                raise OSError("power lost")
            real(path, data)
        with patch.object(host, "write", side_effect=cut), self.published(sequence=0):
            self.assertEqual(self.outcome(), "check_failed")
        self.assertEqual((self.prefix / "recovery.py").read_bytes(), (scripts / "release.py").read_bytes())
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        self.assertEqual((self.prefix / "supervise.py").read_bytes(), (scripts / "supervise.py").read_bytes())
        self.assertEqual((self.prefix / "supervise.py.previous").read_text(), self.FIRST_SUPERVISOR)
        self.assertEqual(self.restarts(), 1)

    def test_programs_never_come_from_a_release_a_rollback_left_pinned(self):
        self.programs()
        self.install(pinned=True, previous=NEW)
        with self.published(sequence=0):
            self.assertEqual(self.outcome(), "current")
        self.assertEqual((self.prefix / "recovery.py").read_text(), INSTALLER)
        self.assertEqual((self.restarts(), self.trace), (0, []))

    def test_the_next_release_is_installed_by_the_installer_of_the_healthy_one(self):
        self.programs()
        with self.published():
            self.assertEqual(self.outcome(), "updated")
        self.assertIn("# new installer", (self.prefix / "recovery.py").read_text())
        self.assertEqual(self.calls(), ["new"])

    def test_the_running_release_can_change_before_its_installer_is_refreshed(self):
        self.programs(supervisor=self.FIRST_SUPERVISOR, installer=INSTALLER)
        candidate = self.prefix / "versions" / NEW
        scripts = candidate / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "supervise.py").write_text(self.FIRST_SUPERVISOR)
        (scripts / "release.py").write_text(INSTALLER + "# next installer\n")
        installer = self.prefix / "recovery.py"
        with self.published(files=host.inventory(candidate)):
            self.assertEqual(self.outcome(), "updated")
            self.assertEqual(self.active(), NEW)
            self.assertEqual(installer.read_text(), INSTALLER)
            with patch.object(host, "latest_tag", return_value="v2.0.0"):
                self.assertFalse(host.watch(self.prefix)["started"])
            self.assertEqual(installer.read_text(), INSTALLER)
            self.assertEqual(self.outcome(), "current")
        self.assertEqual(installer.read_bytes(), (scripts / "release.py").read_bytes())
        self.assertEqual((self.prefix / "recovery.py.previous").read_text(), INSTALLER)
        self.assertEqual(self.calls(), ["new"])


class Supervisor(unittest.TestCase):
    def test_requires_a_real_pause_flag_and_revision(self):
        for value in (None, {}, {"rev": True, "paused": False}, {"rev": 2, "paused": "no"}):
            with patch.object(supervise, "call", return_value=value), self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "invalid_instance"):
                    supervise.instance("millwright")

    def test_a_controller_that_is_still_starting_is_resumed_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            install, handlers, asked = Path(tmp, "install.json"), [], []
            install.write_text(json.dumps(dict(active="old")))
            instance = dict(rev=1, paused=False)

            def call(exe, op, *a):
                asked.append(op)
                if op == "health":
                    return dict(alerts=[], storage=dict(paused=False))
                if op == "list":
                    return []
                if op == "record":
                    self.assertEqual(a, ("--kind", "system", "--id", "instance"))
                    if instance["paused"] and asked.count("record") < 4:
                        raise subprocess.CalledProcessError(1, "record")
                    return dict(instance)
                self.assertNotEqual(op, "status")
                if op in ("pause", "resume"):
                    instance.update(rev=instance["rev"] + 1, paused=op == "pause")
                return dict(instance=dict(instance), **instance)

            def sleep(seconds):
                install.write_text(json.dumps(dict(active="new")))
                if "resume" in asked or len(asked) > 50:
                    handlers[-1](15, None)
            child = Mock(**{"poll.return_value": None})
            with patch.object(supervise.signal, "signal", side_effect=lambda sig, f: handlers.append(f)), \
                    patch.object(supervise.subprocess, "Popen", return_value=child), \
                    patch.object(supervise, "call", side_effect=call), patch.object(supervise.time, "sleep", sleep):
                supervise.supervise(tmp)
        self.assertEqual((instance["paused"], asked.count("resume")), (False, 1))
        self.assertEqual(asked.count("record"), 4)

    def test_a_refused_rollback_starts_the_release_again_without_exiting(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "install.json").write_text(json.dumps(dict(active="old")))
            Path(tmp, "recovery.py").write_text("import sys\nsys.exit('stale health report')\n")
            handlers, started, slept = [], [], []

            real = subprocess.Popen

            def popen(args, **kw):
                if args[0] == sys.executable:
                    return real(args, **kw)  # The installer, which refuses.
                started.append(args)
                if len(started) > 2:
                    handlers[-1](15, None)
                return Mock(**{"poll.return_value": 1})  # The controller ends at once, so the release counts as failed.
            with patch.object(supervise.signal, "signal", side_effect=lambda sig, f: handlers.append(f)), \
                    patch.object(supervise.subprocess, "Popen", side_effect=popen), \
                    patch.object(supervise.time, "sleep", side_effect=slept.append), patch("sys.stderr"):
                supervise.supervise(tmp)
            self.assertGreaterEqual(len(started), 2)
            self.assertIn(supervise.RETRY, slept)
            marker = json.loads(Path(tmp, ".supervisor.json").read_text())
            self.assertEqual((marker["sha256"], marker["pid"]), (supervise.LOADED, os.getpid()))

    def test_a_starved_host_is_told_apart_from_a_busy_one(self):
        # (seconds, all ticks, stolen ticks, stalled seconds, busy seconds, seconds the service used)
        self.assertTrue(supervise.starved((0, 1000, 0, 0, 0, 0), (20, 2000, 300, 1, 7, 6)))  # 30% stolen by a credit limit
        self.assertTrue(supervise.starved((0, 1000, 0, 0, 0, 0), (20, 2000, 0, 12, 20, 3)))  # others kept tasks waiting
        self.assertFalse(supervise.starved((0, 1000, 0, 0, 0, 0), (20, 2000, 100, 4, 20, 3)))  # busy, but served
        self.assertFalse(supervise.starved((0, 1000, 0, None, 0, 0), (20, 2000, 100, None, 9, 3)))  # no pressure data
        self.assertFalse(supervise.starved(None, (20, 2000, 900, 20, 20, 0)))  # no /proc, as on a Mac
        self.assertFalse(supervise.starved((0, 1000, 0, 0, 0, 0), (20, 1000, 0, 0, 0, 0)))

    def test_a_release_that_uses_up_the_cpu_is_not_excused(self):
        # Tasks waited 60% of the time, but the service itself kept the CPU busy: a spinning release.
        self.assertFalse(supervise.starved((0, 1000, 0, 0, 0, 0), (20, 2000, 0, 12, 20, 15)))
        # Without knowing what the service used, waiting tasks could be its own.
        self.assertFalse(supervise.starved((0, 1000, 0, 0, 0, None), (20, 2000, 0, 12, 20, None)))
        # Time taken from the host is not the service's, whatever it used.
        self.assertTrue(supervise.starved((0, 1000, 0, 0, 0, 0), (20, 2000, 400, 12, 6, 6)))

    def test_reads_what_the_service_used_from_its_cgroup_or_its_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, cgroup = Path(tmp, "proc"), Path(tmp, "cgroup")
            (proc / "7").mkdir(parents=True)
            # utime, stime and the ended children's times, in clock ticks.
            fields = ["S"] + ["0"] * 10 + ["100", "50", "30", "20"] + ["0"] * 5
            (proc / "7/stat").write_text("7 (millwright) " + " ".join(fields) + "\n")
            with patch.object(supervise, "PROC", proc), patch.object(supervise, "CGROUP", cgroup):
                self.assertEqual(supervise.used(7), 200 / os.sysconf("SC_CLK_TCK"))
                (proc / "7/cgroup").write_text("0::/system.slice/millwright.service\n")
                (cgroup / "system.slice/millwright.service").mkdir(parents=True)
                (cgroup / "system.slice/millwright.service/cpu.stat").write_text(
                    "usage_usec 4500000\nuser_usec 4000000\n")
                self.assertEqual(supervise.used(7), 4.5)
                self.assertIsNone(supervise.used(8))

    def checks_before_rollback(self, starved):
        """How many failed health checks the supervisor makes before it rolls back the release."""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "install.json").write_text(json.dumps(dict(active="new")))
            handlers, health, clock = [], [], [0.0]

            def call(exe, op, *a):
                self.assertEqual(op, "health")
                health.append(op)
                raise subprocess.TimeoutExpired("health", 45)

            def tick():
                clock[0] += 30
                return clock[0]

            def rollback(prefix, failed):
                self.assertEqual(failed, "new")
                handlers[-1](15, None)
                return True
            child = Mock(**{"poll.return_value": None})
            with patch.object(supervise.signal, "signal", side_effect=lambda sig, f: handlers.append(f)), \
                    patch.object(supervise.subprocess, "Popen", return_value=child), \
                    patch.object(supervise, "call", side_effect=call), patch.object(supervise.time, "sleep"), \
                    patch.object(supervise.time, "monotonic", tick), patch.object(supervise, "rollback", rollback), \
                    patch.object(supervise, "cpu", return_value=(0, 0, 0, 0)), \
                    patch.object(supervise, "starved", return_value=starved), patch("sys.stderr") as err:
                supervise.supervise(tmp)
            if starved:
                self.assertEqual(host.starvation(Path(tmp))["checks"], supervise.STARVED_CHECKS)
            else:
                self.assertFalse(Path(tmp, supervise.STARVED).exists())
            return len(health), "".join(c.args[0] for c in err.write.call_args_list)

    def test_a_starved_host_does_not_roll_back_a_release_at_once(self):
        self.assertEqual(self.checks_before_rollback(False)[0], 3)
        checks, said = self.checks_before_rollback(True)
        # A broken release on a starved host is still rolled back, only later.
        self.assertEqual(checks, supervise.STARVED_CHECKS + 3)
        self.assertIn("host starved, check not counted: TimeoutExpired", said)

    def test_a_starved_host_is_reported_until_a_check_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            supervise.note_starved(prefix, time.time() - 60, 4)
            seen = host.starvation(prefix)
            self.assertEqual(seen["checks"], 4)
            self.assertLessEqual(seen["since"], seen["last"])
            self.assertIsNone(host.starvation(prefix, recent=-1))  # Long ago, so no longer reported.
            supervise.note_starved(prefix, None, 0)
            self.assertFalse((prefix / supervise.STARVED).exists())
            self.assertIsNone(host.starvation(prefix))
            for damaged in ("[]", "{}", '{"since": "x", "last": 1, "checks": 1}', "{"):
                (prefix / supervise.STARVED).write_text(damaged)
                self.assertIsNone(host.starvation(prefix))

    def test_factory_status_names_a_starved_host(self):
        self.assertTrue(operator.starvation(dict(state="current"))[0])
        self.assertTrue(operator.starvation(dict(state="unsupported"))[0])
        ok, reason, step, owner, state, extra = operator.starvation(
            dict(state="current", starved=dict(since=100, last=200, checks=7)))
        self.assertEqual((ok, reason, owner, state), (False, "host_starved", "agent", "partial"))
        self.assertIn("costs money", step)
        self.assertEqual(extra, dict(starved_since=100, starved_checks=7))

    def test_a_controller_that_ends_is_judged_at_once_on_a_starved_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "install.json").write_text(json.dumps(dict(active="new")))
            handlers, rolled = [], []

            def rollback(prefix, failed):
                rolled.append(failed)
                handlers[-1](15, None)
                return True
            with patch.object(supervise.signal, "signal", side_effect=lambda sig, f: handlers.append(f)), \
                    patch.object(supervise.subprocess, "Popen", return_value=Mock(**{"poll.return_value": 1})), \
                    patch.object(supervise.time, "sleep"), patch.object(supervise, "rollback", rollback), \
                    patch.object(supervise, "starved", return_value=True):
                supervise.supervise(tmp)
        self.assertEqual(rolled, ["new"])

    def test_reads_this_hosts_cpu_where_linux_offers_it(self):
        sample = supervise.cpu()
        if not Path("/proc/stat").exists():
            self.assertIsNone(sample)
        else:
            self.assertGreater(sample[1], 0)
            self.assertGreaterEqual(sample[2], 0)
            self.assertGreaterEqual(sample[4], 0)
            self.assertIsNone(sample[5])
            self.assertGreaterEqual(supervise.cpu(os.getpid())[5], 0)  # What this process's service has used.

    def test_runs_a_new_copy_between_two_controller_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp, "supervise.py")
            copy.write_text("print('placed')\n")
            with patch.object(supervise, "SOURCE", copy):
                self.assertTrue(supervise.renewed())
                copy.write_text("def (:\n")
                self.assertFalse(supervise.renewed())
                copy.write_bytes((ROOT / "scripts/supervise.py").read_bytes())
                self.assertFalse(supervise.renewed())
        self.assertFalse(supervise.RELOAD)  # Imported, as here, it never replaces the process that imported it.

    def test_the_program_runs_its_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix, copy, launcher = Path(tmp), Path(tmp, "supervise.py"), Path(tmp, "launch.py")
            copy.write_bytes((ROOT / "scripts/supervise.py").read_bytes())
            (prefix / "install.json").write_text(json.dumps(dict(active="missing")))
            # The supervisor loads, then the updater places a copy that only reports that it ran.
            launcher.write_text(f"""import importlib.util, pathlib
spec = importlib.util.spec_from_file_location("supervisor", {str(copy)!r})
program = importlib.util.module_from_spec(spec)
spec.loader.exec_module(program)
pathlib.Path({str(copy)!r}).write_text("import pathlib, sys\\npathlib.Path(sys.argv[1], 'replaced').touch()\\n")
program.RELOAD = True
program.supervise({str(prefix)!r})
""")
            subprocess.run([sys.executable, launcher], timeout=30, capture_output=True)
            # It ran the replacement before starting any controller of the release.
            self.assertTrue(Path(tmp, "replaced").exists())


class OperatorFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path, self.config = Path(temp.name) / "forge", dict(provider="aws")
        self.path.mkdir()
        save(self.path / "deployment.json", dict(name="forge", config=sha(encode(self.config)), controller="one",
                                                 instance="i-1"))


class Operator(OperatorFixture):
    def call(self, reported, on=False, off=False, approve=None):
        sent = []

        def ask(c, receipt, action):
            sent.append(action)
            on = action == "on"
            return reported if action == "status" else dict(state="scheduled" if on else "off", enabled=on)
        with patch.object(operator, "ask", side_effect=ask):
            return operator.updates(self.path, self.config, argparse.Namespace(on=on, off=off, approve=approve)), sent

    def test_changes_only_what_was_approved(self):
        current = dict(state="current", latest="2.0.0", enabled=True)
        self.assertEqual(self.call(current)[0]["updates"], current)
        enable, sent = self.call(current, on=True)
        self.assertFalse(sent)
        for consequence in ("15 minutes", "every minute", "reservations", "unconfirmed jobs", "manual rollback"):
            self.assertIn(consequence, enable["proposal"]["effect"])
        self.assertEqual(enable["plan_sha256"], sha(encode(enable["proposal"])))
        preview, sent = self.call(current, off=True)
        self.assertFalse(sent)
        self.assertIn("security fixes", preview["proposal"]["effect"])
        digest = preview["plan_sha256"]
        for wrong in (dict(off=True, approve="0" * 64), dict(on=True, approve=digest), dict(approve=digest)):
            with self.subTest(wrong=wrong), self.assertRaises(Invalid):
                self.call(current, **wrong)
        reply, sent = self.call(current, off=True, approve=digest)
        self.assertEqual((reply["updates"]["enabled"], sent), (False, ["status", "off"]))
        for state, reason in (("missing", "upgrade_factory_first"), ("unsupported", "unsupported_host")):
            with self.subTest(reason=reason), self.assertRaisesRegex(Invalid, reason):
                self.call(dict(state=state), off=True, approve=digest)

    def test_reaches_the_updater_itself(self):
        prefix = self.path / "plat form"
        prefix.mkdir()
        c = dict(provider="ssh", host="alias", home=str(self.path), prefix=str(prefix))
        receipt = dict(config=sha(encode(c)))

        def ssh(c, command):
            return subprocess.check_output(["sh", "-c", command])
        (self.path / "bin").mkdir()
        (self.path / "bin/uname").write_text('#!/bin/sh\necho "$SYSTEM"\n')
        (self.path / "bin/uname").chmod(0o700)
        path = f"{self.path}/bin:" + os.environ["PATH"]
        with patch.object(control, "ssh", side_effect=ssh):
            for system, state in (("Linux x86_64", "missing"), ("Linux aarch64", "unsupported"),
                                  ("Darwin arm64", "unsupported")):
                with patch.dict(os.environ, PATH=path, SYSTEM=system):
                    self.assertEqual(operator.ask(c, receipt, "status"), dict(state=state))
            # A current release on another system answers for itself.
            (prefix / "current/scripts").mkdir(parents=True)
            shutil.copy(ROOT / "scripts/update_host.py", prefix / "current/scripts")
            self.assertEqual(operator.ask(c, receipt, "status"), dict(state="unsupported", enabled=False))
            (prefix / "update.py").write_text("import json, os, sys\n"
                                              "print(json.dumps([sys.argv[1], os.environ['MW_HOME']]))")
            self.assertEqual(operator.ask(c, receipt, "off"), ["off", str(self.path)])
        with patch.object(control.cloud, "remote") as remote:
            operator.ask(self.config, dict(config=sha(encode(self.config))), "status")
        self.assertIn("runuser -u millwright", remote.call_args.args[2])
        self.assertIn("for f in /srv/millwright/platform/update.py ", remote.call_args.args[2])

    def test_status_survives_a_host_that_cannot_say(self):
        save(self.path / "factory.json", self.config)
        data = dict(instance="a" * 32, boot="b", agents={}, projects=[], routes={}, verified_routes=[],
                    autonomous=False, **{k: True for k in ("host", "storage", "service", "worker", "health", "backup")})
        for answer, reason in ((dict(state="missing"), "unsupported_release"), (ValueError("no JSON"), "check_failed"),
                               (Invalid("ssh_operation_failed"), "check_failed")):
            with self.subTest(reason=reason), patch.object(control, "probe", return_value=dict(data)), \
                    patch.object(control.cloud, "snapshots", return_value=True), \
                    patch.object(operator, "ask", side_effect=[answer]):
                row = next(x for x in control.observe(self.path, self.config)["checks"] if x["id"] == "updates")
                self.assertEqual((row["reason"], row["state"]), (reason, "partial"))

    def test_readiness_is_honest_and_off_never_blocks(self):
        def row(state, **values):
            return operator.readiness("forge", dict(values, state=state))
        for state in ("current", "waiting", "draining", "switching", "updated", "scheduled"):
            self.assertTrue(row(state)[0])
        self.assertEqual((row("off")[:2], row("off")[4]), ((False, "turned_off"), "off"))
        self.assertEqual(row("unsupported")[4], "off")
        for ok, reason, step, _, state, _ in (row("missing"), row("stale"), row("stopped"),
                                              row("held", reason="disk_low")):
            self.assertEqual((ok, state), (False, "partial"))
            self.assertTrue(reason and step)
        source = (ROOT / "scripts/update_host.py").read_text()
        reasons = {a or b for a, b in re.findall(r'Held\("([a-z_]+)"\)|reason="([a-z_]+)"', source)}
        self.assertLessEqual(set(operator.HELD), reasons)
        for reason in reasons:
            self.assertTrue(row("held", reason=reason)[2])



class SignedFeed(unittest.TestCase):
    """Real signed feeds and installer transitions, with a small fixture replacing the worker probe."""

    def setUp(self):
        import release
        from installed_release import reviewed_runtime
        self.installer = release
        self.review = reviewed_runtime
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.prefix = self.root / "platform"
        self.prefix.mkdir()
        self.private = self.root / "local.pem"
        self.public = self.root / "trust.pem"
        self.openssl("genpkey", "-algorithm", "ED25519", "-out", self.private)
        self.openssl("pkey", "-in", self.private, "-pubout", "-out", self.public)
        self.policy = dict(signer=release.sha(self.public.read_bytes()), host=release.HOST,
                           family="millwright 1.40", channel="stable")
        self.probe = self.enterContext(patch.object(release, "probe", return_value={"ok": True}))

    def openssl(self, *args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=20)

    def apply(self, action="install", **kw):
        args = argparse.Namespace(action=action, trust=self.public, feed=str(self.root),
                                  channel="stable", stage_only=False, failed=None)
        vars(args).update(kw)
        return self.installer.reconcile(args, self.prefix)

    def feed(self, sequence, *, family="millwright 1.40", source=b"step", dirty=False, windows=False, lanes=False):
        import tarfile
        release = self.installer
        data = {"engine/work.py": source, "scripts/supervise.py": b"watch", "docs/changes": str(sequence).encode(),
                "bin/millwright": b"launcher"}
        if lanes:
            for name in ("core", "lanes", "ops", "backup_snapshot"):
                source_path = "engine/" + name + ".py"
                data[source_path] = (ROOT / source_path).read_bytes()
        if windows:
            for name in ("scripts/release.py", "scripts/update_host.py"):
                data[name] = (ROOT / name).read_bytes()
        files = {k: [release.sha(v), k.startswith("bin/")] for k, v in data.items()}
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            for name, content in data.items():
                member = tarfile.TarInfo(name)
                member.size = len(content)
                member.mode = 0o755 if files[name][1] else 0o644
                tar.addfile(member, io.BytesIO(content))
        digest = release.sha(archive.getvalue())
        (self.root / (digest + ".tar.gz")).write_bytes(archive.getvalue())
        runtime = release.sha(release.encode({k: v for k, v in files.items() if k.startswith(("engine/", "scripts/"))}))
        self.policy.setdefault("approved", {runtime})
        m = dict(sequence=sequence, sha256=digest, files=release.sha(release.encode(files)), host=release.HOST,
                 schema=1, database=[1, 1], dirty=dirty, signer=self.policy["signer"], expires=int(time.time()) + 3600,
                 channel="stable", version=f"{family}.{sequence}")
        manifest = self.root / "stable.json"
        manifest.write_bytes(json.dumps(m, indent=2).encode())
        self.openssl("pkeyutl", "-sign", "-inkey", self.private, "-rawin", "-in", manifest,
                     "-out", self.root / "stable.sig")
        return digest, files


class InstalledRelease(SignedFeed):
    def test_patch_then_offline_rollback_without_changing_review(self):
        old, a = self.feed(1)
        state = self.apply()
        code = self.review(state, a, **self.policy)
        new, b = self.feed(2)
        staged = self.apply(stage_only=True)
        self.assertNotIn(new, staged["attestations"])
        self.assertEqual(self.review(staged, a, **self.policy), code)
        installed = self.apply()
        self.assertEqual(installed["active"], new)
        self.assertEqual(self.review(installed, b, **self.policy), code)
        (self.root / "stable.json").unlink()
        (self.root / "stable.sig").unlink()
        restored = self.apply("rollback")
        self.assertTrue(restored["pinned"])
        self.assertEqual(restored["active"], old)
        self.assertEqual(self.review(restored, a, **self.policy), code)
        with self.assertRaises(ValueError):
            self.review(restored, b, **self.policy)

    def test_signature_and_receipt_are_both_required(self):
        digest, files = self.feed(1)
        state = self.apply()
        receipt = state["attestations"][digest]
        for change in (dict(revoked=[self.policy["signer"]]), dict(switch={}), dict(healthy="stale"),
                       dict(attestations={}), dict(keys={self.policy["signer"]: "wrong"}),
                       dict(attestations={digest: dict(receipt, signature="00" * 64)}),
                       dict(attestations={digest: dict(receipt, manifest="00")}),
                       dict(versions={digest: dict(state["versions"][digest], version="millwright 1.40.3")})):
            with self.assertRaises(ValueError):
                self.review(dict(state, **change), files, **self.policy)
        for change in (dict(approved=set()), dict(host="other"), dict(channel="other"), dict(family="millwright 1.4")):
            with self.assertRaises(ValueError):
                self.review(state, files, **dict(self.policy, **change))
        for name in files:
            for replacement in (["0"*64, files[name][1]], [files[name][0], not files[name][1]]):
                with self.assertRaises(ValueError):
                    self.review(state, {**files, name: replacement}, **self.policy)

    def test_new_behavior_family_and_dirty_build_still_require_review(self):
        self.feed(1)
        self.apply()
        for index, options in enumerate((dict(source=b"changed"), dict(family="millwright 1.41"),
                                         dict(dirty=True)), start=2):
            _, files = self.feed(index, **options)
            state = self.apply()
            with self.assertRaises(ValueError):
                self.review(state, files, **self.policy)

    def test_failed_probe_does_not_attest(self):
        old, files = self.feed(1)
        self.apply()
        new, _ = self.feed(2)
        self.probe.side_effect = [{}, RuntimeError("failed health")]
        with self.assertRaisesRegex(RuntimeError, "failed health"):
            self.apply()
        state = self.apply("status")
        self.assertNotIn(new, state["attestations"])
        self.assertEqual(state["active"], old)
        self.assertIn(self.review(state, files, **self.policy), self.policy["approved"])


if __name__ == "__main__":
    unittest.main()
