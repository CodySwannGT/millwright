"""Local checkout retrieval through the public binary, without an initialized controller."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from helper import BIN, Factory
from test_control import commit_index_files, git


class EmbeddedContext(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "local work"
        self.root.mkdir()
        git(self.root, "init", "-b", "main")

    def write(self, path, body):
        dst = self.root / path
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(body)
        return dst

    def commit(self):
        git(self.root, "add", "-f", ".")
        git(self.root, "commit", "-m", "inventory")
        return git(self.root, "rev-parse", "HEAD")

    def ask(self, query, root=None, ok=True):
        home = self.base / "missing-controller"
        cmd = [BIN, "embed", "context", "--root", str(root or self.root)]
        if query is not None:
            cmd.extend(["--query", query])
        run = subprocess.run(cmd, cwd=self.root, text=True, capture_output=True, timeout=30,
                             env=dict(os.environ, MW_HOME=str(home), GIT_DIR=str(self.base / "unrelated")))
        self.assertFalse(home.exists())
        reply = json.loads(run.stdout)
        self.assertEqual(reply["ok"], ok, reply)
        return reply["result"] if ok else reply

    def test_pinned_project_lessons(self):
        path = "docs/millwright/frost.md"
        text = "Always drain the north manifold before frost."
        self.write(path, "# Winter\n\n" + text + "\n")
        self.write("README.md", "North office map\n")
        self.write("AGENTS.md", "Ask the operator about manifold calibration.\n")
        self.write("CLAUDE.md", "Read the manifold spec.\n")
        self.write("docs/conventions.md", "Manifold names use uppercase lettering.\n")
        self.write("skills/irrigation/SKILL.md", "Inspect manifold pressure.\n")
        self.write("Makefile", "manifold-check:\n\ttouch ran\n")
        self.write("package.json", '{"scripts":{"manifold-lint":"touch ran"}}\n')
        self.write("unrelated.py", "# north manifold\n")
        rev = self.commit()
        self.write(path, "Dirty copy of the north manifold\n")
        self.write("docs/millwright/untracked.md", "north manifold\n")
        result = self.ask("north manifold")
        self.assertEqual(result["revision"], rev)
        self.assertEqual(result["sources"][0], dict(path=path, revision=rev, line=3, text=text, kind="lesson"))
        self.assertEqual({r["kind"] for r in result["sources"]},
                         {"lesson", "instruction", "documentation", "manifest", "task", "skill"})
        self.assertFalse((self.root / "ran").exists())
        self.assertNotIn("Dirty", json.dumps(result))
        self.assertNotIn("untracked", json.dumps(result))
        self.assertNotIn("unrelated.py", json.dumps(result))
        self.assertEqual(result, self.ask("NORTH_manifold"))
        self.assertEqual(self.ask("no-such-subsystem")["sources"], [])
        f = Factory()
        self.addCleanup(f.close)
        f("project.adopt", id="garden", repos={"irrigation": str(self.root)}, policy={"static_only": True})
        sources = f("ontology.search", project="garden", query="north manifold")["sources"]
        self.assertIn((text, path, rev, 3), [(s["text"], s["path"], s["revision"], s["line"]) for s in sources])

    def test_excludes_private_links_and_checkout_effects(self):
        marker = self.root / "called"
        self.write("AGENTS.md", "valve password=private-preview\nvalve train\n")
        self.write("docs/secrets.md", "valve private-preview\n")
        # Construct only a test header at runtime. No key material goes into the fixture.
        label = "PRIVATE KEY"
        self.write("docs/cert.md", f"-----BEGIN {label}-----\nvalve private-preview\n")
        self.write("docs/raw.md", "valve private-preview\0")
        self.write(".env", "valve private-preview")
        self.write(".gitattributes", "*.md filter=mark\n")
        self.write("engine/embedded.py", "open('called','w').close()\n")
        outside = self.base / "external"
        outside.write_text("valve private-preview")
        (self.root / "docs/linked.md").symlink_to(outside)
        self.commit()
        git(self.root, "config", "filter.mark.smudge", "touch called")
        hook = self.write(".git/hooks/post-checkout", "#!/bin/sh\ntouch called\n")
        hook.chmod(0o755)
        git(self.root, "config", "core.fsmonitor", str(hook))
        reply = self.ask("valve")
        self.assertEqual([r["text"] for r in reply["sources"]], ["valve train"])
        self.assertNotIn("private-preview", json.dumps(reply))
        self.assertEqual(self.ask(None, ok=False)["reason"], "invalid_query")
        self.assertEqual(self.ask("[]", ok=False)["reason"], "invalid_query")
        self.ask("...", ok=False)
        self.ask("X" * 513, ok=False)
        self.ask("valve", self.root / "docs", ok=False)
        self.assertFalse(marker.exists())

    def test_excerpts_and_names(self):
        self.write(".claude/CLAUDE.md", "Go to the allotment.\n")
        self.write("AGENTS.override.md", "Check allotment status.\n")
        self.write("docs/millwright/standing.md", "Repeated " * 100 + "allotment protocol.\n")
        self.write(".agents/skills/survey/SKILL.md", "---\nname: survey\ndescription: Observe beds\n---\n")
        self.commit()
        records = self.ask("allotment")["sources"]
        self.assertEqual(len(records), 3)
        self.assertTrue(all("allotment" in x["text"] for x in records))
        self.assertEqual(self.ask("skills")["sources"][0]["text"], "name: survey")

    def test_opaque_lesson_cannot_replace_a_real_text_name(self):
        name = "docs/millwright/caf\ufffd.md"
        rev = commit_index_files(self.root, {
            b"docs/millwright/caf\xe9.md": b"protocol old\n",
            name.encode(): b"protocol current\n",
        })
        seen = self.ask("protocol")
        self.assertEqual((seen["skipped"], seen["truncated"]), (1, True))
        self.assertEqual([(s["path"], s["text"], s["revision"]) for s in seen["sources"]],
                         [(name, "protocol current", rev)])

    def test_tree_listing_limit(self):
        # A large directory of identical objects need not occupy the checkout.
        self.write("README.md", "reed bed")
        oid = git(self.root, "hash-object", "-w", "README.md")

        def tree(entries):
            return subprocess.check_output(["git", "-C", str(self.root), "-c", "core.hooksPath=/dev/null",
                                            "mktree"], text=True, input=entries).strip()

        entries = "".join(f"100644 blob {oid}\t{i:05d}-{'x'*160}.md\n" for i in range(5000))
        many = tree(entries)
        for folder in ("vendor", "docs"):
            root = tree(f"100644 blob {oid}\tREADME.md\n040000 tree {many}\t{folder}\n")
            git(self.root, "update-ref", "HEAD", git(self.root, "commit-tree", root, "-m", folder))
            if folder == "vendor":
                self.assertEqual(self.ask("reed")["scanned"], 1)
            else:
                self.assertEqual(self.ask("reed", ok=False)["reason"], "context_tree_budget")

    def test_budgets_and_path_priority(self):
        self.write("docs/huge.md", "ballast " * 30000)
        self.write("vendor/library.py", "ballast " * 30000)
        for i in range(65):
            self.write(f"docs/page{i:02}.md", "ballast " * 1024)
        self.write("docs/millwright/zz.md", "ballast procedure\n")
        self.write("docs/zz-calibration.md", "calibration reference\n")
        self.commit()
        report = self.ask("ballast")
        self.assertEqual(report["sources"][0]["kind"], "lesson")
        self.assertLessEqual(len(report["sources"]), 10)
        self.assertLessEqual(report["scanned"], 48)
        self.assertLessEqual(report["bytes_read"], 256 * 1024)
        self.assertTrue(report["truncated"])
        self.assertTrue(all(len(r["text"]) <= 240 and r["path"] != "docs/huge.md" for r in report["sources"]))
        self.assertEqual(self.ask("calibration")["sources"][0]["path"], "docs/zz-calibration.md")
