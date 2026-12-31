"""Read back a restore after a lost acknowledgement (#265). Synthetic disposable homes and keys only."""

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helper import ROOT, Factory

# Stop the owner RPC at a chosen point. No cleanup handlers run after the stop.
STOP = """
import os, runpy, signal, sys
engine, authority, when, script = sys.argv[1:]
sys.path.insert(0, engine)
import ops_writer
replace = os.replace
def stop(*a, **kw):
    os.kill(os.getpid(), signal.SIGKILL)
def interrupted(src, dst, *a, **kw):
    if os.fspath(dst) != authority:
        return replace(src, dst, *a, **kw)
    if when == "published":
        replace(src, dst, *a, **kw)
    stop()
if when == "committed":
    # The restored database is committed. The writer transfer has not begun.
    ops_writer.transfer = stop
else:
    os.replace = interrupted
runpy.run_path(script, run_name="__main__")
"""


def table(home, sql):
    db = sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def store_reply(home, key, reply):
    """Write a ledger reply directly, as an older reader's verbatim copy would leave it."""
    db = sqlite3.connect(home / "state.db")
    try:
        with db:
            db.execute("update requests set response=? where id=?",
                       (json.dumps(reply, sort_keys=True, separators=(",", ":")), key))
    finally:
        db.close()


def dump(home):
    return {t: table(home, f"select * from {t} order by 1, 2") for t in ("records", "events", "requests")}


@unittest.skipUnless(shutil.which("age") and shutil.which("age-keygen"), "needs age")
class Readback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.p = Path(tmp.name).resolve()
        self.a = Factory(self.p / "source")
        # Prior request entries travel in the archive. The source never ran a restore.
        self.prior = self.a.rpc(dict(op="project.create", request="prior-project", args=dict(id="portal")))
        self.assertTrue(self.prior["ok"], self.prior)
        ticket = self.a("ticket.submit", project="portal", title="held work", acceptance=["healthy"],
                        verification={"healthy": ["product"]}, scope=["app.py"], authorized=True)
        self.lease = self.a("claim", ticket=ticket["id"])
        self.a("invite", id="builder", output=str(self.p / "invite"))
        self.a("join", file=str(self.p / "invite"), output=str(self.p / "worker"))
        self.key = self.p / "identity"
        subprocess.run(["age-keygen", "-o", self.key], check=True, capture_output=True)
        recipient = subprocess.check_output(["age-keygen", "-y", self.key], text=True).strip()
        # Every committed entry before the export is in the archive.
        self.archived = {k for k, in table(self.a.home, "select id from requests")}
        self.receipt = self.a("backup", recipient=recipient, output=str(self.p / "export.age"))
        self.args = dict(file=self.receipt["output"], identity=str(self.key), sha256=self.receipt["sha256"])
        self.instance = self.a("setup")["uuid"]
        self.authority = Path(json.loads((self.a.home / "writer.json").read_bytes())["path"])
        self.fenced = self.authority.read_bytes()
        self.assertIn("owner/owner/prior-project", self.archived)

    def restore(self, home, request, op="restore", **changes):
        return home.rpc(dict(op=op, request=request, args=dict(self.args, **changes)))

    def fences(self):
        st = self.authority.stat()
        files = {f.name: f.read_bytes() for f in self.authority.parent.iterdir()}
        return dict(inode=(st.st_dev, st.st_ino), files=files)

    def stop(self, home, request, when, args=None, authority=None):
        result = subprocess.run(
            [sys.executable, "-IBc", STOP, ROOT / "engine", authority or self.authority, when,
             ROOT / "engine/controller.py"],
            input=json.dumps(dict(schema=1, op="restore", request=request, args=args or self.args)),
            env=dict(os.environ, MW_HOME=str(home)), capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, -signal.SIGKILL, result.stderr)
        self.assertEqual(result.stdout, "")

    def assert_restored(self, reply, request, target="restore"):
        self.assertTrue(reply["ok"], reply)
        self.assertEqual((reply["request"], reply["target"], reply["instance"]), (request, target, self.instance))
        result = reply["result"]
        self.assertEqual(result["source"], self.args["sha256"])
        self.assertEqual(result["snapshot_audit"], self.receipt["snapshot_audit"])
        self.assertEqual(result["instance"], self.instance)
        # The named writer fence is exactly what the shared authority now holds.
        self.assertEqual(result["fence"].encode(), self.authority.read_bytes())

    def assert_held(self, home):
        ticket = home("status", ticket=self.lease["ticket"])
        self.assertTrue(ticket["hold"])
        self.assertFalse(ticket["attempt"])
        self.assertEqual(home("record", kind="attempt", id=self.lease["id"])["state"], "suspended")
        self.assertTrue(home("setup")["paused"])

    def test_lost_reply_reads_back_without_a_second_transfer(self):
        b = Factory(self.p / "destination")
        first = self.restore(b, "restore-1")
        self.assert_restored(first, "restore-1")
        self.assertEqual(self.a.fail("setup"), "WRITER_FENCED")
        # Exactly one row for this request, beside every archived entry.
        keys = [k for k, in table(b.home, "select id from requests")]
        self.assertEqual(keys.count("owner/owner/restore-1"), 1)
        self.assertEqual(set(keys), self.archived | {"owner/owner/restore-1"})
        state, fences = dump(b.home), self.fences()
        # Discard the first reply and ask again from a new process.
        self.assertEqual(self.restore(b, "restore-1"), first)
        offline = self.p / "offline"
        offline.mkdir()
        for name in ("file", "identity"):
            Path(self.args[name]).rename(offline / Path(self.args[name]).name)
        self.assertEqual(self.restore(b, "restore-1"), first)
        # Only the original key, operation and arguments read back. Nothing else runs.
        self.assertEqual(self.restore(b, "restore-2")["reason"], "FRESH_INSTANCE_REQUIRED")
        self.assertEqual(self.restore(b, "restore-1", sha256="0" * 64)["reason"], "request_conflict")
        self.assertEqual(self.restore(b, "restore-1", identity=str(self.p / "other"))["reason"],
                         "request_conflict")
        self.assertEqual(self.restore(b, "restore-1", "restore.checked")["reason"], "request_conflict")
        self.assertEqual(self.restore(b, "restore-1", "restore.checked",
                                      snapshot_audit=self.receipt["snapshot_audit"])["reason"],
                         "request_conflict")
        # Only the owner reads the reply. A worker token from the archive no longer authenticates.
        stale = b.rpc(dict(op="restore", request="restore-1", token=(self.p / "worker").read_text().strip(),
                           args=self.args))
        self.assertEqual(stale["reason"], "UNAUTHENTICATED")
        self.assertNotIn("result", stale)
        self.assertEqual(dump(b.home), state)
        self.assertEqual(self.fences(), fences)
        self.assertEqual(self.a.fail("setup"), "WRITER_FENCED")
        self.assert_held(b)
        # An archived request keeps its own original reply in the restored ledger.
        replayed = b.rpc(dict(op="project.create", request="prior-project", args=dict(id="portal")))
        self.assertEqual(replayed, self.prior)
        # A worker enrolled after the restore is still refused the owner's reply.
        b("invite", id="late", output=str(self.p / "late-invite"))
        b("join", file=str(self.p / "late-invite"), output=str(self.p / "late-worker"))
        worker = b.rpc(dict(op="restore", request="restore-1", token=(self.p / "late-worker").read_text().strip(),
                            args=self.args))
        self.assertEqual(worker["reason"], "denied")
        self.assertNotIn("result", worker)
        self.assertEqual(self.fences(), fences)
        self.assert_held(b)

    def test_targeted_request_reads_back_only_under_the_current_target(self):
        b = Factory(self.p / "destination")
        fresh = b("setup")["uuid"]
        self.assertNotEqual(fresh, self.instance)
        q = dict(op="restore", request="targeted-1", target=fresh, args=self.args)
        first = b.rpc(q)
        self.assert_restored(first, "targeted-1")
        state, fences = dump(b.home), self.fences()
        # The restore adopted the archive's instance. The stale target stays refused.
        stale = b.rpc(q)
        self.assertEqual(stale["reason"], "wrong_instance")
        self.assertNotIn("result", stale)
        # The owner naming the current instance, or none, reads back the original reply.
        self.assertEqual(b.rpc(dict(q, target=self.instance)), first)
        self.assertEqual(b.rpc({k: v for k, v in q.items() if k != "target"}), first)
        self.assertEqual(b.rpc(dict(q, target=self.instance, request="targeted-2"))["reason"],
                         "FRESH_INSTANCE_REQUIRED")
        self.assertEqual(b.rpc(dict(q, target=self.instance, args=dict(self.args, sha256="0" * 64)))["reason"],
                         "request_conflict")
        self.assertEqual(dump(b.home), state)
        self.assertEqual(self.fences(), fences)

    def test_a_later_archive_cannot_credit_an_earlier_restore(self):
        b = Factory(self.p / "first")
        earlier = self.restore(b, "restore-1")
        self.assert_restored(earlier, "restore-1")
        # The replacement is exported in turn. Its archive carries the earlier request's row.
        recipient = subprocess.check_output(["age-keygen", "-y", self.key], text=True).strip()
        later = b("backup", recipient=recipient, output=str(self.p / "later.age"))
        self.assertIn(("owner/owner/restore-1",), table(b.home, "select id from requests"))
        moved = dict(file=later["output"], sha256=later["sha256"])
        c = Factory(self.p / "second")
        empty = dump(c.home)
        self.assertEqual(self.restore(c, "restore-1", **moved)["reason"], "REQUEST_ID_IN_ARCHIVE")
        self.assertEqual(dump(c.home), empty)
        self.assertEqual(b("setup")["uuid"], self.instance)
        current = self.restore(c, "restore-3", **moved)
        self.assertTrue(current["ok"], current)
        self.assertEqual(current["result"]["source"], later["sha256"])
        self.assertEqual(current["result"]["snapshot_audit"], later["snapshot_audit"])
        self.assertEqual(current["result"]["fence"].encode(), self.authority.read_bytes())
        self.assertNotEqual(current["result"]["fence"], earlier["result"]["fence"])
        self.assertEqual(b.fail("setup"), "WRITER_FENCED")
        state, fences = dump(c.home), self.fences()
        # The earlier request reads back what it actually produced, and claims nothing here.
        old = self.restore(c, "restore-1")
        self.assertFalse(old["ok"])
        self.assertEqual(old["reason"], "RESTORED_ELSEWHERE")
        self.assertEqual(old["result"], earlier["result"])
        self.assertEqual(old["result"]["source"], self.args["sha256"])
        self.assertNotEqual(old["result"]["fence"].encode(), self.authority.read_bytes())
        self.assertEqual(self.restore(c, "restore-1"), old)
        self.assertEqual(self.restore(c, "restore-1", **moved)["reason"], "request_conflict")
        self.assertEqual(self.restore(c, "restore-3", **moved), current)
        self.assertEqual(dump(c.home), state)
        self.assertEqual(self.fences(), fences)
        # Readers up to 1.40.48 copy the archived success verbatim. Replay still checks the live fence.
        for copied in (earlier, dict(earlier, result={k: v for k, v in earlier["result"].items() if k != "fence"})):
            store_reply(c.home, "owner/owner/restore-1", copied)
            state = dump(c.home)
            replayed = self.restore(c, "restore-1")
            self.assertEqual(replayed["reason"], "RESTORED_ELSEWHERE")
            self.assertFalse(replayed["ok"])
            self.assertEqual(replayed["result"], copied["result"])
            self.assertEqual(dump(c.home), state)
        self.assertEqual(self.restore(c, "restore-3", **moved), current)
        self.assertEqual(self.fences(), fences)

    def test_readback_does_not_claim_retirement_custody(self):
        from test_ops_retirement import inspect

        retiring = Factory(self.p / "retiring")
        retiring("project.create", id="handover")
        instance = retiring("setup")["uuid"]
        recipient = subprocess.check_output(["age-keygen", "-y", self.key], text=True).strip()
        report = retiring("offboard", instance=instance, recipient=recipient, output=str(self.p / "exit.age"),
                          retain_until=0)
        authority = Path(json.loads((retiring.home / "writer.json").read_bytes())["path"])
        args = dict(file=report["output"], identity=str(self.key), sha256=report["sha256"])
        successor = Factory(self.p / "successor")
        # Stop after the writer moved, before the custody receipt is written.
        self.stop(successor.home, "handover-1", "published", args, authority)
        custody = authority.with_name(report["retirement"]["id"] + ".custody")
        self.assertFalse(custody.exists())
        reply = successor.rpc(dict(op="restore", request="handover-1", args=args))
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["result"]["fence"].encode(), authority.read_bytes())
        self.assertNotIn("custody", json.dumps(reply))
        self.assertFalse(custody.exists())
        self.assertEqual(inspect(retiring.home, report, instance)["reason"], "CUSTODY_REQUIRED")

    def test_checked_restore_reads_back_and_failed_validation_leaves_nothing(self):
        c = Factory(self.p / "destination")
        audit = self.receipt["snapshot_audit"]
        wrong = dict(audit, count=audit["count"] + 1)
        empty = dump(c.home)
        for _ in range(2):
            refused = self.restore(c, "checked-1", "restore.checked", snapshot_audit=wrong)
            self.assertEqual(refused["reason"], "SNAPSHOT_AUDIT_MISMATCH")
            self.assertEqual(dump(c.home), empty)
            self.assertEqual(self.authority.read_bytes(), self.fenced)
        self.assertEqual(self.restore(c, "checked-2", sha256="0" * 64)["reason"], "BACKUP_MISMATCH")
        self.assertEqual(dump(c.home), empty)
        # The source keeps its writer after every refusal.
        self.assertEqual(self.a("setup")["uuid"], self.instance)
        first = self.restore(c, "checked-3", "restore.checked", snapshot_audit=audit)
        self.assert_restored(first, "checked-3", "restore.checked")
        state, fences = dump(c.home), self.fences()
        self.assertEqual(self.restore(c, "checked-3", "restore.checked", snapshot_audit=audit), first)
        self.assertEqual(self.restore(c, "checked-3")["reason"], "request_conflict")
        self.assertEqual(self.restore(c, "checked-3", "restore.checked", snapshot_audit=wrong)["reason"],
                         "request_conflict")
        self.assertEqual(self.restore(c, "checked-4", "restore.checked", snapshot_audit=audit)["reason"],
                         "FRESH_INSTANCE_REQUIRED")
        self.assertEqual(dump(c.home), state)
        self.assertEqual(self.fences(), fences)

    def test_an_archived_request_id_is_refused_before_any_effect(self):
        d = Factory(self.p / "destination")
        empty = dump(d.home)
        collision = self.restore(d, "prior-project")
        self.assertEqual(collision["reason"], "REQUEST_ID_IN_ARCHIVE")
        self.assertEqual(dump(d.home), empty)
        self.assertEqual(self.authority.read_bytes(), self.fenced)
        self.assertEqual(self.a("setup")["uuid"], self.instance)
        first = self.restore(d, "restore-2")
        self.assert_restored(first, "restore-2")
        # The archived row is intact: its own reply, and a conflict for a restore under its ID.
        self.assertEqual(d.rpc(dict(op="project.create", request="prior-project", args=dict(id="portal"))),
                         self.prior)
        self.assertEqual(self.restore(d, "prior-project")["reason"], "request_conflict")
        self.assertEqual(self.restore(d, "restore-2"), first)

    def test_stop_after_commit_before_transfer_gets_no_credit(self):
        stopped = {}
        for when in ("committed", "marked"):
            with self.subTest(when=when):
                e = stopped[when] = Factory(self.p / ("stopped-" + when))
                before = self.authority.read_bytes()
                self.stop(e.home, "gap-1", when)
                # The restored database committed with this request's pending reply.
                (restore,), = table(e.home, "select data from records where kind='restore'")
                pending = table(e.home, "select response from requests where id='owner/owner/gap-1'")
                self.assertEqual(len(pending), 1)
                self.assertNotEqual(json.loads(restore)["fence"].encode(), self.authority.read_bytes())
                if when == "committed":
                    self.assertEqual(self.authority.read_bytes(), self.fenced)
                    self.assertEqual(self.a("setup")["uuid"], self.instance)
                else:
                    self.assertTrue(self.authority.read_bytes().startswith(before + b":transfer:"))
                    self.assertEqual(self.a.fail("setup"), "WRITER_FENCED")
                # The reply stays unreachable without the transferred fence.
                fences = self.fences()
                for _ in range(2):
                    retry = self.restore(e, "gap-1")
                    self.assertFalse(retry["ok"])
                    self.assertEqual(retry["reason"], "WRITER_FENCED")
                    self.assertNotIn("result", retry)
                self.assertEqual(self.fences(), fences)
        # The verified archive still restores once into another fresh home, which then reads back.
        f = Factory(self.p / "recovered")
        first = self.restore(f, "gap-1")
        self.assert_restored(first, "gap-1")
        self.assertEqual(self.restore(f, "gap-1"), first)
        for e in stopped.values():
            self.assertEqual(self.restore(e, "gap-1")["reason"], "WRITER_FENCED")

    def test_stop_after_transfer_reads_back(self):
        g = Factory(self.p / "destination")
        self.stop(g.home, "late-1", "published")
        fences = self.fences()
        first = self.restore(g, "late-1")
        self.assert_restored(first, "late-1")
        self.assertEqual(self.restore(g, "late-1"), first)
        self.assertEqual(self.fences(), fences)
        self.assertEqual(self.restore(g, "late-2")["reason"], "FRESH_INSTANCE_REQUIRED")
        self.assertEqual(self.a.fail("setup"), "WRITER_FENCED")
        self.assert_held(g)


if __name__ == "__main__":
    unittest.main()
