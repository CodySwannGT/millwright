"""Take throwaway repositories through releases and see which version Homebrew gets."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import formula

CARGO = '[package]\nname="x"\nversion="{}"\nedition="2024"\n'
BODY = '''class X < Formula
  url "https://example.com/x.git", tag: "v{0}"
  version "{0}"

  def install
    libexec.install {1}, "node_modules",
                    "README.md"
    (bin/"x").write "x"
  end
end
'''
OLD, NEW = '"engine", "docs"', '"core", "docs"'


class Homebrew(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=str(self.repo), GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="x", GIT_COMMITTER_NAME="x",
                        GIT_AUTHOR_EMAIL="x@example.com", GIT_COMMITTER_EMAIL="x@example.com")
        self.git("init", "-qb", "main")
        # 1.0.1 is published. It named itself, as every version did until then. 1.0.2 installs other files.
        self.source("1.0.1", BODY.format("1.0.1", OLD))
        self.git("tag", "v1.0.1")
        self.source("1.0.2", BODY.format("1.0.1", OLD), own="# A note.\n# And more.\n" + BODY.format("@VERSION@", NEW))

    def git(self, *args):
        p = subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def source(self, version, text=None, own=None):
        for name, content in {"Cargo.toml": CARGO.format(version), formula.FORMULA: text, formula.OWN: own}.items():
            if content is not None:
                (self.repo / name).parent.mkdir(exist_ok=True)
                (self.repo / name).write_text(content)
        self.git("add", "-A")
        self.git("commit", "-qm", "Change", "--allow-empty")

    def write(self, latest):
        (self.repo / formula.FORMULA).write_text(formula.belonging(self.repo, latest))

    def stopped(self, latest, message):
        with self.assertRaises(SystemExit) as stop:
            formula.check(self.repo, latest)
        self.assertIn(message, str(stop.exception))

    def test_a_new_version_leaves_homebrew_on_the_published_one(self):
        self.assertEqual(formula.check(self.repo, "1.0.1"), "1.0.1")

    def test_a_version_that_names_itself_before_it_is_published_is_stopped(self):
        self.source("1.0.2", BODY.format("1.0.2", NEW))
        self.stopped("1.0.1", "names 1.0.2, and the version published last is 1.0.1")

    def test_a_release_that_stops_changes_nothing(self):
        self.source("1.0.3")
        self.assertEqual(formula.check(self.repo, "1.0.1"), "1.0.1")
        self.source("1.0.3", BODY.format("1.0.2", NEW))
        self.stopped("1.0.1", "names 1.0.2, and the version published last is 1.0.1")

    def test_after_publishing_the_formula_may_wait_for_the_next_version_but_no_longer(self):
        self.git("tag", "v1.0.2")
        self.assertEqual(formula.check(self.repo, "1.0.2"), "1.0.1")
        self.source("1.0.3")
        self.stopped("1.0.2", "names 1.0.1, and the version published last is 1.0.2")
        self.write("1.0.2")
        self.assertEqual(formula.check(self.repo, "1.0.2"), "1.0.2")

    def test_homebrew_can_catch_up_without_a_new_version(self):
        self.git("tag", "v1.0.2")
        self.write("1.0.2")
        self.assertEqual(formula.check(self.repo, "1.0.2"), "1.0.2")

    def test_each_version_is_installed_the_way_it_brought_itself(self):
        self.git("tag", "v1.0.2")
        self.assertEqual(formula.belonging(self.repo, "1.0.1"), BODY.format("1.0.1", OLD))
        self.assertEqual(formula.belonging(self.repo, "1.0.2"), BODY.format("1.0.2", NEW))

    def test_the_steps_of_the_new_source_for_an_older_version_are_stopped(self):
        self.source("1.0.2", BODY.format("1.0.1", NEW))
        self.stopped("1.0.1", "is not the formula that 1.0.1 brought")

    def test_a_version_that_was_taken_back_is_stopped(self):
        self.git("tag", "v1.0.2")
        self.write("1.0.2")
        self.stopped("1.0.1", "names 1.0.2, and the version published last is 1.0.1")
        # Also once the source itself has gone back to the version before.
        self.source("1.0.1")
        self.stopped("1.0.1", "names 1.0.2, and the version published last is 1.0.1")

    def test_ten_comes_after_nine(self):
        self.source("1.0.10")
        self.stopped("1.0.9", "names 1.0.1, and the version published last is 1.0.9")

    def test_without_the_tag_it_does_not_pass(self):
        self.git("tag", "-d", "v1.0.1")
        self.stopped("1.0.1", "The tag v1.0.1 is not here")

    def test_two_different_versions_in_one_formula_are_stopped(self):
        self.source("1.0.2", BODY.format("1.0.1", OLD).replace('version "1.0.1"', 'version "1.0.0"'))
        self.stopped("1.0.1", "has to name one version")

    def test_the_formula_installs_what_the_package_holds(self):
        own = BODY.format("@VERSION@", NEW)
        packaged = ["bin/x", "core/a.py", "docs/a.md", "tests/test_a.py", "README.md"]
        formula.fits(own, packaged)
        for other, message in ((packaged + ["more/a.py"], "more is missing"),
                               ([name for name in packaged if name != "core/a.py"], "core is not in the package"),
                               ([name for name in packaged if name != "README.md"], "README.md is not in the package")):
            with self.subTest(message), self.assertRaises(SystemExit) as stop:
                formula.fits(own, other)
            self.assertIn(message, str(stop.exception))


if __name__ == "__main__":
    unittest.main()
