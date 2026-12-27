"""Source handoff controls independent of the Docker behavioral checks in test_ops."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import git

sys.path.insert(0, str(ROOT / "engine"))
import delivery
import ops_lisa
from core import Context, Error


class SourceHandoff(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        subprocess.run([sys.executable, ROOT / "examples/lisa/generate.py", base], check=True)
        self.root = base / "typescript"
        self.c = c = Context(base / "private", "test", True)
        self.addCleanup(c.db.close)
        self.addCleanup(c._writer_lock.close)
        self.control = base / "typescript.controls"
        plan, = c.call("project.migrate", {"paths": [str(self.root)], "from": "lisa",
                                            "controls": {str(self.root): str(self.control)}})
        # Isolate the Git writer paths, including their real encrypted undo and external control.
        with patch.object(ops_lisa, "compare", return_value={"cases": []}), \
                patch.object(ops_lisa, "clean_install", return_value={"isolated": True}):
            self.m = c.call("project.migrate", dict(apply=plan["id"], stop_after_fence=True))
        self.project = self.m["project"]
        self.mirror = c.need("project", self.project)["mirrors"]["app"]

    def ready(self):
        return ops_lisa.source_ready(self.c, self.c.need("project", self.project))

    def test_the_next_worker_reads_the_transferred_commit(self):
        c = self.c
        self.assertFalse(self.ready())
        active = c.call("project.migrate", dict(resume=self.m["id"]))
        self.assertTrue(self.ready())
        self.assertEqual(active["phase"], "active")
        project = c.need("project", self.project)
        tip = git(self.root, "rev-parse", "HEAD")
        self.assertEqual(delivery.heads(project), {"app": tip})
        self.assertEqual(c.need("index", self.project)["sources"], {"app": tip})
        self.assertEqual(project["inventory"]["app"]["head"], tip)
        self.assertEqual(project["policy"], {})
        summary = c.call("project.migrate", dict(status=active["id"], summary=True))
        self.assertEqual(summary["worker_source"], tip)
        self.assertGreater(summary["archived_records"], 0)
        self.assertEqual(summary["archived_records"], len(c.all("legacy")))
        self.assertFalse(any(r["active"] for r in c.all("legacy")))
        files = delivery.source(project, delivery.heads(project))
        self.assertNotIn("app/.github/workflows/lisa.yml", files)
        self.assertNotIn("postinstall", json.loads(files["app/package.json"][1])["scripts"])
        self.assertIn("app/.husky/pre-push.local", files)
        self.assertEqual(c.call("project.migrate", dict(resume=self.m["id"])), active)
        c.call("project.migrate", dict(rollback=self.m["id"]))
        prior = self.m["observed"]["head"]
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), prior)
        self.assertEqual(git(self.mirror, "rev-parse", "main"), prior)
        self.assertEqual(c.need("index", self.project)["sources"], {"app": prior})
        self.assertFalse(self.ready())

    def test_mixed_guidance_arriving_during_handoff_is_preserved_and_blocks_activation(self):
        path = self.root / "AGENTS.md"
        content = "Keep local rules.\n<!-- LISA_PROJECT_LEARNINGS_START -->\n"
        path.write_text(content)
        with self.assertRaisesRegex(Error, "CONTROL_DRIFT"):
            self.c.call("project.migrate", dict(resume=self.m["id"]))
        self.assertEqual(path.read_text(), content)
        self.assertEqual(json.loads(self.control.read_bytes())["writer"], "none")
        self.assertFalse(self.ready())

    def test_unrelated_mirror_work_stops_before_the_checkout_changes(self):
        prior = self.m["observed"]["head"]
        tree = git(self.mirror, "rev-parse", prior + "^{tree}")
        other = git(self.mirror, "commit-tree", tree, "-p", prior, "-m", "another writer")
        git(self.mirror, "update-ref", "refs/heads/main", other, prior)
        with self.assertRaisesRegex(Error, "MIRROR_DRIFT"):
            self.c.call("project.migrate", dict(resume=self.m["id"]))
        self.assertEqual(json.loads(self.control.read_bytes())["writer"], "none")
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), prior)
        self.assertEqual(git(self.mirror, "rev-parse", "main"), other)

    def test_retry_after_ref_move_and_before_reindex(self):
        with patch("knowledge.index", side_effect=Error("stopped")), self.assertRaisesRegex(Error, "stopped"):
            self.c.call("project.migrate", dict(resume=self.m["id"]))
        self.assertEqual(git(self.mirror, "rev-parse", "main"), self.m["commit"])
        self.assertFalse(self.ready())
        self.assertEqual(json.loads(self.control.read_bytes())["writer"], "none")
        self.c.db.rollback()
        self.c.lock()
        active = self.c.call("project.migrate", dict(resume=self.m["id"]))
        self.assertEqual(active["worker_source"], self.m["commit"])
        self.assertEqual(self.c.need("index", self.project)["sources"], {"app": self.m["commit"]})
        self.assertTrue(self.ready())

    def test_old_active_record_requires_readback_and_repair(self):
        active = self.c.call("project.migrate", dict(resume=self.m["id"]))
        active.pop("worker_source")
        self.c.put("migration", active["id"], active)
        project = self.c.need("project", self.project)
        project.pop("migration")
        self.c.put("project", self.project, project)
        git(self.mirror, "update-ref", "refs/heads/main", self.m["observed"]["head"], self.m["commit"])
        self.assertFalse(self.ready())
        prior = self.control.read_bytes()
        repaired = self.c.call("project.migrate", dict(resume=self.m["id"]))
        self.assertEqual(self.control.read_bytes(), prior)
        self.assertEqual(repaired["worker_source"], self.m["commit"])
        self.assertTrue(self.ready())

    def test_reversal_survives_lost_fence_acknowledgement(self):
        c = self.c
        active = c.call("project.migrate", dict(resume=self.m["id"]))
        c.commit()
        change = ops_lisa.Authority.change

        def lose_ack(control, before, after):
            change(control, before, after)
            raise Error("lost")

        with patch.object(ops_lisa.Authority, "change", lose_ack), self.assertRaisesRegex(Error, "lost"):
            c.call("project.migrate", dict(rollback=active["id"]))
        c.db.rollback()
        c.lock()
        self.assertFalse(self.ready())
        self.assertEqual(json.loads(self.control.read_bytes())["writer"], "none")
        self.assertEqual(c.call("project.migrate", dict(resume=active["id"]))["phase"], "rolled_back")
        self.assertFalse(self.ready())
        self.assertEqual(json.loads(self.control.read_bytes())["writer"], "lisa")

    def test_busy_factory_and_rollback_during_work(self):
        self.c.put("ticket", "other", dict(project="elsewhere"))
        self.c.put("attempt", "other", dict(ticket="other", state="active"))
        active = self.c.call("project.migrate", dict(resume=self.m["id"]))
        self.c.put("ticket", "in-flight", dict(project=self.project))
        self.c.put("attempt", "busy", dict(ticket="in-flight", state="active"))
        with self.assertRaisesRegex(Error, "DRAIN_WRITERS"):
            self.c.call("project.migrate", dict(rollback=active["id"]))
        self.assertTrue(self.ready())
        self.assertEqual(json.loads(self.control.read_bytes())["writer"], "millwright")
        self.assertEqual(git(self.mirror, "rev-parse", "main"), self.m["commit"])
