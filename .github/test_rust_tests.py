"""Give rust_tests.py a made-up cargo and see that it runs every program, side by side, and hides no failure."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

RUN = Path(__file__).with_name("rust_tests.py")
CARGO = """#!/usr/bin/env python3
import json, sys
from pathlib import Path
here = Path(__file__).resolve().parent
with (here / "asked").open("a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
plan = json.loads((here / "plan.json").read_text())
if sys.argv[1] == "metadata":
    print(json.dumps(dict(workspace_root=str(here), packages=plan["packages"])))
elif "--doc" in sys.argv:
    print("test result: ok. 0 passed; 0 failed; 0 ignored")
else:
    for row in plan["built"]:
        if row["package"] in sys.argv:
            print(json.dumps(row))
    sys.exit(plan.get("build", 0))
"""
OK = "print('test result: ok. {} passed; 0 failed; 0 ignored')"


class Programs(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.plan = dict(packages=[], built=[])
        self.write("cargo", CARGO)
        self.package("main", ".", "bin")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(0o755)
        return str(path)

    def package(self, name, folder, kind):
        path = self.root / folder / "Cargo.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        self.plan["packages"].append(dict(name=name, manifest_path=str(path), targets=[dict(kind=[kind])]))

    def program(self, package, name, body):
        manifest = next(p["manifest_path"] for p in self.plan["packages"] if p["name"] == package)
        path = self.write(f"programs/{package}-{name}", "#!/usr/bin/env python3\nimport os, sys, time\nfrom pathlib import Path\n" + body + "\n")
        self.plan["built"].append(dict(reason="compiler-artifact", package=package, manifest_path=manifest, executable=path,
                                       target=dict(name=name, kind=["test"]), profile=dict(test=True)))

    def run_all(self, jobs=4):
        (self.root / "plan.json").write_text(json.dumps(self.plan))
        return subprocess.run([sys.executable, "-IB", RUN], cwd=self.root, capture_output=True, text=True, timeout=60,
                              env=dict(os.environ, PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}", MW_RUST_JOBS=str(jobs)))

    def stopped(self, *words):
        p = self.run_all()
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        for word in words:
            self.assertIn(word, p.stderr)
        self.assertNotIn("Ran ", p.stdout)

    def test_every_program_runs_in_the_folder_of_its_package(self):
        self.package("engine", "parts/engine", "lib")
        where = "assert Path.cwd() == Path(os.environ['CARGO_MANIFEST_DIR']) == Path(__file__).resolve().parents[1] / '{}'\n"
        self.program("main", "one", where.format(".") + OK.format(2))
        self.program("engine", "two", where.format("parts/engine") + OK.format(3))
        p = self.run_all()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Ran 5 Rust tests of 3 programs", p.stdout)
        # The main package is built alone. The examples in the documentation are tests too.
        asked = (self.root / "asked").read_text()
        self.assertRegex(asked, r"(?m)^test --locked --no-run \S+ -p main$")
        self.assertRegex(asked, r"(?m)^test --locked --no-run \S+ -p engine$")
        self.assertRegex(asked, r"(?m)^test --locked --doc -p engine$")

    def test_two_programs_run_at_the_same_time(self):
        for me, other in (("one", "two"), ("two", "one")):
            # Each of them waits for the other one, so one after another would never end.
            self.program("main", me, f"here = Path(__file__).parent\n(here / '{me}').touch()\nend = time.monotonic() + 20\n"
                         f"while not (here / '{other}').exists():\n    assert time.monotonic() < end\n    time.sleep(.01)\n" + OK.format(1))
        p = self.run_all(jobs=2)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_a_failed_program_is_named(self):
        self.program("main", "good", OK.format(4))
        self.program("main", "bad", "print('test result: FAILED. 3 passed; 1 failed; 0 ignored')\nsys.exit(101)")
        self.stopped("bad (test)")

    def test_a_program_that_ends_without_a_result_is_named(self):
        self.program("main", "good", OK.format(4))
        self.program("main", "silent", "sys.exit(0)")
        self.stopped("silent (test)")

    def test_a_failed_build_is_no_pass(self):
        self.program("main", "good", OK.format(4))
        self.plan["build"] = 101
        self.stopped("cargo test failed")

    def test_no_tests_at_all_is_no_pass(self):
        self.program("main", "empty", OK.format(0))
        self.stopped("there were none")


if __name__ == "__main__":
    unittest.main()
