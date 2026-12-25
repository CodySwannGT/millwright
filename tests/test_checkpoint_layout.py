"""Recover saved changes across file and directory replacements in a fresh worktree."""

from pathlib import Path
import shutil
import unittest

from helper import Factory
from test_control import git, repo


class CheckpointLayout(unittest.TestCase):
    def setUp(self):
        self.f = Factory()
        self.addCleanup(self.f.close)
        root = self.f.home / "source"
        repo(root, {"flat": "leaf\n", "kept": "base\n"})
        (root / "chapter/notes").mkdir(parents=True)
        (root / "chapter/notes/title").write_text("heading\n")
        git(root, "add", ".")
        git(root, "commit", "-m", "Add chapter")
        project = self.f("project.adopt", id="book", repos={"app": str(root)}, policy={"static_only": True})
        self.mirror = project["mirrors"]["app"]

    def start(self, path, value, scope=None):
        f = self.f
        t = f("ticket.submit", project="book", title="Edit " + path, authorized=True, scope=scope or ["app/**"],
              acceptance=["saved"], verification={"saved": {"path": "app/" + path, "equals": value}})
        stage = f("run", ticket=t["id"], until="planning")
        folder = Path(f("record", kind="workspace", id=stage["attempt"])["paths"]["app"])
        attempt = f("record", kind="attempt", id=stage["attempt"])
        return t["id"], folder, attempt

    def suspend(self, folder, attempt):
        f = self.f
        wait = dict(project="book", repo="app", commit=git(folder, "rev-parse", "HEAD"),
                    run="chapter", number=1, check="review")
        saved = f("suspend", attempt=attempt["id"], fence=attempt["fence"], wait=wait)
        self.assertEqual(saved["state"], "waiting")
        self.assertTrue(folder.resolve().is_relative_to((f.home / "workspaces").resolve()))
        shutil.rmtree(folder)
        self.assertEqual(f("callback", **wait, result="success"), f("callback", **wait, result="success"))
        return saved["checkpoint"]

    def replace(self):
        ticket, folder, attempt = self.start("chapter", "book\n")
        (folder / "chapter/notes/title").unlink()
        (folder / "chapter/notes").rmdir()
        (folder / "chapter").rmdir()
        (folder / "chapter").write_text("book\n")
        (folder / "chapter").chmod(0o755)
        (folder / "flat").unlink()
        (folder / "flat").mkdir()
        (folder / "flat/child").write_text("draft\n")
        return ticket, self.suspend(folder, attempt)

    def verify(self, ticket, kept):
        f = self.f
        result = f("run", ticket=ticket)
        self.assertEqual(result["state"], "completed", result.get("cause"))
        self.assertEqual(git(self.mirror, "show", "main:chapter"), "book")
        self.assertTrue(git(self.mirror, "ls-tree", "main", "chapter").startswith("100755 blob "))
        self.assertEqual(git(self.mirror, "show", "main:flat/child"), "draft")
        self.assertEqual(git(self.mirror, "show", "main:kept"), kept)
        self.assertTrue(f("audit.verify")["head"])

    def test_restore_without_original_workspace(self):
        ticket, _ = self.replace()
        self.verify(ticket, "base")

    def test_restore_after_independent_commit(self):
        ticket, _ = self.replace()
        second, folder, attempt = self.start("kept", "new\n")
        (folder / "kept").write_text("new\n")
        self.assertEqual(self.f("run", ticket=second, **{"continue": attempt["fence"]})["state"], "completed")
        self.verify(ticket, "new")

    def test_added_child_requires_rebase_without_consuming_checkpoint(self):
        ticket, checkpoint = self.replace()
        self.conflict(ticket, checkpoint, "chapter/new")

    def test_new_file_over_saved_subtree_needs_rebase(self):
        ticket, folder, attempt = self.start("extra/page", "draft\n")
        (folder / "extra").mkdir()
        (folder / "extra/page").write_text("draft\n")
        self.conflict(ticket, self.suspend(folder, attempt), "extra")

    def conflict(self, ticket, checkpoint, path):
        f = self.f
        previous = f("record", kind="checkpoint", id=checkpoint)
        second, folder, attempt = self.start(path, "separate\n")
        (folder / path).write_text("separate\n")
        self.assertEqual(f("run", ticket=second, **{"continue": attempt["fence"]})["state"], "completed")
        self.assertEqual(f.fail("run", ticket=ticket), "rebase_required")
        current = f("status", ticket=ticket)
        self.assertEqual((current["state"], current["attempt"]), ("suspended", None))
        self.assertEqual(f("record", kind="checkpoint", id=current["checkpoint"]), previous)
        self.assertEqual(git(self.mirror, "show", "main:" + path), "separate")
        work = f("record", kind="workspace", id=current["last_attempt"])
        self.assertEqual(git(work["paths"]["app"], "status", "--porcelain"), "")
        self.assertTrue(f("audit.verify")["head"])

    def test_replacement_still_requires_scope_for_children(self):
        f = self.f
        ticket, folder, attempt = self.start("flat", "done\n", ["app/flat"])
        (folder / "flat").unlink()
        (folder / "flat").mkdir()
        (folder / "flat/child").write_text("unrelated\n")
        self.assertEqual(f.fail("run", ticket=ticket, **{"continue": attempt["fence"]}), "scope")
        self.assertEqual(git(self.mirror, "show", "main:flat"), "leaf")
        self.assertIsNone(f("status", ticket=ticket)["attempt"])

    def test_existing_file_can_leave_an_empty_directory(self):
        ticket, folder, attempt = self.start("kept", "still here\n")
        (folder / "kept").write_text("still here\n")
        (folder / "flat").unlink()
        (folder / "flat").mkdir()
        result = self.f("run", ticket=ticket, **{"continue": attempt["fence"]})
        self.assertEqual(result["state"], "completed")
        self.assertFalse(git(self.mirror, "ls-tree", "main", "flat"))
        self.assertEqual(git(self.mirror, "show", "main:kept"), "still here")

    def test_nested_repository_is_not_a_deleted_leaf(self):
        f = self.f
        ticket, folder, attempt = self.start("flat", "done\n")
        (folder / "flat").unlink()
        repo(folder / "flat", {"page": "separate repository\n"})
        self.assertEqual(f.fail("run", ticket=ticket, **{"continue": attempt["fence"]}), "private_file")
        self.assertEqual(git(self.mirror, "show", "main:flat"), "leaf")
        self.assertIsNone(f("status", ticket=ticket)["attempt"])
