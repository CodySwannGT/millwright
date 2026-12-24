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
result = subprocess.check_output([os.environ["ACTUAL"], *sys.argv[1:]])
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
