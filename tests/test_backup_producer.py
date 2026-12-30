"""The backup timer must distinguish a failed client from a failed export."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helper import BIN, ROOT, Factory


# Deliver a real command, then discard the acknowledgement or substitute an earlier one.
CLIENT = '''#!/usr/bin/env python3
import json, os, pathlib, subprocess, sys
data = sys.stdin.buffer.read() if sys.argv[1] == "rpc" else None
result = subprocess.check_output([os.environ["ACTUAL"], *sys.argv[1:]], input=data)
if data:
    op = json.loads(data)["op"]
    if op == "backup.staged":
        with pathlib.Path("count").open("a") as f:
            f.write("1")
        if os.environ["INTERRUPT"] in ("lost", "uncertain"):
            sys.exit(75)
    if op == "backup.receipt" and os.environ["INTERRUPT"] == "uncertain":
        sys.exit(75)
if sys.argv[1] == "backup":
    with pathlib.Path("count").open("a") as f:
        f.write("1")
    mode = os.environ["INTERRUPT"]
    if mode == "lost":
        sys.exit(75)
    if mode == "earlier":
        result = pathlib.Path("first").read_bytes()
    if mode in ("output", "recipient", "bytes"):
        message = json.loads(result)
        message["result"][mode] = 1 if mode == "bytes" else "different"
        result = json.dumps(message).encode()
    if mode == "truncated":
        result = result[:9]
    if mode == "initial":
        pathlib.Path("first").write_bytes(result)
if sys.argv[1] == "list" and os.environ["INTERRUPT"] in ("history-lost", "history-cut", "history-old"):
    if os.environ["INTERRUPT"] == "history-lost":
        sys.exit(75)
    if os.environ["INTERRUPT"] == "history-cut":
        result = result[:9]
    else:
        message = json.loads(result)
        message["result"] = [row for row in message["result"] if row["output"] in json.loads(pathlib.Path("known").read_bytes())]
        result = json.dumps(message).encode()
if sys.argv[1] == "list" and os.environ["INTERRUPT"] == "repeat":
    message = json.loads(result)
    message["result"].append(message["result"][-2])
    result = json.dumps(message).encode()
sys.stdout.buffer.write(result)
'''


class Producer(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.account = self.root / "account"
        self.account.mkdir()
        self.backups = self.root / "backups"
        self.backups.mkdir(mode=0o700)
        self.controller = Factory(self.root / "home")
        self.key = self.root / "identity"
        subprocess.run(["age-keygen", "-o", self.key], check=True, capture_output=True)
        self.public = subprocess.check_output(["age-keygen", "-y", self.key], text=True).strip()
        fake = self.root / "millwright"
        fake.write_text(CLIENT)
        fake.chmod(0o700)
        self.env = dict(os.environ, MW_HOME=str(self.controller.home), HOME=str(self.account),
                        PATH=str(self.root) + os.pathsep + os.environ["PATH"], ACTUAL=str(Path(BIN).resolve()))

    def deliver(self, mode):
        script = ROOT / "scripts/aws_backup.py"
        return subprocess.run([sys.executable, "-IB", script, self.public], env=dict(self.env, INTERRUPT=mode),
                              capture_output=True, text=True, cwd=self.root, timeout=60)

    def scheduled(self, mode, *options):
        instance = self.controller("status")["instance"]["uuid"]
        return subprocess.run([sys.executable, "-IB", ROOT / "scripts/aws_backup.py",
                               self.public, instance, *options], env=dict(self.env, INTERRUPT=mode),
                              capture_output=True, text=True, cwd=self.root, timeout=60)

    def test_missing_fifth_reply_blocks_the_next_scheduled_export(self):
        for _ in range(4):
            self.assertEqual(self.scheduled("initial").returncode, 0)
        failed = self.scheduled("lost")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, "")
        self.intact(5)
        before = {p: p.read_bytes() for p in self.backups.iterdir()}
        for args in ((), ("--probe",)):
            result = self.scheduled("initial", *args)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("retention", result.stderr)
            self.assertEqual(before, {p: p.read_bytes() for p in self.backups.iterdir()})
            self.intact(5)

    def test_failed_rotation_still_returns_the_current_file_but_blocks_the_next_timer(self):
        for _ in range(4):
            self.assertEqual(self.scheduled("initial").returncode, 0)
        exported = self.scheduled("history-cut")
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertIn("preserved for inspection", exported.stderr)
        self.assertTrue(Path(json.loads(exported.stdout)["output"]).is_file())
        result = self.scheduled("initial")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.intact(5)

    def test_count_unmatched_names_without_following_them_or_relying_on_receipts(self):
        for i in range(4):
            (self.backups / f"mw-{i:032x}.age").write_bytes(b"unconfirmed")
        (self.backups / "notes.age").write_bytes(b"unrelated")
        link = self.backups / ("mw-" + "f" * 32 + ".age")
        link.symlink_to(self.root / "missing")
        result = self.scheduled("initial")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("retention", result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertTrue(link.is_symlink())
        self.assertFalse((self.root / "count").exists())
        self.assertFalse(self.controller("list", kind="backup"))
        link.unlink()
        probe = self.scheduled("initial", "--probe")
        self.assertEqual((probe.returncode, probe.stdout), (0, "ready\n"))
        self.assertFalse((self.root / "count").exists())

    def test_ordinary_schedule_can_rotate_again_after_a_success(self):
        for _ in range(6):
            done = self.scheduled("initial")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(Path(json.loads(done.stdout)["output"]).is_file())
        self.assertEqual(len(list(self.backups.glob("mw-*.age"))), 4)
        self.assertEqual(len(self.controller("list", kind="backup")), 6)

    def test_inspect_retention_only_reports_local_evidence(self):
        approved = self.public
        key = self.root / "second"
        subprocess.run(["age-keygen", "-o", key], check=True, capture_output=True)
        other = subprocess.check_output(["age-keygen", "-y", key], text=True).strip()
        paths = []
        for recipient in (approved, approved, other, approved):
            self.public = recipient
            response = self.scheduled("initial")
            self.assertEqual(response.returncode, 0, response.stderr)
            paths.append(Path(json.loads(response.stdout)["output"]))
        damaged = paths[1]
        data = damaged.read_bytes()
        damaged.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        orphan = self.backups / ("mw-" + "c" * 32 + ".age")
        orphan.write_bytes(b"unconfirmed")
        before = {p: p.read_bytes() for p in self.backups.iterdir()}
        old = self.controller("list", kind="backup")
        report = self.scheduled("initial", "--inspect-retention")
        self.assertEqual(report.returncode, 0, report.stderr)
        result = json.loads(report.stdout)
        self.assertEqual(result, dict(blocked=True, upload="unknown", files={
            paths[0].name: "matched", damaged.name: "unverified", paths[2].name: "other_recipient",
            paths[3].name: "matched", orphan.name: "unmatched"}))
        repeated = self.scheduled("repeat", "--inspect-retention")
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(sum(v == "ambiguous" for v in json.loads(repeated.stdout)["files"].values()), 1)
        for mode in ("history-lost", "history-cut"):
            bad = self.scheduled(mode, "--inspect-retention")
            self.assertNotEqual(bad.returncode, 0)
            self.assertEqual(bad.stdout, "")
        self.assertEqual(before, {p: p.read_bytes() for p in self.backups.iterdir()})
        self.assertEqual(old, self.controller("list", kind="backup"))
        self.assertEqual((self.root / "count").read_text(), "1111")

    def test_inspection_cannot_resolve_an_interrupted_staged_request(self):
        pending = self.backups / ".pending-staged-export"
        pending.write_bytes(b"evidence")
        result = self.scheduled("initial", "--inspect-retention")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(pending.read_bytes(), b"evidence")
        self.assertFalse((self.root / "count").exists())

    def intact(self, count):
        self.assertEqual((self.root / "count").read_text(), "1" * count)
        records = self.controller("list", kind="backup")
        self.assertEqual(len(records), count)
        self.assertEqual(len(list(self.backups.glob("mw-*.age"))), count)
        for r in records:
            path = Path(r["output"])
            self.assertEqual(path.parent, self.backups)
            self.assertEqual(path.stat().st_size, r["bytes"])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), r["sha256"])
            subprocess.run(["age", "-d", "-i", self.key, path], check=True, stdout=subprocess.DEVNULL)

    def test_lost_success_stays_available_for_readback(self):
        result = self.deliver("lost")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.intact(1)

    def test_lost_fifth_ack_keeps_all_prior_copies(self):
        for _ in range(4):
            result = self.deliver("initial")
            self.assertEqual(result.returncode, 0, result.stderr)
        before = {p: p.read_bytes() for p in self.backups.glob("mw-*.age")}
        self.assertEqual(len(before), 4)
        failed = self.deliver("lost")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout, "")
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.intact(5)

    def test_incomplete_result_does_not_rotate(self):
        result = self.deliver("truncated")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.intact(1)

    def test_wrong_receipt_does_not_rotate(self):
        initial = self.deliver("initial")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        self.assertEqual(json.loads(initial.stdout)["recipient"], self.public)
        result = self.deliver("earlier")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.intact(2)

    def test_matching_digest_with_conflicting_identity(self):
        for i, name in enumerate(("output", "recipient", "bytes"), 1):
            with self.subTest(field=name):
                result = self.deliver(name)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.intact(i)

    def test_rotation_counts_only_copies_for_the_intended_recipient(self):
        other = self.root / "other"
        subprocess.run(["age-keygen", "-o", other], check=True, capture_output=True)
        alternate = subprocess.check_output(["age-keygen", "-y", other], text=True).strip()
        original = self.public
        files = {}
        for recipient in (original, alternate, original, alternate, original):
            self.public = recipient
            result = self.deliver("initial")
            self.assertEqual(result.returncode, 0, result.stderr)
            files[Path(json.loads(result.stdout)["output"])] = self.key if recipient == original else other
        self.assertEqual(set(self.backups.glob("*.age")), set(files))
        for _ in range(2):
            result = self.deliver("initial")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("preserved for inspection", result.stderr)
            files[Path(json.loads(result.stdout)["output"])] = self.key
        current = set(self.backups.glob("*.age"))
        self.assertEqual(len(current), 6)
        self.assertEqual(sum(files[p] == self.key for p in current), 4)
        for p in current:
            subprocess.run(["age", "-d", "-i", files[p], p], stdout=subprocess.DEVNULL, check=True)

    def test_history_read_failure_blocks_rotation_without_losing_fresh_export(self):
        for _ in range(4):
            self.assertEqual(self.deliver("initial").returncode, 0)
        before = list(self.backups.glob("*.age"))
        (self.root / "known").write_text(json.dumps([str(p) for p in before]))
        for i, mode in enumerate(("history-lost", "history-cut", "history-old"), start=5):
            with self.subTest(mode=mode):
                response = self.deliver(mode)
                self.assertEqual(response.returncode, 0, response.stderr)
                self.assertTrue(Path(json.loads(response.stdout)["output"]).is_file())
                self.assertIn("preserved for inspection", response.stderr)
                self.intact(i)
        self.assertEqual(self.deliver("initial").returncode, 0)
        self.assertEqual(len(list(self.backups.glob("*.age"))), 4)

    def test_corruption_does_not_evict_a_verified_copy(self):
        for _ in range(4):
            r = self.deliver("initial")
            self.assertEqual(r.returncode, 0, r.stderr)
        suspect = Path(json.loads(r.stdout)["output"])
        known = {p: p.read_bytes() for p in self.backups.glob("*.age") if p != suspect}
        damaged = bytearray(suspect.read_bytes())
        damaged[-1] ^= 1
        suspect.write_bytes(damaged)
        fifth = self.deliver("initial")
        self.assertEqual(fifth.returncode, 0, fifth.stderr)
        self.assertTrue(Path(json.loads(fifth.stdout)["output"]).is_file())
        self.assertEqual(suspect.read_bytes(), damaged)
        self.assertEqual(len(list(self.backups.glob("*.age"))), 5)
        self.assertEqual(known, {p: p.read_bytes() for p in known})
        sixth = self.deliver("initial")
        self.assertEqual(sixth.returncode, 0, sixth.stderr)
        self.assertEqual(suspect.read_bytes(), damaged)
        self.assertEqual(len(list(self.backups.glob("*.age"))), 5)
        copies = [Path(r["output"]) for r in self.controller("list", kind="backup") if Path(r["output"]).exists()]
        self.assertEqual(len(copies), 5)
        for path in copies:
            if path != suspect:
                subprocess.run(["age", "-d", "-i", self.key, path], check=True, stdout=subprocess.DEVNULL)

    def test_repeated_receipt_is_not_a_copy(self):
        for mode in ("initial", "initial", "initial", "repeat"):
            result = self.deliver(mode)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.intact(4)

    def test_unreadable_prior_export_does_not_block_new_receipt(self):
        for _ in range(4):
            r = self.deliver("initial")
            self.assertEqual(r.returncode, 0, r.stderr)
        old = Path(json.loads(r.stdout)["output"])
        old.chmod(0)
        try:
            done = self.deliver("initial")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertTrue(Path(json.loads(done.stdout)["output"]).is_file())
            self.assertIn("preserved for inspection", done.stderr)
        finally:
            old.chmod(0o600)
        self.intact(5)

    def test_repeat_among_four_older_exports_does_not_count_twice(self):
        for _ in range(4):
            self.assertEqual(self.deliver("initial").returncode, 0)
        fifth = self.deliver("repeat")
        self.assertEqual(fifth.returncode, 0, fifth.stderr)
        self.assertIn("preserved for inspection", fifth.stderr)
        self.intact(5)

    def test_pending_staged_backup_blocks_an_unrelated_scheduled_export(self):
        pending = self.backups / ".pending-staged-export"
        pending.write_bytes(b"uncertain")
        self.assertNotEqual(self.deliver("initial").returncode, 0)
        self.assertEqual(pending.read_bytes(), b"uncertain")
        self.assertFalse((self.root / "count").exists())
        self.assertFalse(self.controller("list", kind="backup"))

    def test_probe_never_produces_an_ordinary_backup(self):
        script = ROOT / "scripts/aws_backup.py"
        instance = self.controller("status")["instance"]["uuid"]
        env = dict(self.env, INTERRUPT="initial")
        args = [sys.executable, "-IB", script, self.public, instance]
        probe = subprocess.run([*args, "--probe"], env=env, capture_output=True, cwd=self.root, timeout=10)
        self.assertEqual((probe.returncode, probe.stdout), (0, b"ready\n"))
        for invalid in ([*args, "--check"], [*args, "--probe", "extra"]):
            result = subprocess.run(invalid, env=env, capture_output=True, cwd=self.root, timeout=10)
            self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "count").exists())
        self.assertFalse(self.controller("list", kind="backup"))

    def test_return_probe_counts_the_original_tar_without_opening_the_old_mount(self):
        script = ROOT / "scripts/aws_backup.py"
        instance = self.controller("status")["instance"]["uuid"]
        args = [sys.executable, "-IB", script, self.public, instance, "--probe"]
        stat = self.backups.stat()
        fs = os.statvfs(self.backups)
        policy = dict(scratch=dict(directory="/not-mounted", limit=4 << 20), material=2 << 20,
                      data_reserve=1 << 20, data_filesystem=fs.f_fsid,
                      data_device=stat.st_dev, output_inode=stat.st_ino)
        for valid in (True, False):
            if not valid:
                # Free space can increase between the two probes. Reserve the entire volume.
                policy["data_reserve"] = fs.f_frsize * fs.f_blocks
            result = subprocess.run([*args, json.dumps(policy)], env=dict(self.env, INTERRUPT="initial"),
                                    capture_output=True, cwd=self.root, timeout=10)
            self.assertEqual(result.returncode == 0, valid, result.stderr)
            self.assertEqual(result.stdout, b"ready\n" if valid else b"")
            if not valid:
                self.assertEqual(result.stderr, b"insufficient backup capacity\n")
        self.assertFalse((self.root / "count").exists())
        self.assertFalse(self.controller("list", kind="backup"))

    def test_return_probe_reserves_the_tar_down_to_the_last_byte(self):
        # Keep the real directory checks and pin the free-space reading in the producer process.
        probe = """import os, runpy, sys, types
statvfs = os.statvfs
def fixed(path):
    return types.SimpleNamespace(f_fsid=statvfs(path).f_fsid, f_frsize=4096, f_bavail=16384)
os.statvfs = fixed
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        instance = self.controller("status")["instance"]["uuid"]
        args = [sys.executable, "-IB", "-c", probe, ROOT / "scripts/aws_backup.py", self.public, instance, "--probe"]
        stat = self.backups.stat()
        tar = 4 << 20
        material = 2 << 20
        encrypted = (51 * tar + 49) // 50 + (16 << 20)
        remaining = (64 << 20) - material - encrypted - tar
        for reserve, ready in ((remaining, True), (remaining + 1, False)):
            policy = dict(scratch=dict(directory="/not-mounted", limit=tar), material=material,
                          data_reserve=reserve, data_filesystem=os.statvfs(self.backups).f_fsid,
                          data_device=stat.st_dev, output_inode=stat.st_ino)
            result = subprocess.run([*args, json.dumps(policy)], env=dict(self.env, INTERRUPT="initial"),
                                    capture_output=True, cwd=self.root, timeout=10)
            self.assertEqual(result.returncode, 0 if ready else 1, result.stderr)
            self.assertEqual(result.stdout, b"ready\n" if ready else b"")
            self.assertEqual(result.stderr, b"" if ready else b"insufficient backup capacity\n")
        self.assertFalse((self.root / "count").exists())
        self.assertFalse(self.controller("list", kind="backup"))

    def test_staged_receiver_confirms_only_the_saved_request(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        import factory_recovery
        instance = self.controller("status")["instance"]["uuid"]
        base = self.backups.stat()
        fs = os.statvfs(self.backups)
        spec = dict(material=2 << 20, data_reserve=1 << 20, data_filesystem=fs.f_fsid,
                    data_device=base.st_dev, output_inode=base.st_ino)
        second = Path("/dev/shm")
        supported = (sys.platform == "linux" and second.is_dir() and second.stat().st_dev != base.st_dev
                     and os.statvfs(second).f_fsid != fs.f_fsid)
        if supported:
            folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=second))).resolve()
            other = folder.stat()
            device, inode, system = other.st_dev, other.st_ino, os.statvfs(folder).f_fsid
        else:
            folder = self.root / "unavailable"
            device, inode, system = base.st_dev + 1, 1, fs.f_fsid + 1
        spec.update(scratch=dict(directory=str(folder), device=device, inode=inode, limit=4 << 20,
                                 reserve=1 << 20), scratch_filesystem=system)
        program = factory_recovery.scripts(spec)["produce.py"]
        marker = self.backups / ".pending-staged-export"

        def deliver(mode, *flags):
            return subprocess.run([sys.executable, "-IB", "-", self.public, instance, *flags], input=program,
                                  env=dict(self.env, INTERRUPT=mode), capture_output=True, cwd=self.root, timeout=60)

        probe = deliver("initial", "--probe")
        self.assertEqual(probe.returncode == 0, supported, probe.stderr)
        self.assertFalse(self.controller("list", kind="backup"))
        self.assertFalse(marker.exists())
        if not supported:
            self.assertNotEqual(deliver("initial").returncode, 0)
            self.assertFalse(marker.exists())
            self.assertEqual(list(self.backups.iterdir()), [])
            return
        one = deliver("lost")
        self.assertEqual(one.returncode, 0, one.stderr)
        self.assertFalse(marker.exists())
        interrupted = deliver("uncertain")
        self.assertNotEqual(interrupted.returncode, 0)
        intent = marker.read_bytes()
        self.assertNotEqual(deliver("uncertain").returncode, 0)
        self.assertNotEqual(deliver("initial", "--probe").returncode, 0)
        self.intact(2)
        proof = json.loads(deliver("initial", "--inspect-pending").stdout)
        self.assertEqual(proof["request"], json.loads(intent)["request"])
        self.assertEqual(proof["state"], "confirmed_local")
        self.assertEqual(marker.read_bytes(), intent)
        three = deliver("initial")
        self.assertEqual(three.returncode, 0, three.stderr)
        self.assertNotEqual(proof["receipt"]["output"], json.loads(three.stdout)["output"])
        self.assertFalse(marker.exists())
        self.assertEqual(list(folder.iterdir()), [])
        self.intact(3)


class StagedRetention(unittest.TestCase):
    """A staged request never adds a sixth local export (#154)."""
    setUp = Producer.setUp

    def staged(self, *flags):
        sys.path.insert(0, str(ROOT / "scripts"))
        self.addCleanup(sys.path.remove, str(ROOT / "scripts"))
        import factory_recovery
        base, fs = self.backups.stat(), os.statvfs(self.backups)
        spec = dict(material=2 << 20, data_reserve=1 << 20, data_filesystem=fs.f_fsid,
                    data_device=base.st_dev, output_inode=base.st_ino,
                    scratch=dict(directory=str(self.root / "scratch"), device=base.st_dev + 1, inode=1,
                                 limit=4 << 20, reserve=1 << 20), scratch_filesystem=fs.f_fsid + 1)
        program = factory_recovery.scripts(spec)["produce.py"]
        program = program.decode() if isinstance(program, bytes) else program
        instance = self.controller("status")["instance"]["uuid"]
        return subprocess.run([sys.executable, "-IB", "-", self.public, instance, *flags], input=program,
                              env=dict(self.env, INTERRUPT="initial"), capture_output=True, text=True,
                              cwd=self.root, timeout=60)

    def names(self, count):
        for n in range(count):
            (self.backups / ("mw-%032x.age" % n)).write_bytes(b"x")

    def held(self, result):
        return result.returncode != 0 and "inspect backup retention before retry" in result.stderr

    def test_five_managed_names_stop_a_staged_request_and_probe_before_any_backup(self):
        self.names(3)
        (self.backups / ("mw-%032x.age" % 7)).symlink_to(self.root / "missing")  # Never followed.
        (self.backups / ("mw-%032x.age" % 8)).mkdir()
        before = sorted(os.listdir(self.backups))
        for flags in ((), ("--probe",)):
            self.assertTrue(self.held(self.staged(*flags)))
        self.assertEqual(sorted(os.listdir(self.backups)), before)
        self.assertFalse((self.root / "count").exists())
        self.assertFalse(self.controller("list", kind="backup"))

    def test_a_pending_record_is_kept_for_inspection(self):
        self.names(5)
        pending = self.backups / ".pending-staged-export"
        pending.write_bytes(b"evidence")
        self.assertTrue(self.held(self.staged()))
        self.assertEqual(pending.read_bytes(), b"evidence")
        inspected = self.staged("--inspect-pending")
        self.assertFalse(self.held(inspected))  # Inspection still reads the record as before.
        self.assertEqual(pending.read_bytes(), b"evidence")
        self.assertFalse((self.root / "count").exists())

    def test_four_managed_names_and_unrelated_files_do_not_hold(self):
        self.names(4)
        for other in ("notes.txt", "mw-short.age", "mw-%032x.age.tmp" % 9):
            (self.backups / other).write_bytes(b"x")
        self.assertFalse(self.held(self.staged()))
        self.assertFalse(self.held(self.staged("--probe")))
