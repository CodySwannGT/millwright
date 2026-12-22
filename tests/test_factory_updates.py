import argparse
import hashlib
from http.client import IncompleteRead
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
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


class Host(unittest.TestCase):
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
        env = dict(HOME=str(self.path / "account"), MW_HOME=str(self.path / "home"),
                   PATH=f"{self.path}/bin:/usr/bin:/bin")
        for change in (patch.dict(os.environ, env), patch.object(host.platform, "system", return_value="Linux"),
                       patch.object(host.platform, "machine", return_value="x86_64"),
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
        for mock in (patch.object(host, "ask", side_effect=self.answer), patch.object(host.time, "sleep"),
                     patch.object(host, "serving", side_effect=lambda prefix: self.running or self.active())):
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

    def published(self, name="new", version="2.0.0", sequence=2, change=None, package=None, during=None, **values):
        digest = hashlib.sha256(name.encode()).hexdigest()
        meta = json.dumps(dict(dict(sha256=digest, sequence=sequence, signer=self.signer, expires=time.time() + 999),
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
            self.ask.side_effect = lambda prefix, op, *a, **kw: self.fail_status(op) or real(prefix, op, *a, **kw)
            self.assertEqual((self.outcome(), self.calls()), ("still_paused", []))
            self.ask.side_effect, self.rows["attempt"] = real, []
            self.assertEqual((self.outcome(), self.calls()), ("updated", ["new"]))
        self.assertFalse(self.instance["paused"])

    def fail_status(self, op):
        if op == "status":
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
            self.ask.side_effect = lambda prefix, op, *a, **kw: self.fail_status("status") if op == "pause" else \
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


class Supervisor(unittest.TestCase):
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
                if op == "status" and instance["paused"] and asked.count("status") < 4:
                    raise subprocess.CalledProcessError(1, "status")  # The new controller does not answer yet.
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


class Operator(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path, self.config = Path(temp.name) / "forge", dict(provider="aws")
        self.path.mkdir()
        save(self.path / "deployment.json", dict(name="forge", config=sha(encode(self.config)), controller="one",
                                                 instance="i-1"))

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


if __name__ == "__main__":
    unittest.main()
