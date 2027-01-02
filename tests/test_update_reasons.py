"""An update that is held says why, and a check that was only cut off is repeated."""
from contextlib import closing
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import factory_updates as operator
import release
import update_host as host
from helper import Factory
from test_factory_updates import UpdateFixture

PRIVATE = "PRIVATE-VALUE-17"
RIGHT = [("failed", "static_failure"), ("failed", None), ("passed", None)]
CUT_OFF = [*RIGHT[:2], ("unavailable", "executor_unavailable")]
WRONG = [RIGHT[0], ("passed", None), RIGHT[2]]
RUNNING = ("running", None)
# Answers like a new version of Millwright, and takes the result of each full check from a list.
# It saves its practice answers like the engine. `late` means that it ends with a timeout before it hands them over.
PROGRAM = '''#!{python}
import json, os, sqlite3, sys
from pathlib import Path
op, plan = sys.argv[1], Path({plan!r})
if op == "--version":
    print("millwright {version}")
    raise SystemExit
a, home = json.loads(sys.argv[2]), Path(os.environ["MW_HOME"])
home.mkdir(exist_ok=True)
stage = home / "stage"
if op == "schedule.record": stage.write_text(a["stage"] + " " + a["id"])
ok, reason, message, result = True, "ok", "", dict(uuid="i", instance=dict(uuid="i"), state="idle", head="h")
if op == "health":
    state, job = stage.read_text().split()
    result["alerts"] = [] if state == "empty" else [["missed_or_failed", job]]
if op == "commission":
    first, *rest = json.loads(plan.read_text())
    plan.write_text(json.dumps(rest))
    rows = [dict(state=s, reason=r, message="{private}") for s, r in first["rows"]]
    if first["saved"]:
        with sqlite3.connect(home / "state.db") as db:
            db.executescript(Path({schema!r}).read_text())
            for number, row in enumerate(rows):
                for state in (dict(state="running"), row):
                    db.execute("insert into events(kind,id,data) values('proof',?,?)",
                               (str(number), json.dumps(dict(body=dict(state, id=str(number))))))
    result.update(qualified=True, fingerprint="f", proofs=rows)
    if first["rows"] != {right}: ok, reason, message = False, "qualification_failed", json.dumps(rows)
    if first["late"]: ok, reason, message = False, "operation_failed", "TimeoutExpired"
print(json.dumps(dict(ok=ok, reason=reason, message=message, result=result)))
raise SystemExit(not ok)
'''


def check(rows, *, late=False, saved=True):
    return dict(rows=rows, late=late, saved=saved)


def judged(rows, *, ended):
    """What the installer makes of these saved answers after a timeout. None: nothing was saved."""
    with tempfile.TemporaryDirectory() as home:
        home = Path(home).resolve()
        if rows is not None:
            with closing(sqlite3.connect(home / "state.db")) as db, db:
                db.executescript((ROOT / "engine/schema.sql").read_text())
                db.executemany("insert into events(kind,id,data) values('proof',?,?)", [
                    (str(i), json.dumps(dict(body=dict(id=str(i), state=s, reason=r)))) for i, (s, r) in enumerate(rows)])
        try:
            release.unanswered(home, "no result", ended=ended)
        except release.Held as e:
            return e.cause


class Version(unittest.TestCase):
    """An installation with one small version, and a feed for the next. Each test gets its own copy of the installation."""

    @classmethod
    def setUpClass(cls):
        cls.shared = Path(cls.enterClassContext(tempfile.TemporaryDirectory())).resolve() / PRIVATE
        cls.feed, cls.installed, cls.plan, cls.key, trust = (
            cls.shared / name for name in ("feed", "platform", "plan.json", "key.pem", "trust.pem"))
        cls.feed.mkdir(parents=True)
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", cls.key], check=True, capture_output=True)
        public = subprocess.check_output(["openssl", "pkey", "-in", cls.key, "-pubout"])
        trust.write_bytes(public)
        cls.signer = hashlib.sha256(public).hexdigest()
        cls.f = Factory(cls.shared / "factory")
        cls.first = cls.offer(1)
        subprocess.run([sys.executable, "-IB", ROOT / "scripts/release.py", "install", "--prefix", cls.installed,
                        "--feed", cls.feed, "--trust", trust], check=True, capture_output=True)

    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / PRIVATE
        self.prefix = self.path / "platform"
        shutil.copytree(self.installed, self.prefix, symlinks=True)
        # The address only has to look local. The full check of this small version starts no container.
        self.enterContext(patch.dict(os.environ, DOCKER_HOST="unix:///nowhere/docker.sock"))

    @classmethod
    def offer(cls, sequence, *plan, **change):
        """Publish a signed version. `plan` has the practice answers of each full check, in order."""
        cls.plan.write_text(json.dumps([step if isinstance(step, dict) else check(step) for step in plan]))
        files = {"bin/millwright": PROGRAM.format(python=sys.executable, plan=str(cls.plan), version=sequence,
                                                  private=PRIVATE, right=[list(row) for row in RIGHT],
                                                  schema=str(ROOT / "engine/schema.sql")),
                 "scripts/supervise.py": ""}
        data, rows = io.BytesIO(), {}
        with gzip.GzipFile(fileobj=data, mode="wb", mtime=0) as z, tarfile.open(fileobj=z, mode="w|") as tf:
            for name, text in files.items():
                entry = tarfile.TarInfo(name)
                entry.mode, entry.size = 0o755 if name.startswith("bin/") else 0o644, len(text.encode())
                tf.addfile(entry, io.BytesIO(text.encode()))
                rows[name] = [hashlib.sha256(text.encode()).hexdigest(), name.startswith("bin/")]
        digest = hashlib.sha256(data.getvalue()).hexdigest()
        (cls.feed / (digest + ".tar.gz")).write_bytes(data.getvalue())
        meta = release.encode(dict(dict(
            schema=1, channel="stable", sequence=sequence, host=release.HOST, database=[1, 1], sha256=digest,
            expires=int(time.time()) + 999, version=f"millwright {sequence}", signer=cls.signer,
            files=release.sha(release.encode(rows))), **change))
        (cls.feed / "stable.json").write_bytes(meta)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", cls.key, "-in",
                        cls.feed / "stable.json", "-out", cls.feed / "stable.sig"], check=True, capture_output=True)
        return digest

    def held(self, cause, detail, feed=None, readable=True):
        """The update must be held for this cause, with a next step, and without a path or the program's own text."""
        answer = self.f.rpc(dict(op="update", args=dict(prefix=str(self.prefix), feed=str(feed or self.feed))),
                            expected=False)
        self.assertEqual((answer["ok"], answer["reason"]), (False, "UPDATE_HELD"), answer)
        self.assertEqual(answer["message"], f"{cause}: {detail}")
        self.assertEqual(answer["next"], release.CAUSES[cause])
        self.assertNotIn(PRIVATE, json.dumps(answer))
        if readable:
            state = self.f("platform.status", prefix=str(self.prefix))
        else:
            state = json.loads((self.prefix / "install.json").read_bytes())
        self.assertEqual((state["active"], state["healthy"]), (self.first, self.first))

    def left(self):
        return len(json.loads(self.plan.read_text()))


class Reasons(Version):
    def test_a_missing_feed_is_named(self):
        self.held("feed_unreachable", "stable.json could not be read: FileNotFoundError", self.path / "gone")

    def test_a_damaged_feed_is_named(self):
        digest = self.offer(2, RIGHT)
        (self.feed / (digest + ".tar.gz")).write_bytes(b"bad")
        self.held("feed_invalid", "archive integrity failure")
        (self.feed / "stable.json").write_bytes(b"[]")
        self.held("feed_invalid", "stable.json does not describe a release")

    def test_a_broken_signature_is_named(self):
        self.offer(2, RIGHT)
        meta = json.loads((self.feed / "stable.json").read_bytes())
        (self.feed / "stable.json").write_bytes(release.encode(dict(meta, sequence=3)))
        self.held("bad_signature", "stable.sig does not belong to stable.json")

    def test_an_unknown_signer_is_named(self):
        self.offer(2, RIGHT, signer="d" * 64)
        self.held("untrusted_signer", "untrusted signer")

    def test_an_older_release_is_named(self):
        self.offer(0, RIGHT)
        self.held("older_release", "rollback attempt")

    def test_an_expired_release_and_one_for_another_machine_are_named(self):
        self.offer(2, RIGHT, expires=1)
        self.held("expired_release", "the release is past its date")
        self.offer(2, RIGHT, host="Other-machine")
        self.held("wrong_platform", "the release is for another machine, channel or database")

    def test_a_version_that_does_not_start_is_named(self):
        self.offer(2, RIGHT, version="millwright 9")
        self.held("version_failed", "version mismatch")

    def test_an_installation_that_needs_repair_is_named(self):
        self.offer(2, RIGHT)
        self.prefix.chmod(0o777)
        self.held("installation", "insecure prefix", readable=False)
        self.assertEqual(self.left(), 1)

    def test_one_wrong_practice_answer_refuses_the_version_at_once(self):
        self.offer(2, WRONG, RIGHT)
        self.held("practice_check_failed", "a failing test: expected failed, got passed")
        self.assertEqual(self.left(), 1)

    def test_a_wrong_answer_beside_a_cut_off_one_is_still_wrong(self):
        self.offer(2, [RIGHT[0], ("passed", None), CUT_OFF[2]], RIGHT)
        self.held("practice_check_failed", "a failing test: expected failed, got passed")
        self.assertEqual(self.left(), 1)

    def test_a_wrong_answer_after_a_cut_off_check_refuses_the_version(self):
        self.offer(2, CUT_OFF, WRONG, RIGHT)
        self.held("practice_check_failed", "a failing test: expected failed, got passed")
        self.assertEqual(self.left(), 1)

    def test_a_practice_check_that_was_cut_off_once_lets_the_version_in(self):
        digest = self.offer(2, CUT_OFF, RIGHT)
        state = self.f("update", prefix=str(self.prefix), feed=str(self.feed))
        self.assertEqual((state["active"], state["healthy"], state["previous"]), (digest, digest, self.first))
        self.assertEqual((state["validation"][digest]["tries"], self.left()), (2, 0))

    def test_practice_checks_that_are_always_cut_off_end_after_three(self):
        self.offer(2, *[CUT_OFF] * 3, RIGHT)
        self.held("practice_check_cut_off", "a passing test: expected passed, got unavailable (executor_unavailable) "
                                            "(full checks: 3)")
        self.assertEqual(self.left(), 1)

    def test_a_wrong_answer_before_a_timeout_refuses_the_version(self):
        self.offer(2, check(WRONG, late=True), RIGHT)
        self.held("practice_check_failed", "a failing test: expected failed, got passed")
        self.assertEqual(self.left(), 1)

    def test_a_timeout_after_three_right_answers_is_repeated(self):
        digest = self.offer(2, check(RIGHT, late=True), check(CUT_OFF, late=True), RIGHT)
        state = self.f("update", prefix=str(self.prefix), feed=str(self.feed))
        self.assertEqual((state["active"], state["validation"][digest]["tries"], self.left()), (digest, 3, 0))

    def test_a_timeout_with_an_answer_that_may_be_lost_is_not_repeated(self):
        self.offer(2, check([*RIGHT[:2], RUNNING], late=True), RIGHT)
        self.held("practice_check_unclear", "the practice checks were cut off, and what they had answered is not certain")
        self.assertEqual(self.left(), 1)
        for rows in (None, [], RIGHT[:2], [*RIGHT[:2], RUNNING], [*RIGHT, RIGHT[2]], [*RIGHT, RUNNING]):
            with self.subTest(rows=rows):
                self.assertEqual(judged(rows, ended=True), "practice_check_unclear")


class TimeLimit(Version):
    """The installer stops a new version that gives no answer in time."""

    def stopped(self, op, *plan, before=lambda home: None):
        """Let the version do this step to its end, then take its answer away as if the time were over."""
        digest, reached = self.offer(2, *plan), []
        root = self.shared / digest
        if not root.exists():
            with tarfile.open(self.feed / (digest + ".tar.gz")) as tf:
                tf.extractall(root, filter="data")

        class Late(subprocess.Popen):
            def __init__(self, args, **options):
                self.home = (options.get("env") or {}).get("MW_HOME")
                super().__init__(args, **options)

            def communicate(self, input=None, timeout=None):
                answer = super().communicate(input, 60)
                if self.args[1] != op:
                    return answer
                reached.append(timeout)
                before(Path(self.home))
                raise subprocess.TimeoutExpired(self.args, timeout)
        manifest = json.loads((self.feed / "stable.json").read_bytes())
        with patch.object(release.subprocess, "Popen", Late), self.assertRaises(release.Held) as caught:
            release.probe(root, manifest, commission=True)
        self.assertEqual(reached, [120])
        return caught.exception.cause, str(caught.exception)

    def test_a_wrong_answer_before_the_limit_refuses_the_version(self):
        self.assertEqual(self.stopped("commission", [*WRONG[:2], RUNNING]),
                         ("practice_check_failed", "a failing test: expected failed, got passed"))
        for rows in (WRONG, [*WRONG, RUNNING], [RUNNING, *RIGHT[1:]]):
            with self.subTest(rows=rows):
                self.assertEqual(judged(rows, ended=False), "practice_check_failed")

    def test_a_check_that_was_still_running_at_the_limit_counts_as_cut_off(self):
        self.assertEqual(self.stopped("commission", [*RIGHT[:2], RUNNING]),
                         ("practice_check_cut_off", "the practice checks gave no result in 120 seconds"))
        for rows in ([RUNNING], [RIGHT[0], RUNNING], RIGHT, CUT_OFF):
            with self.subTest(rows=rows):
                self.assertEqual(judged(rows, ended=False), "practice_check_cut_off")

    def test_answers_that_are_not_certain_at_the_limit_are_not_repeated(self):
        unclear = ("practice_check_unclear",
                   "the practice checks gave no result in 120 seconds, and what they had answered is not certain")
        for rows in (None, [], [*RIGHT, RIGHT[2]], [*RIGHT, RUNNING]):
            with self.subTest(rows=rows):
                self.assertEqual(judged(rows, ended=False), unclear[0])

        def saving(home):
            db = sqlite3.connect(home / "state.db", isolation_level=None)
            self.addCleanup(db.close)
            db.execute("BEGIN IMMEDIATE")
        with patch.object(release, "SAVING", 0):
            self.assertEqual(self.stopped("commission", [*RIGHT[:2], RUNNING], before=saving), unclear)

    def test_any_other_step_without_an_answer_refuses_the_version(self):
        for op in ("setup", "status", "schedule.record", "health", "tick", "audit.verify"):
            with self.subTest(op=op):
                self.assertEqual(self.stopped(op, RIGHT), ("version_failed", op + " gave no answer in 120 seconds"))


class Limits(unittest.TestCase):
    def full_checks(self, *ends):
        """How many full checks begin when each of them is cut off after so many seconds on the clock."""
        now, begun = [1000.0], []

        def probe(root, m, commission):
            begun.append(now[0] - 1000)
            now[0] = 1000.0 + ends[len(begun) - 1]
            raise release.Held("practice_check_cut_off", "no answer")
        with (patch.object(release, "probe", probe), patch.object(release, "monotonic", lambda: now[0]),
              patch("sys.stderr"), self.assertRaises(release.Held) as caught):
            release.qualify(Path("version"), {}, Path("prefix"), None)
        self.assertEqual(str(caught.exception), f"no answer (full checks: {len(begun)})")
        return begun

    def test_repeats_add_a_limited_time_to_an_update(self):
        self.assertEqual(self.full_checks(40, 80, 120, 160), [0, 40, 80])
        self.assertEqual(self.full_checks(120, 240, 360), [0, 120])
        self.assertEqual(self.full_checks(release.PATIENCE, 290, 400), [0, release.PATIENCE])
        self.assertEqual(self.full_checks(release.PATIENCE + 1, 290, 400), [0])

    def test_a_closed_update_window_stops_the_repeats(self):
        cut_off = release.Held("practice_check_cut_off", "no answer")
        with (patch.object(release, "probe", side_effect=cut_off) as probe, patch("sys.stderr"),
              patch.object(release, "check_window", side_effect=release.WindowClosed),
              self.assertRaises(release.WindowClosed)):
            release.qualify(Path("version"), {}, Path("prefix"), {})
        self.assertEqual(probe.call_count, 1)


class Practice(unittest.TestCase):
    def cause(self, **answer):
        with self.assertRaises(release.Held) as caught:
            release.practice(dict(ok=False, **answer), Path("/nowhere"))
        self.assertNotIn(PRIVATE, str(caught.exception))
        return caught.exception.cause

    def test_only_an_answer_that_never_came_counts_as_cut_off(self):
        def rows(*rows):
            return json.dumps([dict(state=s, reason=r) for s, r in rows])
        failed, cut = "practice_check_failed", "practice_check_cut_off"
        for message, cause in ((rows(*CUT_OFF), cut), (rows(*[CUT_OFF[2]] * 3), cut), (rows(*RIGHT), failed),
                               (rows(*RIGHT[:2], ("unavailable", "pack_unavailable")), failed),
                               (rows(*RIGHT[:2], ("failed", "executor_failed")), failed),
                               (rows(*RIGHT[:2], ("failed", "executor_unavailable")), failed),
                               (rows(*CUT_OFF[1:]), failed), (rows(*RIGHT[:2], (PRIVATE, PRIVATE)), failed),
                               ("no list " + PRIVATE, failed), (None, failed)):
            with self.subTest(message=message):
                self.assertEqual(self.cause(reason="qualification_failed", message=message), cause)
        self.assertEqual(self.cause(reason="operation_failed", message="TimeoutExpired"), "practice_check_unclear")
        self.assertEqual(self.cause(reason="operation_failed", message="KeyError"), failed)
        self.assertEqual(self.cause(reason=PRIVATE), failed)


class Automatic(UpdateFixture):
    def refuse(self, why):
        """An installer that keeps the running release and gives this answer."""
        text = (self.prefix / "recovery.py").read_text()
        stop = 'if os.environ.get("INSTALL") == "refuse": '
        self.assertEqual(text.count(stop), 1)
        (self.prefix / "recovery.py").write_text(text.replace(stop, stop + f"print({json.dumps(why)!r}); "))
        self.enterContext(patch.dict(os.environ, INSTALL="refuse"))

    def test_a_cut_off_check_gets_a_second_attempt_before_the_daily_one(self):
        why = dict(cause="practice_check_cut_off", detail="a passing test: no answer", next="Check the load.")
        self.refuse(dict(held=why))
        with self.published():
            self.assertEqual([self.outcome() for _ in range(3)], ["release_refused"] * 3)
            self.assertEqual((self.calls(), self.instance["paused"]), (["new"] * 2, False))
            with patch.object(host, "systemctl", return_value="active"):
                row = host.status(self.prefix)
        self.assertEqual((row["state"], row["reason"], row["why"]), ("held", "release_refused", why))
        ready, reason, step, _, _, extra = operator.readiness("site", row)
        self.assertEqual((ready, reason, extra["why"]), (False, "release_refused", why))
        self.assertIn("factory updates site", step)

    def once_a_day(self, why):
        self.refuse(dict(held=why))
        with self.published():
            self.assertEqual([self.outcome() for _ in range(3)], ["release_refused"] * 3)
        self.assertEqual(self.calls(), ["new"])
        self.assertEqual(host.history(self.prefix)["refused"]["why"], why)

    def test_a_wrong_answer_is_tried_once_a_day_and_says_why(self):
        self.once_a_day(dict(cause="practice_check_failed", detail="a failing test: expected failed, got passed",
                             next="Wait."))

    def test_answers_that_are_not_certain_are_tried_once_a_day(self):
        self.once_a_day(dict(cause="practice_check_unclear", detail="cut off", next="Check the load."))

    def test_an_installer_without_a_reason_works_as_before(self):
        self.refuse("no reason")
        with self.published():
            self.assertEqual([self.outcome() for _ in range(3)], ["release_refused"] * 3)
        self.assertEqual(self.calls(), ["new"])
        self.assertNotIn("why", host.history(self.prefix)["refused"])


if __name__ == "__main__":
    unittest.main()
