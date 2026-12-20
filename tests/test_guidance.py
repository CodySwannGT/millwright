"""Observe pinned intake, refresh and current guidance through the installed controller."""

import json
from pathlib import Path
import tempfile
import unittest

from helper import Factory
from test_control import git, repo


class Guidance(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "docs"
        self.f = Factory()
        self.addCleanup(self.f.close)

    def test_intake_refresh_and_coverage(self):
        f, path = self.f, self.path
        repo(path, {
            "AGENTS.md": 'theme.json#/font = "previous-private-name"\n',
            "theme.json": '{"font":"current-private-name"}',
            "CLAUDE.md": "@AGENTS.md\n@missing.md\n",
            "harness.py": "review_every_call = True\nraise RuntimeError('must never execute')\n",
        })
        base = git(path, "rev-parse", "HEAD")
        (path / "AGENTS.md").write_text("draft")
        adopted = f("project.adopt", id="portal", repos={"ui": str(path)})
        intake = f("quality.inventory", project="portal")["ui"]["guidance"]
        report = f("guidance.audit", project="portal")
        self.assertEqual(report["repositories"]["ui"]["findings"], intake["findings"])
        self.assertEqual(report["pins"], {"ui":base})
        self.assertTrue(report["advisory"])
        self.assertNotIn("private-name", json.dumps(report))
        self.assertEqual(intake["summary"]["counts"],
                         {"stale_fact":1, "import.missing":1, "harness.reviewer":1})
        self.assertEqual((path / "AGENTS.md").read_text(), "draft")
        self.assertEqual(f("record",kind="project",id="portal"),adopted)
        self.assertFalse(f("list",kind="ticket"))
        self.assertEqual(f.fail("guidance.audit", project="portal", path=str(path)), "project_required")
        (path / "AGENTS.md").write_text("Use the font in theme.json.\n")
        (path / "CLAUDE.md").write_text("@AGENTS.md\n")
        git(path,"commit","-am","Use source reference")
        self.assertEqual(f("guidance.audit", project="portal"), report)
        f("project.refresh", project="portal", expected=adopted["rev"])
        current = f("guidance.audit", project="portal")
        self.assertNotEqual(report["pins"], current["pins"])
        self.assertEqual(current["repositories"]["ui"]["summary"]["counts"], {"harness.reviewer":1})
        self.assertEqual(f("record",kind="quality_intake",id="portal")["summary"]["ui"]["guidance"],
                         current["repositories"]["ui"]["summary"])

    def test_documentation_refresh(self):
        f, path = self.f, self.path
        marker = "<!-- mw-source: config.ts -->\n```ts\nmethods: false,\n```\n"
        repo(path, {"README.md":marker, "config.ts":"methods: true,\n"})
        project = f("project.adopt", id="rules", repos={"repo":str(path)})
        first = f("quality.inventory", project="rules")["repo"]["guidance"]
        self.assertEqual(first["summary"]["counts"], {"stale_excerpt":1})
        self.assertNotIn("methods:", json.dumps(first))
        (path / "README.md").write_text(marker.replace("false","true"))
        git(path, "commit", "-am", "Correct the documentation")
        self.assertEqual(f("guidance.audit", project="rules")["repositories"]["repo"]["findings"],
                         first["findings"])
        f("project.refresh", project="rules", expected=project["rev"])
        summary = f("guidance.audit", project="rules")["repositories"]["repo"]["summary"]
        self.assertEqual(summary["documentation"], dict(declared=1, matched=1, excerpts=1))
        self.assertEqual(summary["counts"], {})
        self.assertFalse(f("list", kind="ticket"))

    def test_observations_are_scoped(self):
        f = self.f
        for project in ("alpha", "beta"):
            f("project.create", id=project)
        t = f("ticket.submit", project="alpha", title="Adjust copy", scope=["app/**"],
              authorized=True, acceptance=["Wording"], edits=["copy.patch"],
              verification={"Wording": {"path": "app/index.html", "contains": "<h1>Home comfort appointment</h1>"}})
        f("learning.add",id="tip",ticket=t["id"],case="title",profile="offline",due=1,
          instruction="Sensitive advice")
        f("run",ticket=t["id"],until="commit")
        report = f("guidance.audit",project="alpha")
        self.assertTrue(report["repositories"]["app"]["matches_current_mandate"])
        self.assertNotIn("Sensitive advice", json.dumps(report))
        self.assertEqual(report["observed"]["active_due"],1)
        self.assertEqual(report["observed"]["attempts_with_budget_signal"],1)
        self.assertEqual(report["observed"]["acknowledged"],0)
        self.assertFalse(any(f("guidance.audit",project="beta")["observed"].values()))
