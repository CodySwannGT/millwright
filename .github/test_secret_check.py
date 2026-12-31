"""Plant a fake credential in throwaway repositories and see that no way out lets it through."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

CHECK = Path(__file__).with_name("secret_check.py")
# Built here, so that scanners do not report this file.
FAKE = "ghp" + "_" + hashlib.sha256(b"a planted credential").hexdigest()[:36]
LEAK = f'token = "{FAKE}"\n'


class Secrets(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GITLEAKS_"))}
        self.env.update(HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="x", GIT_COMMITTER_NAME="x",
                        GIT_AUTHOR_EMAIL="x@example.com", GIT_COMMITTER_EMAIL="x@example.com")
        self.repo, self.remote = self.root / "repo", self.root / "remote.git"
        self.ok("git", "init", "-qb", "main", str(self.repo), cwd=self.root)
        self.ok("git", "init", "-qb", "main", "--bare", str(self.remote), cwd=self.root)
        self.ok("git", "remote", "add", "origin", str(self.remote))
        self.commit("a.txt", "hello\n")
        self.ok("git", "push", "-qu", "origin", "main")
        self.assertIn("is checked now", self.check("install").stdout)

    def do(self, *args, cwd=None):
        return subprocess.run(args, cwd=cwd or self.repo, env=self.env, capture_output=True, text=True, timeout=60)

    def ok(self, *args, cwd=None):
        p = self.do(*args, cwd=cwd)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout.strip()

    def check(self, *args):
        return self.do(sys.executable, "-IB", str(CHECK), *args)

    def commit(self, name, text, *options, cwd=None):
        ((cwd or self.repo) / name).write_text(text)
        self.ok("git", "add", name, cwd=cwd)
        self.ok("git", "commit", "-qm", "Change " + name, *options, cwd=cwd)
        return self.ok("git", "rev-parse", "HEAD", cwd=cwd)

    def stopped(self, p, *words):
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        for word in ("Secret check: stopped", *words):
            self.assertIn(word, p.stderr)
        self.assertNotIn(FAKE, p.stdout + p.stderr)

    def on_remote(self, remote=None):
        return self.ok("git", "for-each-ref", "--format=%(objectname) %(refname)", cwd=remote or self.remote)

    def test_a_commit_is_stopped_and_clean_work_goes_through(self):
        before = self.ok("git", "rev-parse", "HEAD")
        (self.repo / "settings.py").write_text("a = 1\n" + LEAK)
        self.ok("git", "add", "settings.py")
        self.stopped(self.do("git", "commit", "-qm", "Oops"), "settings.py:2", "Nothing was committed")
        self.assertEqual(self.ok("git", "rev-parse", "HEAD"), before)
        self.commit("settings.py", "a = 1\n")
        self.ok("git", "push", "-q")
        self.assertIn(self.ok("git", "rev-parse", "HEAD"), self.on_remote())

    def test_a_push_is_stopped_even_when_a_later_commit_removed_it(self):
        before = self.on_remote()
        leak = self.commit("b.txt", LEAK, "--no-verify")
        self.commit("b.txt", "gone\n")
        self.ok("git", "tag", "-am", "Tag", "v1")
        for ref in ("main", "main:other", "v1"):
            self.stopped(self.do("git", "push", "origin", ref), "b.txt:1", leak[:9], "Nothing was pushed")
        self.assertEqual(self.on_remote(), before)
        self.ok("git", "reset", "-q", "--hard", "origin/main")
        self.commit("b.txt", "clean\n")
        self.ok("git", "push", "-q")

    def test_only_what_this_remote_does_not_have_is_read(self):
        self.commit("b.txt", LEAK, "--no-verify")
        self.ok("git", "push", "-q", "--no-verify")
        self.commit("c.txt", "clean\n")
        self.ok("git", "push", "-q")
        self.ok("git", "push", "-q", "origin", "main:gone")
        self.ok("git", "push", "-q", "origin", ":gone")
        # Another remote may be public, so what the first one has already seen counts again.
        other = self.root / "other.git"
        self.ok("git", "init", "-qb", "main", "--bare", str(other))
        self.stopped(self.do("git", "push", str(other), "main"), "b.txt:1")
        self.ok("git", "remote", "add", "other", str(other))
        self.stopped(self.do("git", "push", "other", "main"), "b.txt:1")
        self.assertEqual(self.on_remote(other), "")

    def test_a_worktree_on_a_branch_without_the_script_is_checked(self):
        tree = self.root / "tree"
        self.ok("git", "worktree", "add", "-qb", "release", str(tree))
        self.commit("b.txt", "clean\n", cwd=tree)
        self.ok("git", "push", "-q", "origin", "release", cwd=tree)
        self.commit("b.txt", LEAK, "--no-verify", cwd=tree)
        self.stopped(self.do("git", "push", "origin", "release", cwd=tree), "b.txt:1")
        (tree / "c.txt").write_text(LEAK)
        self.ok("git", "add", "c.txt", cwd=tree)
        self.stopped(self.do("git", "commit", "-qam", "Oops", cwd=tree), "c.txt:1")

    def test_a_credential_that_came_in_while_merging_is_found(self):
        for conflict in (False, True):
            with self.subTest(conflict=conflict):
                self.ok("git", "checkout", "-qB", "side", "origin/main")
                self.commit("a.txt" if conflict else "side.txt", "side\n")
                self.ok("git", "checkout", "-qB", "main", "origin/main")
                self.commit("a.txt" if conflict else "main.txt", "main\n")
                self.do("git", "merge", "-q", "--no-commit", "side")
                (self.repo / "a.txt").write_text("both\n" + LEAK)
                self.ok("git", "add", "a.txt")
                self.ok("git", "commit", "-qm", "Merge", "--no-verify")
                self.assertEqual(len(self.ok("git", "rev-list", "--parents", "-1", "HEAD").split()), 3)
                self.stopped(self.do("git", "push", "origin", "main"), "a.txt:2")

    def test_how_somebody_likes_to_read_changes_hides_nothing(self):
        for key, value in (("color.ui", "always"), ("diff.noprefix", "true"), ("diff.mnemonicPrefix", "true"),
                           ("format.pretty", "oneline"), ("log.date", "relative"), ("log.decorate", "full"),
                           ("log.showRoot", "false"), ("core.quotePath", "false"), ("diff.renames", "copies")):
            self.ok("git", "config", key, value)
        self.ok("git", "checkout", "-q", "--orphan", "fresh")
        (self.repo / "b.txt").write_text(LEAK)
        self.ok("git", "add", "b.txt")
        self.stopped(self.do("git", "commit", "-qm", "Oops"), "b.txt:1")
        self.ok("git", "commit", "-qm", "Oops", "--no-verify")
        self.stopped(self.do("git", "push", "origin", "fresh"), "b.txt:1")

    def test_nothing_passes_when_the_check_cannot_be_made(self):
        real = shutil.which("gitleaks", path=self.env["PATH"])
        tools = self.root / "tools"
        tools.mkdir()
        for name in ("git", "python3", "sleep", "sh", "env"):
            (tools / name).symlink_to(shutil.which(name))
        self.env["PATH"] = str(tools)
        head = self.commit("b.txt", "clean\n", "--no-verify")
        for script, words in ((None, "is not installed"), ("exit 0", "did not notice"), ("exit 1", "did not notice"),
                              (f'case "$*" in *stdin*) exec {real} "$@";; esac; exit 1', "failed"),
                              ("sleep 30", "took too long")):
            with self.subTest(script=script):
                fake = tools / "gitleaks"
                fake.unlink(missing_ok=True)
                if script:
                    fake.write_text("#!/bin/sh\n" + script + "\n")
                    fake.chmod(0o755)
                start = time.monotonic()
                p = self.check("--seconds", "2", "commits", "origin/main", head)
                self.assertLess(time.monotonic() - start, 10)
                self.assertEqual(p.returncode, 2)
                self.stopped(p, "could not check", words)
                if script != "sleep 30":
                    self.stopped(self.do("git", "push", "origin", "main"), words)
        self.assertNotIn(head, self.on_remote())

    def test_settings_that_switch_the_scanner_off_are_noticed(self):
        (self.repo / ".gitleaks.toml").write_text('[extend]\nuseDefault = true\n[allowlist]\nregexes = [".*"]\n')
        self.commit("b.txt", LEAK, "--no-verify")
        self.stopped(self.do("git", "push", "origin", "main"), "did not notice a planted credential")

    def test_an_exception_is_visible_in_the_change(self):
        self.commit("b.txt", LEAK.rstrip() + "  # gitleaks:allow, an example for the manual\n")
        self.ok("git", "push", "-q")

    def test_the_same_check_in_ci(self):
        old = self.ok("git", "rev-parse", "HEAD")
        self.commit("b.txt", LEAK, "--no-verify")
        new = self.commit("b.txt", "gone\n")
        p = self.check("commits", old, new)
        self.assertEqual(p.returncode, 1)
        self.stopped(p, "b.txt:1", "Revoke it first")
        self.assertEqual(self.check("commits", new, new).returncode, 0)
        for args in (("0" * 40, new), (old, "nothing"), (old,), ()):
            self.assertEqual(self.check("commits", *args).returncode, 2)

    def test_hooks_of_others_are_left_alone(self):
        hook = self.repo / ".git/hooks/pre-push"
        self.ok("git", "--version")
        self.assertEqual((self.check("install").returncode, self.check("remove").returncode), (0, 0))
        self.assertFalse(hook.exists())
        self.assertEqual(self.check("remove").returncode, 0)
        hook.write_text("#!/bin/sh\nexit 0\n")
        for do in ("install", "remove"):
            self.stopped(self.check(do), "belongs to something else")
        self.assertEqual(hook.read_text(), "#!/bin/sh\nexit 0\n")
        self.assertFalse((self.repo / ".git/hooks/pre-commit").exists())


if __name__ == "__main__":
    unittest.main()
