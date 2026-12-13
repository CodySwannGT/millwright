"""Release preparation compares outputs without reusing a test verdict."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest


script = Path(__file__).resolve().parents[1] / "scripts/accept.py"
spec = importlib.util.spec_from_file_location("installed_accept", script)
accept = importlib.util.module_from_spec(spec)
spec.loader.exec_module(accept)


class AcceptanceBuild(unittest.TestCase):
    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", self.repo, "-c", "user.name=Builder", "-c", "user.email=builder@localhost",
             "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false", *args], text=True
        ).strip()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "final"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("commit", "--allow-empty", "-qm", "base")
        (self.repo / "input").write_text("reviewed")
        self.git("add", "input")
        self.git("commit", "-qm", "prepared")
        data = b"independently built archive"
        digest = hashlib.sha256(data).hexdigest()
        self.archive = self.root / "source/dist" / (digest + ".tar.gz")
        self.archive.parent.mkdir(parents=True)
        self.archive.write_bytes(data)
        self.record = dict(state="built", commit=self.git("rev-parse", "HEAD"), ticket="self",
                           base=self.git("rev-parse", "HEAD^"), tree=self.git("rev-parse", "HEAD^{tree}"),
                           platform=digest)
        self.git("commit", "--amend", "-qm", "release")
        self.manifest = dict(revision=self.git("rev-parse", "HEAD"), dirty=False, sha256=digest)

    def compare(self, **updates):
        (self.root / "result.json").write_text(json.dumps(dict(self.record, **updates)))
        return accept.compare_build(self.repo, self.root, self.manifest)

    def test_rebase_and_mismatches(self):
        self.assertNotEqual(self.manifest["revision"], self.record["commit"])
        self.assertEqual(self.compare()["commit"], self.record["commit"])
        for updates in (dict(tree="changed"), dict(base="other"), dict(platform="other"),
                        dict(state="source_verified"), dict(state="verified")):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                self.compare(**updates)
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "archive changed"):
            self.compare()

    def test_unreviewed_revision(self):
        self.manifest["dirty"] = True
        with self.assertRaises(ValueError):
            self.compare()
        self.manifest["dirty"] = False
        (self.repo / "input").write_text("other")
        with self.assertRaises(ValueError):
            self.compare()
        self.git("commit", "-qam", "different")
        with self.assertRaises(ValueError):
            self.compare()
        self.manifest["revision"] = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(ValueError, "tree or parent"):
            self.compare()
