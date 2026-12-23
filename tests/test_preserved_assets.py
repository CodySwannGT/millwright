"""Pin reviewed cold assets while exercising the normal executable Git path offline."""

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest

from helper import BIN, Factory
from test_control import git, repo


class PreservedAssets(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.src = self.root / "sample"
        self.env = dict(os.environ, MW_HOME=str(self.home), MW_OPERATOR_HOME=str(self.root / "operators"))
        repo(self.src, {"title": "before\n", "clip.webm": "unchanged\n"})
        self.oid = git(self.src, "rev-parse", "HEAD:clip.webm")
        self.file = self.root / "archive.json"
        self.file.write_text(json.dumps({"sample": {"clip.webm": self.oid}}))
        self.args = (self.src, "--local", "--preserve-assets", self.file)

    def command(self, *args, fail=False):
        r = subprocess.run([BIN, "enroll", *args], env=self.env, capture_output=True, timeout=60)
        response = json.loads(r.stdout)
        self.assertEqual((r.returncode == 0, response["ok"]), (not fail, not fail), response)
        return response["reason" if fail else "result"]

    def test_only_opted_in_homes_require_an_asset_aware_reader_even_after_setup(self):
        from contextlib import closing

        f = Factory(self.home)

        def version():
            with closing(sqlite3.connect(self.home / "state.db")) as db:
                return db.execute("pragma user_version").fetchone()[0]

        self.assertEqual(version(), 1)
        plan = self.command(*self.args)
        self.assertEqual(version(), 1)
        self.command(*self.args, "--approve", plan["plan_sha256"])
        self.assertEqual(version(), 2)
        f("setup")
        self.assertEqual(version(), 2)
        self.assertIn("preserved_assets", f("record", kind="project", id="sample"))

    def test_full_history_and_candidate_preserve_archives_without_certifying_a_deployment(self):
        f = Factory(self.home)
        # Repeated references to one object exercise the real byte ceiling cheaply.
        raw = b"X" * (1 << 20)
        oid = subprocess.check_output(["git", "-C", self.src, "hash-object", "-w", "--stdin"], input=raw).decode().strip()
        files = {f"media/{n}.webm": oid for n in range(513)}
        entries = "".join(f"100644 {oid}\t{path}\n" for path in files)
        subprocess.run(["git", "-C", self.src, "update-index", "--index-info"], input=entries, text=True, check=True)
        git(self.src, "commit", "-m", "archive")
        files["clip.webm"] = self.oid
        self.file.write_text(json.dumps({"sample": files}))
        normal = (self.src, "--local")
        preview = self.command(*normal)
        self.assertEqual(self.command(*normal, "--approve", preview["plan_sha256"], fail=True), "quality_source_budget")
        preview = self.command(*self.args)
        summary = {"sample": dict(files=len(files), sha256=hashlib.sha256(
            json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest())}
        self.assertEqual(preview["plan"]["repositories"]["sample"]["preserved_assets"], summary["sample"])
        self.assertEqual(self.command(*normal, "--approve", preview["plan_sha256"], fail=True), "approval_mismatch")
        result = self.command(*self.args, "--approve", preview["plan_sha256"])
        self.assertEqual(result["preserved_assets"], summary)
        self.assertEqual(result, self.command(*self.args, "--check"))
        reference = Path(result["references"]["sample"])
        self.assertEqual(git(reference, "rev-parse", "HEAD~1"), git(self.src, "rev-parse", "HEAD~1"))
        self.assertFalse((reference / "media").exists())
        self.assertFalse((reference / "clip.webm").exists())
        self.assertEqual(git(reference, "status", "--porcelain"), "")
        self.assertEqual(result["inventory"]["sample"]["skipped"], len(files))
        p = f("record", kind="project", id="sample")
        p = f("project.policy", project="sample", expected=p["rev"], policy=dict(static_only=True))
        self.assertEqual(f.fail("release.request", project="sample", expected=p["rev"],
                                authorized=True, pins=result["sources"]), "git_review_only")
        f("ticket.submit", id="CHANGE", project="sample", title="Edit title", authorized=True,
          acceptance=["Updated"], verification={"Updated": {"path": "sample/title", "equals": "after\n"}},
          scope=["sample/**"], budget={"storage": 1 << 20})
        args = dict(ticket="CHANGE", attempt=f("claim", ticket="CHANGE")["id"])
        work = Path(f("git.prepare", **args)["paths"]["sample"])
        self.assertFalse((work / "media").exists())
        self.assertFalse((work / "clip.webm").exists())
        (work / "title").write_text("after\n")
        candidate = f("git.commit", **args)
        self.assertEqual(candidate["changed"], {"sample": ["title"]})
        self.assertEqual(git(work, "rev-parse", "HEAD:media/512.webm"), oid)
        self.assertEqual(git(work, "rev-parse", "HEAD:clip.webm"), self.oid)
        proof = f("check.run", candidate=candidate["id"])
        self.assertTrue(proof["passed"], (proof.get("reason"), proof.get("message")))
        self.assertTrue(proof["plan"]["review_only"])
        self.assertEqual(proof["plan"]["preserved_assets"], summary)
        self.assertEqual(proof["manifest"]["preserved_assets"], summary)
        self.assertTrue(proof["manifest"]["git_only"])
        with tarfile.open(self.home / "artifacts" / proof["manifest"]["artifact"]) as artifact:
            self.assertIn("sample/title", artifact.getnames())
            self.assertFalse(any(name.endswith(".webm") for name in artifact.getnames()))
        for op in ("git.land", "release.run"):
            self.assertEqual(f.fail(op, candidate=candidate["id"]), "git_review_only")
        self.assertFalse(f("release.list", project="sample"))
        remote = self.root / "upstream.git"
        git(self.root, "clone", "-q", "--bare", "--no-local", str(self.src), str(remote))
        f("git.connect", id="site", project="sample", repo="sample", actions=["fetch", "publish"],
          url=str(remote), zero_charge=True)
        f("git.publish", id="site", expected=1, candidate=candidate["id"])
        self.assertEqual(git(remote, "rev-parse", "agent/CHANGE"), candidate["pins"]["sample"])
        self.assertEqual(git(remote, "rev-parse", "agent/CHANGE:media/512.webm"), oid)
        self.assertEqual(git(remote, "show", "agent/CHANGE:title"), "after")
        self.assertEqual(git(remote, "rev-parse", "main"), result["sources"]["sample"])
        (reference / "clip.webm").write_text("exposed")
        self.assertEqual(self.command(*self.args, "--check", fail=True), "asset_exposed")

    def test_manifest_cannot_hide_a_control_or_executable(self):
        for path in ("title", "app.py", ".github/workflows/demo.webm", "a/../clip.webm", "/clip.webm", "*.json"):
            self.file.write_text(json.dumps({"sample": {path: self.oid}}))
            self.assertEqual(self.command(*self.args, fail=True), "invalid_asset_manifest")
        (self.src / "clip.webm").chmod(0o755)
        git(self.src, "update-index", "--chmod=+x", "clip.webm")
        git(self.src, "commit", "-m", "executable")
        self.file.write_text(json.dumps({"sample": {"clip.webm": self.oid}}))
        plan = self.command(*self.args)
        self.assertEqual(self.command(*self.args, "--approve", plan["plan_sha256"], fail=True), "preserved_asset_changed")
        self.assertFalse(self.home.exists())

    def test_missing_and_changed_assets_do_not_refresh(self):
        f = Factory(self.home)
        for file, oid in (("old.webm", self.oid), ("clip.webm", "0"*40)):
            self.assertEqual(f.fail("project.adopt", id="store", repos={"sample": str(self.src)},
                                    preserved_assets={"sample": {file: oid}}), "preserved_asset_changed")
        p = f("project.adopt", id="store", repos={"sample": str(self.src)},
              preserved_assets={"sample": {"clip.webm": self.oid}})
        (self.src / "title").write_text("new title\n")
        git(self.src, "commit", "-am", "new title")
        pin = git(self.src, "rev-parse", "HEAD")
        refreshed = f("project.refresh", project="store", expected=p["rev"])
        self.assertEqual(refreshed["sources"]["sample"], pin)
        p = f("record", kind="project", id="store")
        (self.src / "clip.webm").write_text("changed\n")
        git(self.src, "commit", "-am", "replacement")
        self.assertEqual(f.fail("project.refresh", project="store", expected=p["rev"]), "preserved_asset_changed")
        f("git.connect", id="site", project="store", repo="sample", actions=["fetch"],
          url=str(self.src))
        self.assertEqual(f.fail("git.fetch", id="site", expected=1), "preserved_asset_changed")
        self.assertEqual(git(p["mirrors"]["sample"], "rev-parse", "HEAD"), pin)

    def test_even_an_in_scope_edit_cannot_change_an_asset(self):
        f = Factory(self.home)
        f("project.adopt", id="sample", repos={"sample": str(self.src)}, policy=dict(static_only=True),
          preserved_assets={"sample": {"clip.webm": self.oid}})
        f("ticket.submit", id="EDIT", project="sample", title="Edit title", authorized=True,
          acceptance=["Updated"], verification={"Updated": {"path": "sample/title", "equals": "after\n"}},
          scope=["sample/**"])
        args = dict(ticket="EDIT", attempt=f("claim", ticket="EDIT")["id"])
        work = Path(f("git.prepare", **args)["paths"]["sample"])
        git(work, "update-index", "--no-skip-worktree", "--", "clip.webm")
        (work / "clip.webm").write_text("replacement")
        self.assertEqual(f.fail("git.commit", **args), "preserved_asset_changed")
        self.assertFalse(f("list", kind="candidate"))
