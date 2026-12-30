"""Repository integration is usable without a controller, Git hooks or a model."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import BIN, Factory, ROOT
from test_control import git, repo

NATIVE = [d + "/skills/millwright/SKILL.md" for d in (".agents", ".claude")]
RECEIPT = ".agents/millwright.json"


class Embedded(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.path = self.base / "ordinary checkout"
        repo(self.path, {"README.md": "# Development\n"})

    def cli(self, *args, fail=None):
        home = self.base / "unused"
        result = subprocess.run([BIN, "embed", *args], cwd=self.path, timeout=10, text=True,
                                capture_output=True, env=dict(PATH=os.environ["PATH"], HOME=str(home),
                                                             MW_HOME=str(home)))
        reply = json.loads(result.stdout)
        self.assertFalse(home.exists())
        if fail:
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(reply["reason"], fail, reply)
        else:
            self.assertEqual(result.returncode, 0, reply)
            return reply["result"]

    def apply(self, *args):
        plan = self.cli("plan", *args)
        saved = self.cli("apply", *args, "--expected", plan["expected"])
        self.assertEqual(saved["state"], "removed" if "--remove" in args else "current")
        self.assertEqual(self.cli("plan", *args)["changes"], [])
        return saved["changes"]

    def native(self):
        for path in NATIVE:
            self.assertEqual((self.path / path).read_bytes(), (ROOT / "skills/millwright/SKILL.md").read_bytes())
        self.assertIn("Bitter Lesson", (self.path / "AGENTS.md").read_text())
        self.assertNotIn("CodySwannGT/millwright", (self.path / "AGENTS.md").read_text())

    def test_read_only_example(self):
        self.enterContext(patch.dict(os.environ, MW_HOME=str(self.base / "home")))
        sys.path.insert(0, str(ROOT / "engine"))
        self.addCleanup(sys.path.remove, str(ROOT / "engine"))
        import controller
        import core
        import embedded

        package = self.base / "package"
        example = package / "examples/product"
        example.mkdir(parents=True)
        (package / "engine").symlink_to(ROOT / "engine", target_is_directory=True)
        for name in ("AGENTS.md", "skills/millwright/SKILL.md"):
            (package / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / name, package / name)
        (example / "hello").write_text("example")
        example.chmod(0o555)
        self.addCleanup(example.chmod, 0o700)
        seed = embedded.seed

        def check_private(path, root):
            self.assertEqual(path.stat().st_mode & 0o777, 0o700)
            return seed(path, root)

        controller.invoke(dict(schema=1, op="setup"))
        with patch.object(core, "ROOT", package), patch.object(embedded, "seed", check_private):
            created = controller.invoke(dict(schema=1, op="project.create", args=dict(id="sample")))
        self.assertTrue(created["ok"], created)
        mirror = Path(created["result"]["mirrors"]["app"])
        self.assertEqual(git(mirror, "show", "HEAD:hello"), "example")
        self.assertIn("millwright", git(mirror, "show", "HEAD:" + RECEIPT))
        self.assertEqual(example.stat().st_mode & 0o777, 0o555)
        self.assertEqual(list(example.iterdir()), [example / "hello"])

    def test_greenfield_clone(self):
        f = Factory()
        self.addCleanup(f.close)
        p = f("project.create", id="green")
        self.path = self.base / "scratch"
        git(self.base, "clone", "-q", "--no-local", p["mirrors"]["app"], str(self.path))
        f.close()
        self.native()
        self.assertEqual((self.path / "CLAUDE.md").read_text(), "@AGENTS.md\n")
        self.assertEqual(self.cli("status")["state"], "current")
        self.assertFalse(self.apply())
        self.assertEqual(git(self.path, "status", "--porcelain"), "")

    def test_adoption_and_refresh(self):
        local = {"CLAUDE.md": b"@AGENTS.md\n\nDeveloper notes.", "AGENTS.md": b"# Local\r\n",
                 "AGENTS.override.md": b"# Special", ".claude/settings.json": b"{}"}
        for key, value in local.items():
            path = self.path / key
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(value)
        git(self.path, "add", "-f", ".")
        git(self.path, "commit", "-m", "Project policy")
        f = Factory()
        self.addCleanup(f.close)
        p = f("project.adopt", id="brown", repos=dict(repo=str(self.path)))
        def audit():
            return f("guidance.audit", project="brown")["repositories"]["repo"]
        self.assertEqual(audit()["embedded"]["state"], "update")
        self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertEqual(len(self.apply()), 5)
        self.native()
        self.assertFalse(self.apply())
        for key, value in local.items():
            current = (self.path / key).read_bytes()
            self.assertTrue(current.startswith(value))
            if not key.startswith("AGENTS"):
                self.assertEqual(current, value)
        self.assertIn("Bitter Lesson", (self.path / "AGENTS.override.md").read_text())
        self.assertIn("Shared ownership", (self.path / "AGENTS.override.md").read_text())
        git(self.path, "add", "-f", ".")
        git(self.path, "commit", "-m", "Native agent support")
        f("project.refresh", project="brown", expected=p["rev"])
        self.assertEqual(audit()["embedded"]["state"], "current")
        self.assertNotIn("skill.duplicate", audit()["summary"]["counts"])
        with (self.path / "AGENTS.md").open("ab") as out:
            out.write(b"\nProject-specific addition.")
        self.apply("--remove")
        self.assertEqual((self.path / "AGENTS.md").read_bytes(), local["AGENTS.md"] + b"\nProject-specific addition.")
        self.assertEqual((self.path / "AGENTS.override.md").read_bytes(), local["AGENTS.override.md"])
        self.assertFalse((self.path / RECEIPT).exists())
        self.assertFalse(any((self.path / path).exists() for path in NATIVE))

    def test_scoped_claude_and_collision(self):
        guide = self.path / ".claude/CLAUDE.md"
        guide.parent.mkdir()
        guide.write_text("Keep my local conventions.")
        other = self.path / NATIVE[0]
        other.parent.mkdir(parents=True)
        other.write_text("Other skill")
        self.cli("plan", fail="skill_collision")
        self.assertFalse((self.path / "AGENTS.md").exists())
        other.unlink()
        self.apply()
        self.assertFalse((self.path / "CLAUDE.md").exists())
        self.assertIn("@../AGENTS.md", guide.read_text())
        self.apply("--remove")
        self.assertEqual(guide.read_text(), "Keep my local conventions.")

    def test_conflicts_and_rollback(self):
        self.cli("apply", fail="stale_plan")
        plan = self.cli("plan")
        (self.path / "CLAUDE.md").write_text("Local notes.")
        self.cli("apply", "--expected", plan["expected"], fail="stale_plan")
        self.assertFalse((self.path / "AGENTS.md").exists())
        self.apply()
        skill = self.path / NATIVE[0]
        original = skill.read_bytes()
        skill.write_text("Custom")
        self.cli("plan", "--remove", fail="modified_managed_file")
        skill.write_bytes(original)
        guide = self.path / "CLAUDE.md"
        guide.write_text(guide.read_text().replace("@AGENTS.md", "Keep this"))
        self.cli("plan", fail="modified_managed_block")
        self.assertIn("Keep this", guide.read_text())

    def test_update_and_local_only(self):
        self.apply()
        tracked = self.path / RECEIPT
        meta = json.loads(tracked.read_bytes())
        import hashlib
        body = b"---\nname: millwright\n---\nPrevious revision\n"
        (self.path / NATIVE[0]).write_bytes(body)
        meta["managed"][NATIVE[0]]["sha256"] = hashlib.sha256(body).hexdigest()
        tracked.write_text(json.dumps(meta))
        self.assertEqual({c["path"] for c in self.apply()}, {RECEIPT, NATIVE[0]})
        self.native()
        plan = self.cli("plan", "--remove")
        f = Factory()
        self.addCleanup(f.close)
        denied = f.rpc(dict(op="embed.apply", args=dict(root=str(self.path), remove=True, expected=plan["expected"])))
        self.assertFalse(denied["ok"])
        self.cli("apply", "--host", "unused", fail="transport")
        self.native()
        self.apply("--remove")
        self.assertEqual(git(self.path, "status", "--porcelain"), "")

    def test_links_and_receipt_paths(self):
        outside = self.base / "other"
        outside.mkdir()
        (self.path / ".agents").symlink_to(outside)
        self.cli("plan", fail="unsafe_path")
        self.assertEqual(list(outside.iterdir()), [])
        (self.path / ".agents").unlink()
        (self.path / ".agents").mkdir()
        (self.path / RECEIPT).write_text(json.dumps(dict(schema=1, managed={"../outside": {}})))
        self.cli("plan", "--remove", fail="invalid_receipt")

    def test_legacy_mandate(self):
        charter = (ROOT / "AGENTS.md").read_text().split("\n## ", 1)[0].strip()
        (self.path / "CLAUDE.md").write_text("@AGENTS.md\n")
        for steps in (1, 2):
            old = charter.rsplit("\n\n", steps)[0] + "\n"
            guide = self.path / "AGENTS.md"
            guide.write_text(old)
            self.apply()
            for phrase in ("Rule 1.", "Shared ownership", "Capabilities first"):
                self.assertEqual(guide.read_text().count(phrase), 1)
            self.assertEqual((self.path / "CLAUDE.md").read_text(), "@AGENTS.md\n")
            self.apply("--remove")
            self.assertEqual(guide.read_text(), old)

    def test_previous_release_mandate(self):
        # A checkout written by the release before an added paragraph must upgrade
        # without duplicating any earlier paragraph, and come back exactly on removal.
        charter = (ROOT / "AGENTS.md").read_text().split("\n## ", 1)[0].strip()
        paragraphs = charter.split("\n\n")
        added = next(i for i, p in enumerate(paragraphs) if p.startswith("**Human ideas are input.**"))
        old = "\n\n".join(paragraphs[:added] + paragraphs[added + 1:]) + "\n"
        (self.path / "CLAUDE.md").write_text("@AGENTS.md\n")
        guide = self.path / "AGENTS.md"
        guide.write_text(old)
        self.apply()
        text = guide.read_text()
        for paragraph in paragraphs:
            self.assertEqual(text.count(paragraph), 1, paragraph[:40])
        self.apply()
        self.assertEqual(guide.read_text(), text)
        self.apply("--remove")
        self.assertEqual(guide.read_text(), old)
