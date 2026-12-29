"""A priority job and an automatic update on the same local filesystem."""
import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_factory_updates as fixtures
from factory_common import Invalid, save
import factory_updates as operator
import priority_job as jobs
import update_host as host

SUNDAY = int(datetime(2024, 1, 7, tzinfo=timezone.utc).timestamp())
DAY = 86400
NOON = SUNDAY + 43200
BACKUP = dict(name="backup", days=list(range(1, 8)), times=["00:00", "12:00"], lead_seconds=300)
DRILL = dict(name="drill", days=[7], times=["04:00"], lead_seconds=900)
PROOF = "c" * 64


class Schedule(unittest.TestCase):
    def setUp(self):
        self.prefix = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        version = self.prefix / "versions" / fixtures.OLD
        version.mkdir(parents=True)
        (self.prefix / "current").symlink_to(version)
        save(self.prefix / "install.json", dict(active=fixtures.OLD, healthy=fixtures.OLD))
        self.service = self.enterContext(patch.object(host, "serving", return_value=fixtures.OLD))
        self.now = NOON + 40
        self.clock = SimpleNamespace(time=lambda: self.now)
        for module in (host, jobs):
            self.enterContext(patch.object(module, "time", self.clock))

    def finish(self, due, name="backup", receipt=PROOF):
        with jobs.priority_job(self.prefix, name, due) as confirm:
            confirm(receipt)

    def check(self):
        with host.Windows(self.prefix) as check:
            check.check()
            return check.deadline

    def blocked(self, reason):
        with self.assertRaises(host.Deferred) as error:
            self.check()
        self.assertEqual(error.exception.detail["reason"], reason)

    def test_utc_slot_boundaries_midnight_and_week_wrap(self):
        self.assertEqual(host.slots(BACKUP, SUNDAY - 1), (SUNDAY - 43200, SUNDAY - 300))
        self.assertEqual(host.slots(BACKUP, SUNDAY), (SUNDAY, NOON - 300))
        drill = SUNDAY + 14400
        self.assertEqual(host.slots(DRILL, drill - 1), (drill - 7 * DAY, drill - 900))
        self.assertEqual(host.slots(DRILL, drill), (drill, drill + 7 * DAY - 900))
        monday = dict(DRILL, days=[1], times=["00:05"])
        self.assertEqual(host.slots(monday, SUNDAY)[1], SUNDAY + DAY - 600)
        self.assertEqual(host.slots(dict(BACKUP, lead_seconds=0), NOON - 1)[1], NOON)

    def test_schedule_never_accepts_paths_commands_duplicates_or_ambiguous_units(self):
        self.assertIsNone(self.check())
        for value in (None, {}, True, [True], [BACKUP, BACKUP], [BACKUP] * 17,
                      *([dict(BACKUP, **change)] for change in (
                          dict(name=".."), dict(name="a/b"), dict(journal="/tmp/data"), dict(command="true"),
                          dict(times=[]), dict(times=["00:00", "00:00"]), dict(times=["12:00", "11:00"]),
                          dict(times=["0:00"]), dict(times=["24:00"]), dict(times=["13:60"]),
                          dict(days=[0]), dict(days=[1, True]), dict(days=[8]), dict(days=[2, 1]),
                          dict(lead_seconds=True), dict(lead_seconds=-1), dict(lead_seconds=DAY)))):
            with self.subTest(value=value), self.assertRaises(ValueError):
                host.configure_windows(self.prefix, None, value)
        self.assertEqual(host.windows(self.prefix), dict(jobs=[], revision=None))

    def test_durable_outcome_required_even_if_quiet_and_a_later_job_runs(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        self.blocked("missing")
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            with jobs.priority_job(self.prefix, "backup", NOON):
                self.blocked("busy")
        self.blocked("pending")
        started = self.now
        with self.assertRaises(ValueError):
            self.finish(NOON)
        self.now += 43200
        self.finish(NOON + 43200)
        self.blocked("pending")
        with self.assertRaises(ValueError):
            jobs.reconcile(self.prefix, "backup", NOON, started + 1, PROOF)
        self.blocked("pending")
        jobs.reconcile(self.prefix, "backup", NOON, started, "d" * 64)
        self.assertEqual(self.check(), NOON + DAY - 300)
        with self.assertRaises(ValueError):
            self.finish(NOON + 43200)

    def test_an_older_pending_slot_stays_visible_during_the_next_lead_and_after_completion(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            with jobs.priority_job(self.prefix, "backup", NOON):
                pass

        def pending():
            with self.assertRaises(host.Deferred) as failed:
                self.check()
            self.assertEqual(failed.exception.detail, dict(reason="pending", job="backup", due=NOON))

        self.now = NOON + 43200 - 300
        pending()
        self.now += 300
        with jobs.priority_job(self.prefix, "backup", NOON + 43200) as done:
            pending()
            done(PROOF)
        pending()
        jobs.reconcile(self.prefix, "backup", NOON, NOON + 40, PROOF)
        self.check()

    def test_unreadable_pending_name_cannot_be_treated_as_ordinary_activity(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        with jobs.priority_job(self.prefix, "backup", NOON) as done:
            damage = self.prefix / "priority/backup/pending-unknown"
            damage.touch()
            self.blocked("unreadable")
            damage.unlink()
            self.blocked("busy")
            done(PROOF)
        self.check()

    def test_newer_success_cannot_erase_the_identity_of_an_interrupted_confirmation(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        directory = self.prefix / "priority/backup"
        pending = directory / f"pending-{NOON}"
        original = Path.unlink

        def cut(path, *args, **kwargs):
            if path == pending:
                raise InterruptedError("after durable confirmation")
            return original(path, *args, **kwargs)

        started = self.now
        with patch.object(Path, "unlink", cut), self.assertRaises(InterruptedError):
            self.finish(NOON)
        self.blocked("pending")
        self.now += 43200
        self.finish(NOON + 43200, receipt="b" * 64)
        with self.assertRaisesRegex(ValueError, "completion changed"):
            jobs.reconcile(self.prefix, "backup", NOON, started, "a" * 64)
        self.blocked("pending")
        self.assertEqual(jobs.read(pending)["receipt"], PROOF)
        jobs.reconcile(self.prefix, "backup", NOON, started, PROOF)
        self.assertEqual(jobs.read(directory / "last.json")["receipt"], "b" * 64)
        self.check()

    def test_replayed_configuration_and_journal_creation_flush_directory_entries(self):
        synced = []
        sync = os.fsync

        def observe(fd):
            for path in (self.prefix, self.prefix / "priority", self.prefix / "priority/backup"):
                if path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
                    synced.append(path.name)
            sync(fd)

        with patch.object(os, "fsync", observe):
            for _ in range(2):
                synced.clear()
                host.configure_windows(self.prefix, None, [BACKUP])
                self.assertEqual(synced[-2:], ["priority", self.prefix.name])
            synced.clear()
            with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
                self.assertEqual(synced[:2], ["priority", "backup"])
                confirm(PROOF)
            self.assertEqual(synced[-1], "backup")

    def test_changing_reservations_excludes_installers_and_running_jobs(self):
        with (self.prefix / ".lock").open("a") as installer:
            fcntl.flock(installer, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                host.configure_windows(self.prefix, None, [BACKUP])
        policy = host.configure_windows(self.prefix, None, [BACKUP])
        with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
            with self.assertRaises(BlockingIOError):
                host.configure_windows(self.prefix, policy["revision"], [])
            confirm(PROOF)
        self.assertEqual(host.configure_windows(self.prefix, policy["revision"], [])["jobs"], [])

    def test_installer_keeps_the_update_lock_even_before_first_reservation(self):
        case = fixtures.Host()
        self.addCleanup(case.doCleanups)
        case.setUp()
        passed = []
        run = subprocess.run

        def intercept(args, **kwargs):
            if "install" in args:
                self.assertNotIn("--window", args)
                lock, = kwargs["pass_fds"]
                self.assertTrue(os.path.samestat(os.fstat(lock), (case.prefix / ".updates.lock").stat()))
                passed.append(os.dup(lock))
                self.addCleanup(os.close, passed[-1])
            return run(args, **kwargs)

        with case.published(), patch.object(subprocess, "run", intercept):
            self.assertEqual(case.outcome(), "updated")
        self.assertEqual(len(passed), 1)
        with self.assertRaises(BlockingIOError):
            host.configure_windows(case.prefix, None, [BACKUP])
        fcntl.flock(passed[0], fcntl.LOCK_UN)
        self.assertEqual(host.configure_windows(case.prefix, None, [BACKUP])["jobs"], [BACKUP])

    def test_no_work_with_an_unknown_controller_and_no_success_when_it_disappears(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        self.service.return_value = None
        with self.assertRaisesRegex(ValueError, "has not settled"):
            with jobs.priority_job(self.prefix, "backup", NOON):
                self.fail("no serving digest")
        self.service.return_value = fixtures.OLD
        with self.assertRaisesRegex(ValueError, "has not settled"):
            with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
                self.service.return_value = None
                confirm(PROOF)
        self.blocked("pending")

    def test_reservation_never_expires_into_an_implicit_success(self):
        host.configure_windows(self.prefix, None, [DRILL, BACKUP])
        self.now = NOON - 301
        self.finish(SUNDAY)
        self.blocked("missing")
        self.finish(SUNDAY + 14400, "drill")
        self.assertEqual(self.check(), NOON - 300)
        self.now += 1
        self.blocked("reserved")
        self.now = NOON + 7200
        self.blocked("unconfirmed")
        self.finish(NOON)
        self.assertEqual(self.check(), SUNDAY + DAY - 300)

    def test_rejects_future_duplicate_unverified_and_interrupted_results(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        with self.assertRaises(ValueError):
            self.finish(SUNDAY + DAY)
        for case in ("wrong", "twice", "interrupted"):
            due = self.now - 40
            with self.subTest(case=case), self.assertRaises(ValueError):
                with jobs.priority_job(self.prefix, "backup", due) as confirm:
                    confirm("unverified" if case == "wrong" else PROOF)
                    if case == "twice":
                        confirm(PROOF)
                    if case == "interrupted":
                        raise ValueError("lost after readback")
            self.blocked("pending")
            jobs.reconcile(self.prefix, "backup", due, self.now, PROOF)
            self.check()
            self.now += 43200

    def test_inconsistent_unsafe_and_lost_journals_block_updates(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        self.finish(NOON)
        folder = self.prefix / "priority"
        path = folder / "backup/last.json"
        row = json.loads(path.read_bytes())
        for change in (dict(name="other"), dict(due=NOON - 60), dict(started=NOON - 1),
                       dict(finished=self.now + 1), dict(started=True), dict(finished=NOON),
                       dict(receipt="a" * 63), dict(receipt=0), dict(extra=1)):
            with self.subTest(change=change):
                save(path, dict(row, **change))
                self.blocked("unconfirmed")
        save(path, row)
        path.chmod(0o666)
        self.blocked("unreadable")
        path.chmod(0o600)
        other = self.prefix / "copy"
        os.link(path, other)
        self.blocked("unreadable")
        path.unlink()
        path.symlink_to(other)
        self.blocked("unreadable")
        path.unlink()
        other.rename(path)
        with host.Windows(self.prefix) as checking:
            checking.check()
            path.parent.rename(folder / "moved")
            shutil.copytree(folder / "moved", path.parent)
            with self.assertRaisesRegex(host.Deferred, "journal_changed"):
                checking.check()
        (folder / "windows.json").write_text("{}")
        self.blocked("unreadable")
        (folder / "windows.json").unlink()
        self.blocked("missing")
        folder.rename(self.prefix / "gone")
        self.blocked("unreadable")

    def test_shared_lock_handed_to_installer_survives_parent_exit(self):
        host.configure_windows(self.prefix, None, [BACKUP])
        self.finish(NOON)
        with host.Windows(self.prefix) as checking:
            options, fds = checking.installer()
            self.assertEqual(json.loads(options[1])["before"], SUNDAY + DAY - 300)
            child = self.enterContext(subprocess.Popen(
                [sys.executable, "-IB", "-c", "import sys;print('ready',flush=True);sys.stdin.read(1)"],
                pass_fds=fds, stdin=subprocess.PIPE, stdout=subprocess.PIPE))
            self.assertEqual(child.stdout.readline(), b"ready\n")
        path = self.prefix / "priority/backup"
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        with self.assertRaises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        child.communicate(b"x", timeout=10)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_preview_is_scoped_serial_retryable_and_reversible(self):
        case = fixtures.Operator()
        self.addCleanup(case.doCleanups)
        case.setUp()
        file = self.prefix / "jobs.json"
        save(file, [BACKUP])
        args = argparse.Namespace(on=False, off=False, windows=file, approve=None)
        actions = []

        def ask(c, receipt, command):
            actions.append(command.split()[0])
            with patch.object(host, "find", return_value=self.prefix), patch.object(sys, "argv", ["f", *command.split()]):
                return host.main(actions[-1])

        def request():
            return operator.updates(case.path, case.config, args)

        self.enterContext(patch.object(operator, "ask", side_effect=ask))
        save(self.prefix / "updates.json", dict(enabled=False))
        save(self.prefix / "install.json", dict(pinned=True))
        args.approve = request()["plan_sha256"]
        self.assertEqual(actions, ["windows"])
        save(file, [DRILL])
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            request()
        save(file, [BACKUP])
        with (self.prefix / ".updates.lock").open("a") as file_lock:
            fcntl.flock(file_lock, fcntl.LOCK_EX)
            with self.assertRaises(BlockingIOError):
                request()
        applied = request()
        self.assertEqual(request(), applied)  # Lost reply.
        self.assertEqual(actions.count("set-windows"), 3)  # Busy, applied, then an idempotent sync.
        self.assertEqual(applied["windows"]["jobs"], [BACKUP])
        old = args.approve
        save(file, [])
        args.approve = None
        args.approve = request()["plan_sha256"]
        self.assertEqual(request()["windows"]["jobs"], [])
        args.approve = old
        save(file, [BACKUP])
        with self.assertRaisesRegex(Invalid, "approval_mismatch"):
            request()
        self.assertEqual(host.settings(self.prefix), dict(enabled=False))
        self.assertEqual(host.load(self.prefix / "install.json", {}), dict(pinned=True))

    def test_old_updater_does_not_receive_the_new_action(self):
        c = dict(provider="ssh", host="alias", home=str(self.prefix), prefix=str(self.prefix))
        receipt = dict(config=fixtures.sha(fixtures.encode(c)))
        (self.prefix / "update.py").write_text("raise AssertionError('old updater called')\n")
        with patch.object(fixtures.control, "ssh", side_effect=lambda c, cmd: subprocess.check_output(["sh", "-c", cmd])):
            for action in ("windows", "set-windows 00"):
                self.assertEqual(operator.ask(c, receipt, action), dict(state="missing"))


class Activation(unittest.TestCase):
    """Run the real installer on a signed feed with a clocked candidate probe."""
    def setUp(self):
        self.case = fixtures.InstalledRelease()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.release, self.prefix = self.case.installer, self.case.prefix
        self.old, self.files = self.case.feed(1, windows=True)
        self.case.apply()
        self.enterContext(patch.object(host, "serving", return_value=self.old))
        self.new, _ = self.case.feed(2, windows=True)
        self.now = NOON - 301
        clock = SimpleNamespace(time=lambda: self.now)
        for module in (jobs, host, self.release):
            self.enterContext(patch.object(module, "time", clock))
        host.configure_windows(self.prefix, None, [BACKUP])
        with jobs.priority_job(self.prefix, "backup", SUNDAY) as confirm:
            confirm(PROOF)
        self.guard = self.enterContext(host.Windows(self.prefix))
        self.options, self.fds = self.guard.installer()
        self.window = json.loads(self.options[1])

    def assert_staged(self):
        state = host.load(self.prefix / "install.json", {})
        self.assertEqual([state[k] for k in ("active", "healthy", "validated")], [self.old] * 3)
        self.assertEqual((state["desired"], state["installed"], state["sequence"]), (self.new, self.new, 2))
        self.assertNotIn("switch", state)
        for key in ("attestations", "validation", "versions"):
            self.assertNotIn(self.new, state[key])
        self.assertEqual((self.prefix / "current").resolve().name, self.old)
        self.case.review(state, self.files, **self.case.policy)

    def test_crossing_the_lead_during_qualification_cannot_switch(self):
        def slow(*a, **kw):
            self.now += 1
            return dict(ok=True)
        self.case.probe.side_effect = slow
        with self.assertRaises(self.release.WindowClosed):
            self.case.apply(window=self.window)
        self.assert_staged()

    def test_automatic_installation_cannot_silently_drop_reservations(self):
        self.new, _ = self.case.feed(2, windows=False)
        with self.assertRaisesRegex(RuntimeError, "lacks update window support"):
            self.case.apply(window=self.window)
        self.assert_staged()

    def test_crossing_the_lead_while_recording_intent_withdraws_it(self):
        write = self.release.atomic

        def slow(path, data):
            write(path, data)
            if path.name == "install.json" and "switch" in json.loads(data):
                self.now += 1
        with patch.object(self.release, "atomic", slow), self.assertRaises(self.release.WindowClosed):
            self.case.apply(window=self.window)
        self.assert_staged()
        self.guard.close()
        self.now = NOON + 600
        with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
            confirm(PROOF)
        with host.Windows(self.prefix) as guard:
            options, _ = guard.installer()
            self.assertEqual(self.case.apply(window=json.loads(options[1]))["healthy"], self.new)
        # Supervised recovery never needs an admission from the schedule.
        self.now = SUNDAY + DAY - 1
        self.assertEqual(self.case.apply("rollback", failed=self.new)["active"], self.old)

    def test_installer_process_inherits_the_lock_and_reports_a_known_deferral(self):
        result = subprocess.run([sys.executable, "-IB", self.release.__file__, "install", "--prefix", self.prefix,
                                 "--feed", self.case.root, *self.options], capture_output=True, timeout=20,
                                pass_fds=self.fds)
        self.assertEqual((result.returncode, result.stdout), (75, b"window closed\n"), result.stderr)
        self.assert_staged()

    def test_replaced_receipt_policy_or_operator_withdrawal_stops_admission(self):
        receipt = self.prefix / "priority/backup/last.json"
        prior = receipt.read_bytes()
        receipt.write_bytes(prior + b"\n")
        with self.assertRaisesRegex(RuntimeError, "journal changed"):
            self.case.apply(window=self.window)
        self.assert_staged()
        receipt.write_bytes(prior)
        save(self.prefix / "updates.json", dict(enabled=False))
        with self.assertRaises(self.release.WindowClosed):
            self.case.apply(window=self.window)
        self.assert_staged()
        save(self.prefix / "updates.json", dict(enabled=True))
        policy = host.windows(self.prefix)
        host.configure_windows(self.prefix, policy["revision"], [DRILL])
        with self.assertRaisesRegex(RuntimeError, "window changed"):
            self.case.apply(window=self.window)
        self.assert_staged()


class Updater(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.Host()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.prefix = self.case.prefix
        (self.prefix / "current").symlink_to(self.prefix / "versions" / fixtures.OLD)
        self.now = NOON - 301
        host.time.time = lambda: self.now
        self.enterContext(patch.object(jobs, "time", host.time))
        self.policy = host.configure_windows(self.prefix, None, [BACKUP])
        with jobs.priority_job(self.prefix, "backup", SUNDAY) as confirm:
            confirm(PROOF)
        # The ordinary installer stand-in also checks the updater handed it the live lock.
        code = fixtures.INSTALLER.replace("state.update(previous=", """
# millwright-update-windows-v1
def check_window(prefix, window):
    [(fd, _)] = window["locks"]
    assert os.path.samestat(os.fstat(fd), (prefix / "priority/backup").stat())
check_window(prefix, json.loads(sys.argv[sys.argv.index("--window") + 1]))
if os.environ.get("INSTALL") in ("closed", "uncertain", "changed"):
    state.update(desired=m["sha256"], installed=m["sha256"])
    (prefix / "install.json").write_text(json.dumps(state))
    if os.environ["INSTALL"] == "changed":
        (prefix / "current").unlink()
    if os.environ["INSTALL"] != "uncertain":
        print("window closed")
    sys.exit(75)
state.update(previous=""")
        code += """
new = prefix / "versions" / state["active"]
new.mkdir(exist_ok=True)
(prefix / "next").symlink_to(new)
os.replace(prefix / "next", prefix / "current")
"""
        (self.prefix / "recovery.py").write_text(code)
        self.enterContext(patch.object(host, "latest_tag", return_value="v2.0.0"))
        self.assertTrue(host.ensure(self.prefix))
        os.utime(self.prefix / "update.py", (self.now, self.now))

    def watch(self):
        return host.watch(self.prefix)["started"]

    def test_first_look_stays_light_until_late_completion_and_then_installs(self):
        self.now += 1
        self.assertFalse(self.watch())
        self.assertEqual(host.status(self.prefix)["state"], "waiting")
        self.assertEqual(host.status(self.prefix)["deferred"]["reason"], "reserved")
        self.now = NOON + 301
        self.assertFalse(self.watch())
        self.assertEqual(host.status(self.prefix)["state"], "held")
        self.assertEqual(host.status(self.prefix)["deferred"]["reason"], "unconfirmed")
        with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
            self.assertFalse(self.watch())
            self.assertEqual(host.status(self.prefix)["deferred"]["reason"], "busy")
            confirm(PROOF)
        self.assertEqual((self.case.trace, self.case.calls()), ([], []))
        self.assertTrue(self.watch())
        with self.case.published():
            self.assertEqual(self.case.outcome(), "updated")
        row = host.status(self.prefix)
        self.assertEqual((row["state"], row["activation"]["serving"]), ("updated", fixtures.NEW))
        self.assertEqual(self.case.trace, ["pause", "resume"])
        self.assertFalse(self.watch())

    def test_download_hits_reservation_rechecks_same_release_but_keeps_a_rollback(self):
        def slow():
            self.now += 1
        with self.case.published(during=slow):
            self.assertEqual(self.case.outcome(), "update_window")
        self.assertEqual(self.case.trace, [])
        seen = host.history(self.prefix)
        self.assertEqual(seen["latest"], "2.0.0")
        self.assertNotIn("checked", seen)
        self.assertFalse(self.watch())
        self.now = NOON + 60
        with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
            confirm(PROOF)
        with patch.object(host, "checking", return_value=True):
            self.assertFalse(self.watch())
        with patch.object(host, "systemctl", return_value=None):
            self.assertFalse(self.watch())
        self.assertEqual([self.watch() for _ in range(3)], [True, True, False])
        self.case.install(pinned=True, previous=fixtures.NEXT)
        with self.case.published():
            self.assertEqual(self.case.outcome(), "pinned_by_rollback")
        self.assertFalse(self.watch())
        self.assertNotIn("deferred", host.status(self.prefix))
        self.assertEqual(self.case.calls(), [])

    def test_late_drain_returns_only_the_updaters_pause(self):
        def slow(*a):
            self.now += 1
            return True
        with self.case.published(), patch.object(host, "quiet", slow):
            self.assertEqual(self.case.outcome(), "update_window")
            self.assertEqual(self.case.trace, ["pause", "resume"])
            self.assertNotIn("paused", host.history(self.prefix))
            self.case.instance.update(paused=True)
            self.now -= 1
            self.assertEqual(self.case.outcome(), "update_window")
        self.assertEqual(self.case.trace, ["pause", "resume"])
        self.assertEqual(self.case.calls(), [])
        self.assertTrue(self.case.instance["paused"])

    def test_only_confirmed_no_switch_returns_the_attempt(self):
        with self.case.published(), patch.dict(os.environ, INSTALL="closed"):
            self.assertEqual(self.case.outcome(), "update_window")
        self.assertNotIn("refused", host.history(self.prefix))
        self.assertFalse(self.case.instance["paused"])
        with self.case.published(), patch.dict(os.environ, INSTALL="uncertain"):
            self.assertEqual(self.case.outcome(), "release_refused")
        with self.case.published():
            self.assertEqual(self.case.outcome(), "release_refused")
        self.assertEqual(self.case.calls(), ["new", "new"])
        self.assertFalse(self.watch())

    def test_no_install_on_legacy_installer_and_no_opt_in_from_a_window_change(self):
        (self.prefix / "recovery.py").write_text(fixtures.INSTALLER)
        with self.case.published():
            self.assertEqual(self.case.outcome(), "programs_edited")
        self.assertFalse(self.case.instance["paused"])
        host.choose(self.prefix, False)
        self.now = NOON + 1
        host.configure_windows(self.prefix, self.policy["revision"], [DRILL])
        self.assertFalse(self.watch())
        self.assertEqual(self.case.outcome(), "off")
        self.assertEqual(self.case.calls(), [])

    def test_a_closed_message_without_an_intact_active_link_still_counts(self):
        with self.case.published(), patch.dict(os.environ, INSTALL="changed"):
            self.assertEqual(self.case.outcome(), "release_refused")
        self.assertEqual(host.history(self.prefix)["refused"]["tries"], 2)

    def test_status_shows_a_later_interrupted_job_even_after_a_full_check_deferred(self):
        self.now = NOON - 300
        self.assertEqual(self.case.outcome(), "update_window")
        self.assertEqual(host.status(self.prefix)["state"], "waiting")
        self.now = NOON + 9
        self.assertEqual(host.status(self.prefix)["state"], "held")  # The reservation expired.

        def report(reason, state):
            self.assertFalse(self.watch())
            row = host.status(self.prefix)
            self.assertEqual((row["deferred"]["reason"], row["state"]), (reason, state))
            self.assertEqual(operator.readiness("trial", row)[0], state == "waiting")

        report("unconfirmed", "held")
        self.now += 75
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            with jobs.priority_job(self.prefix, "backup", NOON):
                report("busy", "waiting")
        self.now += 75
        report("pending", "held")

    def test_a_reservation_or_active_backup_cannot_hide_a_different_interrupted_job(self):
        due = SUNDAY + 14400
        self.policy = host.configure_windows(self.prefix, self.policy["revision"], [DRILL, BACKUP])
        started = self.now
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            with jobs.priority_job(self.prefix, "drill", due):
                pass

        def check():
            self.assertFalse(self.watch())
            row = host.status(self.prefix)
            self.assertEqual(row["state"], "held")
            self.assertFalse(operator.readiness("trial", row)[0])
            self.assertEqual(row["deferred"], dict(reason="pending", job="drill", due=due,
                                                   at=self.now, observed=self.now))

        self.now = NOON - 300
        for policy in ([DRILL, BACKUP], [BACKUP, DRILL]):
            self.policy = host.configure_windows(self.prefix, self.policy["revision"], policy)
            check()
        self.now = NOON
        with jobs.priority_job(self.prefix, "backup", NOON) as done:
            check()
            done(PROOF)
        jobs.reconcile(self.prefix, "drill", due, started, PROOF)
        self.assertTrue(self.watch())
        self.assertEqual(self.case.calls(), [])

    def test_local_readiness_is_independent_of_discovery_and_preserves_the_last_attempt(self):
        self.now = NOON + 50
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            with jobs.priority_job(self.prefix, "backup", NOON):
                self.assertEqual(self.case.outcome(), "update_window")
        # The lock was released in the same second as the full check. Its pending start still matters.
        row = host.status(self.prefix)
        self.assertEqual((row["deferred"]["reason"], row["deferred"]["at"]), ("pending", None))
        self.assertFalse(self.watch())
        observed = self.now
        for failure in (patch.object(host, "latest_tag", side_effect=OSError("down")),
                        patch.object(host, "checking", return_value=True)):
            self.now += 75
            with failure:
                self.assertFalse(self.watch())
            row = host.status(self.prefix)
            self.assertEqual(row["deferred"], dict(at=observed, observed=self.now, reason="pending",
                                                   job="backup", due=NOON))
            self.assertFalse(operator.readiness("trial", row)[0])
        for state in ("held", "stale", "stopped", "switching"):
            row = dict(enabled=True, windows=self.policy, state=state, reason="earlier")
            host.report_deferral(self.prefix, row, dict(checked=self.now), dict(deferred=dict(at=observed)))
            self.assertEqual((row["state"], row["reason"], row["deferred"]["at"]), (state, "earlier", None))

    def test_change_to_the_active_link_is_not_proof_of_a_completed_switch(self):
        self.case.running = fixtures.OLD

        def sleep(seconds):
            self.now += seconds

        with self.case.published(), patch.object(host.time, "monotonic", lambda: self.now), \
                patch.object(host.time, "sleep", sleep):
            self.assertEqual(self.case.outcome(), "switching")
        self.assertEqual(self.case.active(), fixtures.NEW)
        self.assertGreaterEqual(self.now, NOON)
        with self.assertRaisesRegex(ValueError, "has not settled"):
            with jobs.priority_job(self.prefix, "backup", NOON):
                self.fail("old controller still serving")
        self.case.running = fixtures.NEW
        with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
            confirm(PROOF)

    def defer_second_worker(self):
        self.case.rows["worker"] = [dict(id=w, enabled=True, qualified=True, fingerprint=fixtures.OLD)
                                    for w in ("one", "two")]
        commission = self.case.commission

        def slow(name):
            self.now += 1
            return commission(name)

        with self.case.published(), patch.object(self.case, "commission", slow):
            self.assertEqual(self.case.outcome(), "update_window")
        self.assertEqual(self.case.active(), fixtures.NEW)
        self.assertEqual(self.case.trace, ["pause", "resume", "commission one"])
        self.assertEqual(list(host.history(self.prefix)["qualify"]["workers"]), ["two"])
        self.now = NOON + 600

    def test_off_still_honors_the_reservation_before_finishing_owed_worker_checks(self):
        self.defer_second_worker()
        with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
            host.choose(self.prefix, False)
            self.assertEqual(self.case.outcome(), "update_window")
            self.assertEqual(list(host.history(self.prefix)["qualify"]["workers"]), ["two"])
            self.assertEqual(self.case.trace[3:], [])
            confirm(PROOF)
        self.assertEqual(self.case.outcome(), "off")
        self.assertEqual(self.case.trace[3:], ["commission two"])
        self.assertNotIn("qualify", host.history(self.prefix))

    def test_worker_checks_stop_at_the_lead_and_resume_only_the_remaining_work(self):
        self.defer_second_worker()
        with jobs.priority_job(self.prefix, "backup", NOON) as confirm:
            confirm(PROOF)
        self.assertTrue(self.watch())
        with self.case.published():
            self.assertEqual(self.case.outcome(), "current")
        self.assertEqual(self.case.trace[3:], ["commission two"])
        self.assertEqual(self.case.calls(), ["new"])
        self.assertNotIn("qualify", host.history(self.prefix))
