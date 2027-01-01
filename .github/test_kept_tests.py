"""Lose tests in throwaway repositories and see that each loss is stopped, and that ordinary changes go through."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CHECK = Path(__file__).with_name("kept_tests.py")
LIST = "jobs:\n  x:\n    run: |\n      python3 -B .github/smoke.py --cache \\\n        {}\n\n"

CARGO = '[package]\nname="x"\nversion="{}"\nedition="2024"\nlicense="x"\npublish=false\n'


def module(*names, cls="A"):
    return f"import unittest\nclass {cls}(unittest.TestCase):\n" + "".join(f"    def {n}(self): pass\n" for n in names)


class Kept(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=str(self.repo), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="x", GIT_COMMITTER_NAME="x",
                        GIT_AUTHOR_EMAIL="x@example.com", GIT_COMMITTER_EMAIL="x@example.com")
        self.git("init", "-qb", "main")
        # 1.0.1 is published, 1.0.2 came to main and was refused. Each brought one test, and one came after both.
        self.change("1.0.1", {"tests/test_one.py": module("test_a"), "tests/test_two.py": module("test_b"),
                              ".github/workflows/checks.yml": LIST.format("test_one test_two.A.test_b")})
        self.git("tag", "v1.0.1")
        self.change("1.0.1", {"tests/test_one.py": module("test_a", "test_refused")})
        self.change("1.0.2", {})
        self.change("1.0.2", {"tests/test_one.py": module("test_a", "test_refused", "test_new")})

    def git(self, *args):
        p = subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def change(self, version, files):
        for name, text in {**files, "Cargo.toml": CARGO.format(version)}.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "Change", "--allow-empty")

    def check(self):
        return subprocess.run([sys.executable, "-IB", str(CHECK)], cwd=self.repo, env=self.env, capture_output=True,
                              text=True, timeout=60)

    def passes(self):
        p = self.check()
        self.assertEqual((p.returncode, p.stderr), (0, ""), p.stdout)
        self.assertIn("all tests of 1.0.1, 1.0.2 are still there", p.stdout)

    def stopped(self, *lost):
        p = self.check()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("Kept tests: stopped. A release refuses this.", p.stderr)
        self.assertEqual([line.strip() for line in p.stdout.splitlines() if line.startswith("  ")], list(lost))

    def test_new_tests_and_new_entries_go_through(self):
        self.passes()
        self.change("1.0.2", {"tests/test_three.py": module("test_c"),
                              ".github/workflows/checks.yml": LIST.format("test_three test_two.A.test_b test_one")})
        self.passes()

    def test_a_published_test_with_a_new_name_is_stopped(self):
        self.change("1.0.2", {"tests/test_one.py": module("test_a_better", "test_refused", "test_new")})
        self.stopped("test_one.A.test_a (1.0.2)")

    def test_a_published_test_in_another_class_is_stopped(self):
        self.change("1.0.2", {"tests/test_two.py": module("test_b", cls="B")})
        self.stopped("test_two.A.test_b (1.0.2)")

    def test_a_module_that_is_gone_is_stopped_before_it_is_committed(self):
        (self.repo / "tests/test_two.py").unlink()
        self.stopped("test_two.A.test_b (1.0.2)")

    def test_a_test_of_a_version_that_was_never_published_is_stopped(self):
        self.change("1.0.2", {"tests/test_one.py": module("test_a", "test_new")})
        self.stopped("test_one.A.test_refused (1.0.2)")

    def test_a_test_that_no_version_had_may_change_its_name(self):
        self.change("1.0.2", {"tests/test_one.py": module("test_a", "test_refused", "test_newer")})
        self.passes()

    def test_a_long_lived_branch_may_change_a_name_of_its_own(self):
        # Taking 1.0.2 into the branch is a merge that raises the version, with a test that main never had.
        self.git("checkout", "-qb", "side", "v1.0.1")
        self.change("1.0.1", {"tests/test_side.py": module("test_own")})
        with (self.repo / "Cargo.toml").open("a") as cargo:
            cargo.write("# The branch changes this file too.\n")
        self.git("commit", "-qam", "Change")
        self.git("merge", "-q", "--no-edit", "main")
        (self.repo / "tests/test_side.py").write_text(module("test_own_better"))
        self.git("commit", "-qam", "Change")
        self.passes()
        (self.repo / "tests/test_one.py").write_text(module("test_a", "test_new"))
        self.stopped("test_one.A.test_refused (1.0.2)")

    def test_an_entry_of_the_list_stays_word_for_word(self):
        # The wider entry still runs the same test. A release compares the entries themselves.
        self.change("1.0.2", {".github/workflows/checks.yml": LIST.format("test_one test_two")})
        self.stopped("test_two.A.test_b (1.0.2)")

    def test_without_an_earlier_version_it_does_not_pass(self):
        self.git("tag", "-d", "v1.0.1")
        p = self.check()
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("Kept tests: stopped, because it could not compare", p.stderr)


if __name__ == "__main__":
    unittest.main()
