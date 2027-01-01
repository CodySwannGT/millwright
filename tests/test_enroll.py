"""Exercise the installed operator and real Git/controller, without network or project execution."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from helper import BIN, ROOT, Factory


class Enroll(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "controller"
        self.env = dict(os.environ, MW_HOME=str(self.home), MW_OPERATOR_HOME=str(self.root / "operators"))
        self.workspace = self.root / "store"
        self.src = self.repo("web", {"name": "shop", "dependencies": {"tools": "*"}})
        self.pin = self.git(self.src, "rev-parse", "HEAD")

    def git(self, root, *args):
        return subprocess.check_output(["git", "-C", root, "-c", "user.name=Test", "-c",
                                        "user.email=test@example.org", "-c", "core.hooksPath=/dev/null",
                                        "-c", "commit.gpgSign=false", *args], text=True).strip()

    def repo(self, name, pkg):
        path = self.workspace / name
        path.mkdir(parents=True)
        self.git(path, "init", "-q", "-b", "main")
        (path / "package.json").write_text(json.dumps(pkg))
        self.git(path, "add", "package.json")
        self.git(path, "commit", "-qm", "first")
        return path

    def command(self, *args, fail=False):
        p = subprocess.run([BIN, "enroll", *args, "--local"], env=self.env, capture_output=True, timeout=90)
        data = json.loads(p.stdout)
        self.assertEqual((p.returncode == 0, data["ok"]), (not fail, not fail), data)
        return data["reason" if fail else "result"]

    def test_local_bootstrap_and_replay(self):
        self.repo("unrelated", {"name": "unrelated"})
        self.git(self.src, "branch", "unselected")
        self.git(self.src, "tag", "unselected")
        (self.src / "package.json").write_text("draft")
        (self.src / "other").write_text("untracked")
        plan = self.command(self.src)
        self.assertEqual(plan["observed"]["state"], "setup_required")
        self.assertFalse(self.home.exists())
        approval = ["--approve", plan["plan_sha256"]]
        result = self.command(self.src, *approval)
        self.assertEqual(result["sources"], {"web": self.pin})
        self.assertFalse(result["autonomous"])
        self.assertEqual(result["state"], "enrolled")
        self.assertEqual(result, self.command(self.src, "--check"))
        self.assertEqual(dict(result, replayed=True), self.command(self.src, *approval))
        for name in ("projects", "repos", "intelligence", "workspaces", "keys", "logs", "artifacts"):
            self.assertTrue((self.home / name).is_dir())
        self.assertFalse((self.home / ".git").exists())
        dest = self.home / "projects/web/web"
        self.assertEqual(self.git(dest, "show-ref"), self.pin + " refs/heads/main")
        self.assertFalse((dest / "other").exists())
        self.assertIn("shop", (dest / "package.json").read_text())
        self.assertEqual((self.src / "package.json").read_text(), "draft")
        self.assertEqual(self.git(self.home / "intelligence", "remote"), "")
        self.assertIn(self.pin, self.git(self.home / "intelligence", "show", "HEAD:" + result["manifest"]))
        self.assertEqual(self.git(result["mirrors"]["web"], "rev-parse", "--is-bare-repository"), "true")

    def test_workspace_repair(self):
        ctl = Factory(self.home)
        self.repo("tools", {"name": "tools"})
        (self.workspace / "alias").symlink_to(self.src)
        (self.workspace / "empty").mkdir()
        args = ["--workspace", self.workspace]
        plan = self.command(*args)
        self.assertEqual(set(plan["plan"]["repositories"]), {"web", "tools"})
        approval = ["--approve", plan["plan_sha256"]]
        result = self.command(*args, *approval)
        self.assertEqual(result["project"], "store")
        self.assertEqual(result["relationships"]["edges"][0]["to"], "tools")
        dest = Path(result["references"]["web"])
        dest.rename(self.root / "saved")
        self.assertEqual(self.command(*args, "--check")["missing"], ["web"])
        self.assertEqual(self.command(*args, *approval), result)
        self.assertEqual(self.git(dest, "rev-parse", "HEAD"), self.pin)
        self.assertEqual(ctl("record", kind="project", id="store")["rev"], 1)
        self.assertEqual(ctl("list", kind="ticket"), [])
        self.assertTrue(ctl("audit.verify"))

    def test_a_second_project_asks_who_may_see_it(self):
        first = self.command(self.src)
        self.assertEqual((first["placement"]["suggestion"], first["placement"]["already_here"]), ("here", []))
        self.command(self.src, "--approve", first["plan_sha256"])
        other = self.repo("benefits", {"name": "benefits"})
        plan = self.command(other)
        place = plan["placement"]
        self.assertEqual((place["suggestion"], place["already_here"]), ("ask", ["web"]))
        self.assertEqual(place["question"], "May everyone who runs this factory see everything in benefits?")
        self.assertIn("web", place["why"][0])
        self.assertNotIn("others", plan["observed"])
        # Advice never blocks a reviewed approval. The project itself does not count as a neighbor.
        result = self.command(other, "--approve", plan["plan_sha256"])
        self.assertEqual(result["state"], "enrolled")
        self.assertEqual(result, self.command(other, "--check"))
        self.assertEqual(self.command(other)["placement"]["already_here"], ["web"])

    def test_another_repository_for_a_project_that_is_here(self):
        for args in (["--add", self.src], ["--add", self.src, self.src, "--project", "web"], ["--add", "--project", "web"]):
            self.assertEqual(self.command(*args, fail=True), "add_requires_project_and_one_repository")
        tools = self.repo("tools", {"name": "tools"})
        add = ["--add", tools, "--project", "web"]
        self.assertEqual(self.command(*add, fail=True), "project_not_here")
        self.command(self.src, "--approve", self.command(self.src)["plan_sha256"])
        self.assertEqual(self.command("--add", tools, "--project", "other", fail=True), "project_not_here")
        self.assertEqual(self.command("--add", "site=" + str(self.src), "--project", "web", fail=True),
                         "controller_repository_already_here")
        ctl = Factory(self.home)
        before = ctl("record", kind="project", id="web")
        plan = self.command(*add)
        self.assertEqual((plan["observed"]["state"], plan["observed"]["repositories"], list(plan["plan"]["add"])),
                         ("new", ["web"], ["tools"]))
        self.assertEqual(plan["placement"]["already_here"], ["web"])
        self.assertIn("Nothing is published", plan["observed"]["effect"])
        self.assertEqual(ctl("record", kind="project", id="web"), before)
        self.assertFalse((self.home / "projects/web/tools").exists())
        self.assertEqual(self.command(*add, "--approve", "0" * 64, fail=True), "approval_mismatch")
        # A checkout that an earlier request left when it was cut off is kept aside, not used.
        (self.home / "projects/web/tools").mkdir()
        (self.home / "projects/web/tools/half").write_text("half")
        approval = ["--approve", plan["plan_sha256"]]
        result = self.command(*add, *approval)
        pin = self.git(tools, "rev-parse", "HEAD")
        self.assertEqual((result["state"], result["sources"]), ("enrolled", {"web": self.pin, "tools": pin}))
        self.assertEqual(result["relationships"]["edges"][0]["to"], "tools")
        self.assertEqual([p.read_text() for p in (self.home / "projects/web").glob(".interrupted-*/tools/half")], ["half"])
        again = self.command(*add, *approval)
        self.assertEqual((again["replayed"], again["repositories"]), (True, ["tools", "web"]))
        after = ctl("record", kind="project", id="web")
        self.assertEqual((after["rev"], sorted(after["repos"])), (before["rev"] + 1, ["tools", "web"]))
        self.assertEqual(self.command(*add, "--check")["state"], "enrolled")
        other = self.repo("elsewhere/tools", {"name": "tools"})
        self.assertEqual(self.command("--add", other, "--project", "web", fail=True), "repository_name_taken")
        # It now reads back like a project that had both from the start.
        both = [self.src, tools, "--project", "web"]
        self.assertEqual(self.command(*both, "--check")["sources"], result["sources"])
        self.assertTrue(ctl("audit.verify"))
        # The factory's own status does not report the mark for older versions as something that is missing.
        self.assertEqual(list(after["gaps"]), ["tools"])
        asked = base64.b64encode(json.dumps(dict(op="status", agents=[], slots=1, projects=["web"], routes=[])).encode())
        told = subprocess.run([sys.executable, "-IB", ROOT / "scripts/factory_host.py", asked], env=self.env, capture_output=True, timeout=90)
        self.assertEqual(told.returncode, 0, told.stderr)
        self.assertEqual([(p["name"], p["gaps"]) for p in json.loads(told.stdout)["projects"]], [("web", False)])
        # A project that only names a folder on the controller has no source to enroll from.
        ctl("project.adopt", id="plain", repos={"web": str(self.src)}, policy=dict(static_only=True))
        self.assertEqual(self.command("--add", tools, "--project", "plain", fail=True), "enrolled_project_required")

    def test_changed_source_and_scope(self):
        plan = self.command(self.src)
        self.git(self.src, "commit", "--allow-empty", "-qm", "next")
        self.assertEqual(self.command(self.src, "--approve", plan["plan_sha256"], fail=True), "approval_mismatch")
        self.assertFalse(self.home.exists())
        self.assertEqual(self.command(self.src, self.src, fail=True), "invalid_or_duplicate_repo_name")
        self.assertEqual(self.command(self.src, "--project", "..", fail=True), "invalid_project")
        self.assertEqual(self.command(self.src, "--branch", "../main", fail=True), "invalid_branch")
        self.assertEqual(self.command(self.src, "--approve-create", "x", fail=True), "creation_requires_create_private")

    def test_collisions_and_external_edits(self):
        Factory(self.home)
        parent = self.home / "projects"
        parent.symlink_to(self.workspace)
        self.assertEqual(self.command(self.src, fail=True), "unsafe_enrollment_path")
        parent.unlink()
        parent.mkdir()
        (parent / ".git").mkdir()
        self.assertEqual(self.command(self.src, fail=True), "nested_tracking")
        (parent / ".git").rmdir()
        dest = parent / "web/web"
        dest.mkdir(parents=True)
        (dest / "draft").write_text("retain")
        self.assertEqual(self.command(self.src, fail=True), "reference_changed")
        self.assertEqual((dest / "draft").read_text(), "retain")
        dest.rename(self.root / "drafts")
        plan = self.command(self.src)
        result = self.command(self.src, "--approve", plan["plan_sha256"])
        page = self.home / "intelligence" / result["manifest"]
        page.write_text("edited")
        self.git(self.home / "intelligence", "commit", "-qam", "edited")
        self.assertEqual(self.command(self.src, "--check", fail=True), "unverified_manifest")
        self.assertEqual(page.read_text(), "edited")

    def test_only_retry_own_mirrors(self):
        ctl = Factory(self.home)
        plan = self.command(self.src)
        dest = self.home / "projects/web/web"
        dest.parent.mkdir(parents=True)
        self.git(self.root, "clone", "--no-local", "-q", str(self.src), str(dest))
        mirrors = self.home / "repos/web"
        mirrors.mkdir()
        self.git(mirrors, "clone", "--no-local", "--bare", "-q", str(dest), "web.git")
        self.assertEqual(self.command(self.src, fail=True), "unregistered_mirror")
        marker = dest.parent / ".enrolling.json"
        marker.write_text(json.dumps(dict(controller=ctl("status")["instance"]["uuid"], project="web",
                                          sources=plan["plan"]["repositories"])))
        result = self.command(self.src, "--approve", plan["plan_sha256"])
        self.assertEqual(result["state"], "enrolled")
        self.assertFalse(marker.exists())
        saved, = dest.parent.glob(".interrupted-*/web.git")
        self.assertEqual(self.git(saved, "rev-parse", "HEAD"), self.pin)
