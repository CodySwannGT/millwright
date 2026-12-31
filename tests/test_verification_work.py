"""Compare pinned Git evidence and exercise cleanup checks without a Docker daemon."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from helper import ROOT
from test_control import git, repo

sys.path.insert(0, str(ROOT / "engine"))
try:
    import backup_snapshot
    import delivery
    import delivery_checks as checks
    import delivery_inputs
    from core import Error, digest
finally:
    sys.path.pop(0)


class VerificationWork(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "source"

    def rejected(self, reason, operation, *args):
        with self.assertRaises(Error) as failure:
            operation(*args)
        self.assertEqual(failure.exception.code, reason)

    def test_workspace_validation_preserves_backup_generations(self):
        repo(self.src, {"text": "clean"})
        path = self.root / "linked"
        git(self.src, "worktree", "add", "-b", "review", str(path))
        w = dict(branch="review", paths=dict(app=str(path)), metadata=dict(app=digest((path / ".git").read_bytes())))
        head = git(path, "rev-parse", "HEAD")
        for pins in (None, dict(app=head)):
            with self.subTest(pins=pins):
                # Same content, different stat cache. A normal git status
                # may replace the index under source/.git/worktrees here.
                stamp = 1_000_000_000 + int(pins is not None)
                os.utime(path / "text", (stamp, stamp))
                roots = (self.src.name, path.name)
                before = backup_snapshot.inventory(self.root, roots)
                delivery.validate(w, pins)
                after = backup_snapshot.inventory(self.root, roots)
                changed = sorted(str(f.relative_to(self.root)) for f in before.keys() | after.keys()
                                 if before.get(f) != after.get(f))
                self.assertEqual(changed, [])

    def test_live_preflight(self):
        repo(self.src, {"text": "clean"})
        path = self.root / "linked"
        git(self.src, "worktree", "add", "-b", "review", str(path))
        w = dict(branch="review", paths=dict(app=str(path)), metadata=dict(app=digest((path / ".git").read_bytes())))
        pins = dict(app=git(path, "rev-parse", "HEAD"))
        with patch.object(delivery, "git", wraps=delivery.git) as run:
            delivery.validate(w, pins)
            self.assertEqual(run.call_count, 1)
        git(path, "config", "status.showUntrackedFiles", "no")
        odd = path / "# branch.head review\nextra"
        odd.write_text("untracked")
        self.rejected("uncommitted_changes", delivery.validate, w, pins)
        odd.unlink()
        (path / "text").write_text("changed")
        self.rejected("uncommitted_changes", delivery.validate, w, pins)
        git(path, "add", "text")
        self.rejected("uncommitted_changes", delivery.validate, w, pins)
        git(path, "commit", "-m", "new head")
        self.rejected("uncommitted_changes", delivery.validate, w, pins)
        git(path, "checkout", "-q", "--detach", pins["app"])
        self.rejected("branch_changed", delivery.validate, w, pins)
        git(path, "checkout", "-q", "-b", "different")
        self.rejected("branch_changed", delivery.validate, w, pins)
        w["metadata"]["app"] = "changed"
        self.rejected("workspace_changed", delivery.validate, w, pins)

    def test_reversions_with_literal_names_and_modes(self):
        names = ["tab\there", "a\nline", "[?]*", "abc", "--help", ":(glob)*", "mode"]
        repo(self.src, {name: "base" for name in names})
        def pin():
            return git(self.src, "rev-parse", "HEAD")
        initial = pin()
        paths = {"app/" + name for name in names}
        works = []
        for i, value in enumerate(("edit", "base", "later")):
            for name in names[:-1]:
                (self.src / name).write_text(value)
            git(self.src, "add", ".")
            git(self.src, "update-index", "--chmod=" + ("-x" if i == 1 else "+x"), "mode")
            git(self.src, "commit", "-m", value)
            works.append((dict(id=str(i), pins=dict(app=pin())), paths))
        with patch.object(delivery, "git", wraps=delivery.git) as read:
            result = delivery.surviving_paths(dict(mirrors=dict(app=self.src)), dict(app=initial), paths, works)
            self.assertEqual(read.call_count, 4)
        self.assertEqual(result, {"0": set(), "1": set(), "2": paths})

    def test_directory_and_missing_entries(self):
        repo(self.src, {"root": "file"})
        before = git(self.src, "rev-parse", "HEAD")
        top = self.src / "root"
        top.unlink()
        top.mkdir()
        (top / "child").write_text("child")
        git(self.src, "add", "-A")
        git(self.src, "commit", "-m", "directory")
        for pin in (before, git(self.src, "rev-parse", "HEAD")):
            names = {"root", "root/child", "missing"}
            observed = delivery_inputs.identities(self.src, pin, names, delivery.git)
            for name in names:
                raw = delivery.git(self.src, "ls-tree", "-z", pin, "--", ":(literal)" + name, binary=True)
                self.assertEqual(observed[name], raw.split(b"\t", 1)[0] if raw else None)

    def test_tree_batch_boundaries(self):
        names = {str(i) + "-" + "x" * 200 for i in range(500)}
        queries = []
        def read(root, command, flags, pin, separator, *paths, binary):
            self.assertLessEqual(sum(len(arg.encode()) + 1 for arg in paths), 48 << 10)
            queries.append(paths)
            return b""
        result = delivery_inputs.identities(self.src, "pin", names, read)
        self.assertGreater(len(queries), 1)
        self.assertCountEqual((path for group in queries for path in group), [":(literal)" + n for n in names])
        self.assertEqual(result, dict.fromkeys(names))
        for bad in (b"entry\tunexpected\0", b"entry\tfile", b"entry\tfile\0entry\tfile\0"):
            self.rejected("invalid_source", delivery_inputs.identities, self.src, "pin", ["file"],
                          lambda *args, **kwargs: bad)

    def test_equal_pins_still_read_tree(self):
        repo(self.src, {"file": "text"})
        head = git(self.src, "rev-parse", "HEAD")
        tree = git(self.src, "rev-parse", "HEAD^{tree}")
        obj = self.src / ".git" / "objects" / tree[:2] / tree[2:]
        obj.rename(self.root / "withheld")
        project = dict(mirrors=dict(app=self.src), inventory=dict(app=dict(head=head)))
        with patch.object(sys, "path", [str(ROOT / "engine"), *sys.path]):
            self.rejected("git_failed", delivery.reconcile, None, project, dict(pins=dict(app=head)), None)

    def test_container_readback(self):
        name = "mw-1234"
        with patch.object(checks, "cmd", return_value=(0, name + "a\n")) as cmd:
            self.assertFalse(checks.container_exists(name))
            cmd.assert_called_once_with("docker", "ps", "-a", "--filter", "name=" + name, "--format", "{{.Names}}")
        with patch.object(checks, "cmd", side_effect=[(0, ""), (0, name + "\n")]):
            self.rejected("quarantine", checks.remove, name)
        with patch.object(checks, "cmd", side_effect=[(1, ""), Error("executor_failed")]):
            self.rejected("executor_failed", checks.remove, name)
        self.rejected("invalid_environment", checks.container_exists, "mw-.*")
